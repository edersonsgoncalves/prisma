"""Ingestão de notificações financeiras de dispositivos (API Bearer por dispositivo)."""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Optional

import json
import os

from fastapi import APIRouter, Depends, Header, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import ContasMoeda, IngestDevice, IngestPairingCode, PendingTransaction

router = APIRouter(prefix="/ingest", tags=["ingest"])
logger = logging.getLogger(__name__)

DEDUP_RE = re.compile(r"^[0-9a-f]{64}$")
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")
ALLOWED_KINDS = {"debit", "credit", "unknown"}
MAX_ITEMS = 100
MAX_AMOUNT = Decimal("10000000")
AMOUNT_Q = Decimal("0.01")

# Rate limit simples em memória por dispositivo (documentado em entrega/docs):
# 60 requisições por janela de 60 segundos por device_id.
_RATE_LIMIT_WINDOW_SEC = 60
_RATE_LIMIT_MAX_REQ = 60
_rate_lock = threading.Lock()
_rate_hits: dict[int, deque[float]] = defaultdict(deque)

# Limite de falhas de autenticação por IP: 10 falhas / 5 min => 429.
_AUTH_FAIL_WINDOW_SEC = 300
_AUTH_FAIL_MAX = 10
_auth_fail_lock = threading.Lock()
_auth_fail_hits: dict[str, deque[float]] = defaultdict(deque)

MAX_BODY_BYTES = 64 * 1024


class IngestItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dedup_hash: str
    source_package: str
    kind: str
    amount: Decimal
    currency: str = "BRL"
    merchant: Optional[str] = None
    occurred_at: datetime

    @field_validator("dedup_hash")
    @classmethod
    def _dedup_hash(cls, v: str) -> str:
        if not isinstance(v, str) or not DEDUP_RE.match(v):
            raise ValueError("dedup_hash inválido")
        return v

    @field_validator("kind")
    @classmethod
    def _kind(cls, v: str) -> str:
        if v not in ALLOWED_KINDS:
            raise ValueError("kind inválido")
        return v

    @field_validator("currency")
    @classmethod
    def _currency(cls, v: str) -> str:
        if not isinstance(v, str) or not CURRENCY_RE.match(v):
            raise ValueError("currency inválida: use código ISO 4217 com 3 letras maiúsculas (ex: BRL)")
        return v

    @field_validator("amount")
    @classmethod
    def _amount(cls, v: Decimal) -> Decimal:
        try:
            d = Decimal(str(v))
        except (InvalidOperation, ValueError, TypeError):
            raise ValueError("amount inválido")
        if d != d.quantize(AMOUNT_Q):
            # rejeita mais de 2 casas decimais
            raise ValueError("amount deve ter no máximo 2 casas decimais")
        if d <= 0 or d >= MAX_AMOUNT:
            raise ValueError("amount fora da faixa permitida")
        return d.quantize(AMOUNT_Q)

    @field_validator("merchant")
    @classmethod
    def _merchant(cls, v: Optional[str]) -> Optional[str]:
        if v is None:
            return None
        if len(v) > 120:
            raise ValueError("merchant muito longo")
        return v

    @field_validator("source_package")
    @classmethod
    def _source_package(cls, v: str) -> str:
        if not isinstance(v, str) or not v or len(v) > 100:
            raise ValueError("source_package inválido")
        return v

    @field_validator("occurred_at")
    @classmethod
    def _occurred_at(cls, v: datetime) -> datetime:
        if not isinstance(v, datetime):
            raise ValueError("occurred_at inválido")
        now_utc = datetime.now(timezone.utc)
        sp = ZoneInfo("America/Sao_Paulo")
        if v.tzinfo is not None:
            dt_utc = v.astimezone(timezone.utc)
        else:
            # naive: mantém comportamento atual interpretando como horário local (SP) para persistência
            dt_utc = v.replace(tzinfo=sp).astimezone(timezone.utc)
        if dt_utc > now_utc + timedelta(hours=24):
            raise ValueError("occurred_at no futuro")
        # Armazena sempre como UTC naive; confirm converte UTC->America/Sao_Paulo para data de lançamento.
        return dt_utc.replace(tzinfo=None)


class IngestPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[IngestItem] = Field(..., min_length=1, max_length=MAX_ITEMS)


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _extract_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer" or not parts[1].strip():
        return None
    return parts[1].strip()


def _check_rate_limit(device_id: int) -> bool:
    now = time.monotonic()
    cutoff = now - _RATE_LIMIT_WINDOW_SEC
    with _rate_lock:
        dq = _rate_hits[device_id]
        while dq and dq[0] < cutoff:
            dq.popleft()
        if len(dq) >= _RATE_LIMIT_MAX_REQ:
            return False
        dq.append(now)
        return True


def _client_ip(request: Request) -> str:
    # Sem padrão existente no projeto: confia em X-Forwarded-For apenas quando TRUST_PROXY_HEADERS=true.
    trust_proxy = (os.getenv("TRUST_PROXY_HEADERS", "").lower() in {"1", "true", "yes", "on"})
    if trust_proxy:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        if xff:
            return xff
    return (request.client.host if request.client else "unknown")


def _check_auth_fail_limit(ip: str) -> bool:
    now = time.monotonic()
    cutoff = now - _AUTH_FAIL_WINDOW_SEC
    with _auth_fail_lock:
        dq = _auth_fail_hits[ip]
        while dq and dq[0] < cutoff:
            dq.popleft()
        return len(dq) < _AUTH_FAIL_MAX


def _register_auth_fail(ip: str) -> None:
    now = time.monotonic()
    cutoff = now - _AUTH_FAIL_WINDOW_SEC
    with _auth_fail_lock:
        dq = _auth_fail_hits[ip]
        while dq and dq[0] < cutoff:
            dq.popleft()
        dq.append(now)


async def _read_body_limited(request: Request, max_bytes: int = MAX_BODY_BYTES) -> bytes:
    cl = request.headers.get("content-length")
    if cl:
        try:
            if int(cl) > max_bytes:
                raise ValueError("too_large")
        except ValueError:
            # int parse fail or too large
            if str(cl).isdigit() and int(cl) > max_bytes:
                raise ValueError("too_large")
            if not str(cl).isdigit():
                pass
            else:
                raise
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > max_bytes:
            raise ValueError("too_large")
    return bytes(body)


def _unauthorized() -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": "Não autorizado"})


def _log_auth_fail(request: Request, ip: str, reason: str, token: Optional[str] = None) -> None:
    # Nunca loga o token/código em si; apenas metadados para diagnóstico.
    logger.warning(
        "ingest auth fail path=%s ip=%s reason=%s token_len=%s",
        request.url.path,
        ip,
        reason,
        len(token) if token else 0,
    )


def _rate_limited() -> JSONResponse:
    return JSONResponse(status_code=429, content={"detail": "Rate limit excedido"})


def _too_large() -> JSONResponse:
    return JSONResponse(status_code=413, content={"detail": "Payload muito grande"})


@router.post("/notifications")
async def ingest_notifications(
    request: Request,
    authorization: Optional[str] = Header(default=None),
    db: Session = Depends(get_db),
):
    # Esta rota NÃO usa sessão de usuário; apenas Bearer de dispositivo.
    ip = _client_ip(request)
    if not _check_auth_fail_limit(ip):
        return _rate_limited()

    # Limite de corpo (64KB) na aplicação
    try:
        raw_body = await _read_body_limited(request, MAX_BODY_BYTES)
    except ValueError:
        return _too_large()

    token = _extract_bearer(authorization)
    if not token:
        _register_auth_fail(ip)
        _log_auth_fail(request, ip, "missing_or_malformed_bearer", None)
        return _unauthorized()

    token_hash = _hash_token(token)
    device = (
        db.query(IngestDevice)
        .filter(IngestDevice.token_hash == token_hash, IngestDevice.revoked == 0)
        .first()
    )
    if not device:
        _register_auth_fail(ip)
        # Distingue "token desconhecido" de "dispositivo revogado" p/ diagnóstico.
        revoked = (
            db.query(IngestDevice.id)
            .filter(IngestDevice.token_hash == token_hash, IngestDevice.revoked != 0)
            .first()
        )
        _log_auth_fail(
            request,
            ip,
            "device_revoked" if revoked else "device_not_found_or_wrong_token",
            token,
        )
        return _unauthorized()

    # comparação em tempo constante sobre o hash encontrado (defesa em profundidade)
    if not hmac.compare_digest(device.token_hash, token_hash):
        _register_auth_fail(ip)
        _log_auth_fail(request, ip, "hash_mismatch", token)
        return _unauthorized()

    if not _check_rate_limit(device.id):
        logger.warning("ingest rate limited device_id=%s ip=%s path=%s", device.id, ip, request.url.path)
        return _rate_limited()

    # Conexão autenticada registrada imediata (persiste mesmo se o payload for inválido):
    # alimenta último acesso e conclui o pareamento cujo código foi usado como token.
    auth_time = datetime.now()
    device.last_seen_at = auth_time
    db.add(device)
    (
        db.query(IngestPairingCode)
        .filter(IngestPairingCode.device_id == device.id, IngestPairingCode.used_at.is_(None))
        .update({IngestPairingCode.used_at: auth_time}, synchronize_session=False)
    )
    db.commit()

    try:
        payload_obj = json.loads(raw_body.decode("utf-8"))
    except Exception:
        return JSONResponse(status_code=422, content={"detail": "JSON inválido"})

    try:
        payload = IngestPayload.model_validate(payload_obj)
    except ValidationError as e:
        return JSONResponse(status_code=422, content={"detail": json.loads(e.json())})

    # Validação de moeda: BRL sempre suportada; demais devem existir em contas_moedas.
    currencies = {item.currency for item in payload.items}
    non_brl = currencies - {"BRL"}
    if non_brl:
        supported = {
            (r[0] or "").upper()
            for r in db.query(ContasMoeda.contas_moedas_abrev).filter(ContasMoeda.contas_moedas_abrev.isnot(None)).all()
        }
        unsupported = sorted(c for c in non_brl if c not in supported)
        if unsupported:
            return JSONResponse(
                status_code=422,
                content={"detail": f"Moeda não suportada: {', '.join(unsupported)}. Use BRL ou uma moeda cadastrada em contas_moedas."},
            )

    inserted = 0
    duplicates = 0
    for item in payload.items:
        row = PendingTransaction(
            owner_id=device.owner_id,
            device_id=device.id,
            dedup_hash=item.dedup_hash,
            source_package=item.source_package,
            kind=item.kind,
            amount=item.amount,
            currency=item.currency,
            merchant=item.merchant,
            occurred_at=item.occurred_at,
            status="pending",
        )
        try:
            with db.begin_nested():
                db.add(row)
                db.flush()
            inserted += 1
        except IntegrityError:
            # duplicata por (device_id, dedup_hash) ou corrida
            duplicates += 1

    db.commit()
    logger.info(
        "ingest_notifications device_id=%s received=%s inserted=%s duplicates=%s",
        device.id,
        len(payload.items),
        inserted,
        duplicates,
    )
    return {"received": len(payload.items), "inserted": inserted, "duplicates": duplicates}


# ── Pareamento por QR (código de uso único) ──────────────────────────

PAIR_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
PAIR_MAX_BODY_BYTES = 1024


class PairRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(..., min_length=20, max_length=64)

    @field_validator("code")
    @classmethod
    def _code(cls, v: str) -> str:
        if not isinstance(v, str) or not PAIR_CODE_RE.match(v):
            raise ValueError("code inválido")
        return v


def _pair_generic_404() -> JSONResponse:
    return JSONResponse(status_code=404, content={"detail": "Código inválido ou expirado"})


@router.post("/pair")
async def pair_device(request: Request, db: Session = Depends(get_db)):
    # Rota pública: sem sessão, sem Authorization; o código é a credencial.
    ip = _client_ip(request)
    if not _check_auth_fail_limit(ip):
        return _rate_limited()

    try:
        raw_body = await _read_body_limited(request, PAIR_MAX_BODY_BYTES)
    except ValueError:
        return JSONResponse(status_code=413, content={"detail": "Payload muito grande"})

    try:
        payload_obj = json.loads(raw_body.decode("utf-8"))
    except Exception:
        _register_auth_fail(ip)
        logger.warning("ingest pair fail ip=%s reason=json_invalid", ip)
        return JSONResponse(status_code=422, content={"detail": "JSON inválido"})

    try:
        payload = PairRequest.model_validate(payload_obj)
    except ValidationError as e:
        _register_auth_fail(ip)
        logger.warning("ingest pair fail ip=%s reason=invalid_payload", ip)
        return JSONResponse(status_code=422, content={"detail": json.loads(e.json())})

    code_hash = _hash_token(payload.code)
    now = datetime.now()

    try:
        # Gate atômico: marca como usado somente se ainda ativo.
        result = db.execute(
            update(IngestPairingCode)
            .where(
                IngestPairingCode.code_hash == code_hash,
                IngestPairingCode.used_at.is_(None),
                IngestPairingCode.cancelled_at.is_(None),
                IngestPairingCode.expires_at > now,
            )
            .values(used_at=now)
        )
        if result.rowcount != 1:
            db.rollback()
            _register_auth_fail(ip)
            # Diagnóstico do motivo (sem expor o código).
            row = (
                db.query(IngestPairingCode)
                .filter(IngestPairingCode.code_hash == code_hash)
                .first()
            )
            if row is None:
                reason = "pair_code_not_found"
            elif row.used_at is not None:
                reason = "pair_code_already_used"
            elif row.cancelled_at is not None:
                reason = "pair_code_cancelled"
            else:
                reason = "pair_code_expired"
            logger.warning("ingest pair fail ip=%s reason=%s", ip, reason)
            return _pair_generic_404()

        pairing = (
            db.query(IngestPairingCode)
            .filter(IngestPairingCode.code_hash == code_hash)
            .first()
        )
        if not pairing or pairing.used_at is None:
            db.rollback()
            _register_auth_fail(ip)
            return _pair_generic_404()

        device = None
        if pairing.device_id is not None:
            # O dispositivo já foi criado junto com o pareamento (código == token).
            device = db.query(IngestDevice).filter(IngestDevice.id == pairing.device_id).first()
            if device is None or device.revoked != 0:
                db.rollback()
                _register_auth_fail(ip)
                logger.warning("ingest pair fail ip=%s reason=device_missing_or_revoked", ip)
                return _pair_generic_404()
            token = payload.code
        else:
            # Compatibilidade: pareamento antigo sem dispositivo pré-criado.
            token = secrets.token_urlsafe(32)
            device = IngestDevice(
                owner_id=pairing.owner_id,
                name=pairing.device_name,
                token_hash=_hash_token(token),
                revoked=0,
                created_at=now,
                last_seen_at=None,
            )
            db.add(device)
            db.flush()
            pairing.device_id = device.id
            db.add(pairing)
        device_id = device.id
        device_name = pairing.device_name
        db.commit()
    except Exception:
        db.rollback()
        logger.exception("pair_device failed")
        return JSONResponse(status_code=500, content={"detail": "Erro interno"})

    resp = JSONResponse(
        status_code=200,
        content={"token": token, "device_id": device_id, "name": device_name},
    )
    logger.info("ingest pair ok ip=%s device_id=%s name=%s", ip, device_id, device_name)
    resp.headers["Cache-Control"] = "no-store"
    return resp
