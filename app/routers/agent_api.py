"""API para agentes (Muse) - leitura/gravação segura via chave Bearer."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import defaultdict, deque
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Optional

from fastapi import APIRouter, Depends, Header, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import desc, or_
from sqlalchemy.orm import Session

from app.database import get_db
from app.models import (
    AgentApiAudit,
    AgentApiIdempotency,
    AgentApiKey,
    Categoria,
    ContaBancaria,
    Operacao,
    Projeto,
)
from app.routers.lancamentos_utils import get_or_create_fatura, recalcular_total_fatura

router = APIRouter(prefix="/api/agent", tags=["agent-api"])

RATE_LIMIT_WINDOW_SEC = 60
RATE_LIMIT_MAX_REQ = 60
_rate_lock = threading.Lock()
_rate_hits: dict[int, deque[float]] = defaultdict(deque)

MAX_LIMIT = 200
DEFAULT_LIMIT = 50

SCOPE_BOOTSTRAP = "agent:bootstrap"
SCOPE_READ = "agent:read"
SCOPE_WRITE = "agent:write"
ALL_SCOPES = {SCOPE_BOOTSTRAP, SCOPE_READ, SCOPE_WRITE}

TYPE_TO_TIPO = {"expense": 3, "income": 1, "transfer": 4, "invoice_payment": 4}
TIPO_TO_TYPE = {1: "income", 3: "expense", 4: "transfer"}


def _json_error(status: int, error: str, message: str, **extra):
    payload = {"ok": False, "error": error, "message": message}
    payload.update(extra)
    return JSONResponse(status_code=status, content=payload)


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _utcnow() -> datetime:
    return datetime.utcnow()


def _normalize_description(v: Any) -> str:
    s = " ".join(str(v or "").strip().split())
    return s


def _parse_amount_brl(v: Any) -> Decimal:
    if v is None or isinstance(v, bool):
        raise ValueError("amount_brl inválido")
    if isinstance(v, (int, float)):
        d = Decimal(str(v))
    elif isinstance(v, str):
        raw = v.strip().replace("R$", "").replace(" ", "")
        if not raw:
            raise ValueError("amount_brl inválido")
        # aceita "1234.56" ou "1.234,56"
        if "," in raw and "." in raw:
            if raw.rfind(",") > raw.rfind("."):
                raw = raw.replace(".", "").replace(",", ".")
            else:
                raw = raw.replace(",", "")
        elif "," in raw:
            raw = raw.replace(".", "").replace(",", ".")
        d = Decimal(raw)
    else:
        raise ValueError("amount_brl inválido")
    if not d.is_finite() or d <= 0:
        raise ValueError("amount_brl deve ser maior que zero")
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_date(v: Any) -> date:
    if not isinstance(v, str):
        raise ValueError("date inválida (use YYYY-MM-DD)")
    try:
        return date.fromisoformat(v)
    except Exception:
        raise ValueError("date inválida (use YYYY-MM-DD)")


def _parse_bool(v: Any, default: Optional[bool] = None) -> bool:
    if v is None:
        if default is None:
            raise ValueError("valor booleano obrigatório")
        return default
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)) and v in (0, 1):
        return bool(v)
    if isinstance(v, str):
        s = v.strip().lower()
        if s in {"true", "1", "yes", "sim"}:
            return True
        if s in {"false", "0", "no", "nao", "não"}:
            return False
    raise ValueError("valor booleano inválido")


def _amount_to_decimal_stored(amount: Decimal) -> Decimal:
    # Armazena no formato atual do banco (NUMERIC 15,2).
    return amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _get_bearer(authorization: Optional[str]) -> Optional[str]:
    if not authorization:
        return None
    parts = authorization.split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    token = parts[1].strip()
    return token or None


def _rate_limit_or_429(key_id: int):
    now = time.monotonic()
    with _rate_lock:
        q = _rate_hits[key_id]
        cutoff = now - RATE_LIMIT_WINDOW_SEC
        while q and q[0] < cutoff:
            q.popleft()
        if len(q) >= RATE_LIMIT_MAX_REQ:
            retry_after = max(1, int(RATE_LIMIT_WINDOW_SEC - (now - q[0])))
            return retry_after
        q.append(now)
    return None


def _audit(
    db: Session,
    *,
    key: Optional[AgentApiKey],
    endpoint: str,
    method: str,
    status_code: int,
    record_type: Optional[str] = None,
    record_id: Optional[int] = None,
    before_json: Optional[dict] = None,
    after_json: Optional[dict] = None,
):
    try:
        db.add(AgentApiAudit(
            key_id=key.id if key else None,
            usuario_id=key.usuario_id if key else None,
            endpoint=endpoint,
            method=method,
            record_type=record_type,
            record_id=record_id,
            status_code=status_code,
            before_json=before_json,
            after_json=after_json,
            created_at=_utcnow(),
        ))
        db.commit()
    except Exception:
        db.rollback()


class AgentAuthContext:
    def __init__(self, key: AgentApiKey):
        self.key = key
        self.usuario_id = key.usuario_id
        self.scopes = set(key.scopes_json or [])

    def has_scope(self, scope: str) -> bool:
        return scope in self.scopes


def require_agent_scope(scope: str):
    async def _dep(
        request: Request,
        authorization: Optional[str] = Header(default=None),
        db: Session = Depends(get_db),
    ) -> AgentAuthContext:
        token = _get_bearer(authorization)
        if not token:
            resp = _json_error(401, "unauthorized", "Chave de API ausente ou inválida.")
            raise _ApiError(resp)
        key_hash = _sha256_hex(token)
        key = db.query(AgentApiKey).filter(AgentApiKey.key_hash == key_hash).first()
        if not key or key.revoked_at is not None:
            _audit(db, key=key, endpoint=str(request.url.path), method=request.method, status_code=401)
            raise _ApiError(_json_error(401, "unauthorized", "Chave de API inválida ou revogada."))

        ctx = AgentAuthContext(key)
        if not ctx.has_scope(scope):
            _audit(db, key=key, endpoint=str(request.url.path), method=request.method, status_code=403)
            raise _ApiError(_json_error(403, "forbidden", f"Escopo insuficiente: {scope}."))

        retry_after = _rate_limit_or_429(key.id)
        if retry_after is not None:
            _audit(db, key=key, endpoint=str(request.url.path), method=request.method, status_code=429)
            resp = _json_error(429, "rate_limited", "Limite de requisições excedido.")
            resp.headers["Retry-After"] = str(retry_after)
            raise _ApiError(resp)

        try:
            key.last_used_at = _utcnow()
            db.commit()
        except Exception:
            db.rollback()
        request.state.agent_key = key
        return ctx

    return _dep


class _ApiError(Exception):
    def __init__(self, response: JSONResponse):
        self.response = response



def _conta_nome(db: Session, conta_id: Optional[int]) -> Optional[str]:
    if not conta_id:
        return None
    c = db.query(ContaBancaria).filter(ContaBancaria.conta_id == conta_id).first()
    return c.nome_conta if c else None


def _categoria_nome(db: Session, categoria_id: Optional[int]) -> Optional[str]:
    if not categoria_id:
        return None
    c = db.query(Categoria).filter(Categoria.categorias_id == categoria_id).first()
    return c.categorias_nome if c else None


def _projeto_nome(db: Session, projeto_id: Optional[int]) -> Optional[str]:
    if not projeto_id:
        return None
    p = db.query(Projeto).filter(Projeto.projeto_id == projeto_id).first()
    return p.projetos_nome if p else None


def _infer_record_type(op: Operacao, related: Optional[Operacao] = None) -> str:
    if op.operacoes_tipo == 1:
        return "income"
    if op.operacoes_tipo == 3:
        return "expense"
    if op.operacoes_tipo == 4:
        # pagamento de fatura: destino é cartão (tipo conta 4) = perna positiva no cartão
        out_op, in_op = (op, related) if Decimal(op.operacoes_valor or 0) < 0 else (related, op)
        to_conta = in_op.conta if in_op else None
        from_conta = out_op.conta if out_op else None
        # prefer destination-card rule; fallback: any card involved
        if (to_conta and to_conta.tipo_conta == 4):
            return "invoice_payment"
        if (from_conta and from_conta.tipo_conta == 4) or (to_conta and to_conta.tipo_conta == 4):
            return "invoice_payment"
        return "transfer"
    return "expense"


def _serialize_operacao(db: Session, op: Operacao, *, include_pair: bool = True) -> dict:
    related = None
    if op.operacoes_transf_rel:
        related = db.query(Operacao).filter(Operacao.operacoes_id == op.operacoes_transf_rel).first()
    rec_type = _infer_record_type(op, related)
    amount = abs(Decimal(op.operacoes_valor or 0)).quantize(Decimal("0.01"))
    data = {
        "id": op.operacoes_id,
        "type": rec_type,
        "date": op.operacoes_data_lancamento.isoformat() if op.operacoes_data_lancamento else None,
        "description": op.operacoes_descricao,
        "amount_brl": str(amount),
        "account_id": op.operacoes_conta,
        "account_name": op.conta.nome_conta if op.conta else _conta_nome(db, op.operacoes_conta),
        "category_id": op.operacoes_categoria,
        "category_name": op.categoria_obj.categorias_nome if op.categoria_obj else _categoria_nome(db, op.operacoes_categoria),
        "projeto_id": op.operacoes_projeto,
        "projeto_name": op.projeto.projetos_nome if op.projeto else _projeto_nome(db, op.operacoes_projeto),
        "efetivado": bool(op.operacoes_efetivado),
        "version": int(op.operacoes_version or 1),
        "updated_at": op.operacoes_updated_at.isoformat() if op.operacoes_updated_at else None,
        "source": op.operacoes_source,
        "agent_key_id": op.operacoes_agent_key_id,
    }
    if rec_type in {"transfer", "invoice_payment"} and related:
        # determinar from/to pelo sinal (saída negativa = from)
        if Decimal(op.operacoes_valor or 0) < 0:
            from_op, to_op = op, related
        else:
            from_op, to_op = related, op
        data["from_account_id"] = from_op.operacoes_conta
        data["from_account_name"] = from_op.conta.nome_conta if from_op.conta else _conta_nome(db, from_op.operacoes_conta)
        data["to_account_id"] = to_op.operacoes_conta
        data["to_account_name"] = to_op.conta.nome_conta if to_op.conta else _conta_nome(db, to_op.operacoes_conta)
        data["pair_ids"] = [op.operacoes_id, related.operacoes_id]
        data["group_id"] = op.operacoes_grupo_id
        # para transfer/fatura, account_id fica como from_account_id (mais útil)
        data["account_id"] = data["from_account_id"]
        data["account_name"] = data["from_account_name"]
    return data


def _get_conta_owned(db: Session, conta_id: int, usuario_id: int) -> Optional[ContaBancaria]:
    # Prisma atual é single-tenant no schema de contas; validamos existência.
    # usuario_id é mantido para auditoria/escopo do contrato.
    _ = usuario_id
    return db.query(ContaBancaria).filter(ContaBancaria.conta_id == conta_id).first()


def _get_categoria_owned(db: Session, categoria_id: int, usuario_id: int) -> Optional[Categoria]:
    _ = usuario_id
    return db.query(Categoria).filter(Categoria.categorias_id == categoria_id).first()


def _get_projeto_owned(db: Session, projeto_id: int, usuario_id: int) -> Optional[Projeto]:
    _ = usuario_id
    return db.query(Projeto).filter(Projeto.projeto_id == projeto_id).first()


def _bootstrap_contract() -> dict:
    return {
        "version": "1",
        "auth": {"type": "bearer"},
        "endpoints": [
            {"method": "GET", "path": "/api/agent/bootstrap", "scope": SCOPE_BOOTSTRAP},
            {"method": "GET", "path": "/api/agent/records", "scope": SCOPE_READ},
            {"method": "GET", "path": "/api/agent/records/{id}", "scope": SCOPE_READ},
            {"method": "POST", "path": "/api/agent/records", "scope": SCOPE_WRITE},
            {"method": "PATCH", "path": "/api/agent/records/{id}", "scope": SCOPE_WRITE},
        ],
        "types": {
            "expense": {"required": ["date", "description", "amount_brl", "account_id"]},
            "income": {"required": ["date", "description", "amount_brl", "account_id"]},
            "transfer": {"required": ["date", "description", "amount_brl", "from_account_id", "to_account_id"]},
            "invoice_payment": {"required": ["date", "description", "amount_brl", "from_account_id", "to_account_id"]},
        },
        "notes": [
            "amount_brl deve ser positivo; o sinal vem do type",
            "date em YYYY-MM-DD",
            "idempotency_key obrigatória no POST",
            "PATCH é parcial e exige version (ou updated_at) para controle de concorrência",
        ],
    }


@router.get("/bootstrap")
async def bootstrap(
    request: Request,
    ctx: AgentAuthContext = Depends(require_agent_scope(SCOPE_BOOTSTRAP)),
    db: Session = Depends(get_db),
):
    contas = db.query(ContaBancaria).order_by(ContaBancaria.tipo_conta, ContaBancaria.nome_conta).all()
    categorias = db.query(Categoria).order_by(Categoria.categorias_nome).all()
    projetos = db.query(Projeto).order_by(Projeto.projetos_nome).all()
    payload = {
        "ok": True,
        "user": {"usuario_id": ctx.usuario_id},
        "accounts": [
            {
                "id": c.conta_id,
                "name": c.nome_conta,
                "type_id": c.tipo_conta,
                "type": {1: "corrente", 2: "carteira", 3: "financeiro", 4: "cartao", 5: "investimento", 6: "outro"}.get(c.tipo_conta, "desconhecido"),
                "archived": bool(getattr(c, "conta_arquivada", 0)),
            }
            for c in contas
        ],
        "categories": [
            {
                "id": c.categorias_id,
                "name": c.categorias_nome,
                "parent_id": c.categorias_pai_id,
                "applies_to": ["expense", "income"],  # modelo atual não separa; informado explicitamente
            }
            for c in categorias
        ],
        "projects": [
            {"id": p.projeto_id, "name": p.projetos_nome}
            for p in projetos
        ],
        "contract": _bootstrap_contract(),
    }
    _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=200)
    return JSONResponse(content=payload)


def _validate_common_data(data: dict) -> dict:
    if not isinstance(data, dict):
        raise ValueError("data deve ser um objeto")
    out = {}
    out["date"] = _parse_date(data.get("date"))
    out["description"] = _normalize_description(data.get("description"))
    if not out["description"]:
        raise ValueError("description é obrigatório")
    out["amount_brl"] = _parse_amount_brl(data.get("amount_brl"))
    out["efetivado"] = _parse_bool(data.get("efetivado"), default=False)
    out["projeto_id"] = data.get("projeto_id")
    if out["projeto_id"] is not None:
        if isinstance(out["projeto_id"], bool) or not isinstance(out["projeto_id"], int):
            raise ValueError("projeto_id inválido")
    return out


def _get_record_or_404(db: Session, rec_id: int) -> Operacao:
    op = db.query(Operacao).filter(Operacao.operacoes_id == rec_id).first()
    if not op:
        return None
    return op


@router.get("/records")
async def list_records(
    request: Request,
    type: Optional[str] = Query(default=None),
    account_id: Optional[int] = Query(default=None),
    date_from: Optional[str] = Query(default=None),
    date_to: Optional[str] = Query(default=None),
    limit: int = Query(default=DEFAULT_LIMIT),
    ctx: AgentAuthContext = Depends(require_agent_scope(SCOPE_READ)),
    db: Session = Depends(get_db),
):
    q = db.query(Operacao)
    if type:
        if type not in TYPE_TO_TIPO:
            return _json_error(422, "validation_error", "type inválido")
        if type in ("expense", "income"):
            q = q.filter(Operacao.operacoes_tipo == TYPE_TO_TIPO[type])
        else:
            # transfer/invoice_payment são tipo 4; filtragem fina depois
            q = q.filter(Operacao.operacoes_tipo == 4)
    if account_id:
        q = q.filter(Operacao.operacoes_conta == account_id)
    if date_from:
        try:
            q = q.filter(Operacao.operacoes_data_lancamento >= _parse_date(date_from))
        except ValueError as e:
            return _json_error(422, "validation_error", str(e))
    if date_to:
        try:
            q = q.filter(Operacao.operacoes_data_lancamento <= _parse_date(date_to))
        except ValueError as e:
            return _json_error(422, "validation_error", str(e))

    limit = max(1, min(int(limit or DEFAULT_LIMIT), MAX_LIMIT))
    ops = q.order_by(desc(Operacao.operacoes_data_lancamento), desc(Operacao.operacoes_id)).limit(limit * 2).all()

    items = []
    for op in ops:
        serialized = _serialize_operacao(db, op)
        if type in ("transfer", "invoice_payment") and serialized.get("type") != type:
            continue
        items.append(serialized)
        if len(items) >= limit:
            break

    _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=200)
    return JSONResponse(content={"ok": True, "items": items, "limit": limit})


@router.get("/records/{record_id}")
async def get_record(
    record_id: int,
    request: Request,
    ctx: AgentAuthContext = Depends(require_agent_scope(SCOPE_READ)),
    db: Session = Depends(get_db),
):
    op = _get_record_or_404(db, record_id)
    if not op:
        _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=404, record_id=record_id)
        return _json_error(404, "not_found", "Registro não encontrado.")
    payload = {"ok": True, "record": _serialize_operacao(db, op)}
    _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=200, record_type=payload["record"].get("type"), record_id=record_id)
    return JSONResponse(content=payload)


def _idempo_lookup(db: Session, key_id: int, idempotency_key: str, endpoint: str):
    return db.query(AgentApiIdempotency).filter(
        AgentApiIdempotency.key_id == key_id,
        AgentApiIdempotency.idempotency_key == idempotency_key,
        AgentApiIdempotency.endpoint == endpoint,
    ).first()


def _store_idempo(db: Session, *, key_id: int, idempotency_key: str, endpoint: str, record_type: str, record_id: Optional[int], request_hash: str, response_status: int, response_json: dict):
    row = AgentApiIdempotency(
        key_id=key_id,
        idempotency_key=idempotency_key,
        endpoint=endpoint,
        record_type=record_type,
        record_id=record_id,
        request_hash=request_hash,
        response_status=response_status,
        response_json=response_json,
        created_at=_utcnow(),
    )
    db.add(row)
    db.commit()


def _request_hash(payload: dict) -> str:
    return _sha256_hex(json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str))


def _ensure_category(db: Session, category_id: Optional[int], usuario_id: int) -> Optional[Categoria]:
    if category_id is None:
        return None
    if isinstance(category_id, bool) or not isinstance(category_id, int):
        raise ValueError("category_id inválido")
    cat = _get_categoria_owned(db, category_id, usuario_id)
    if not cat:
        raise LookupError("Categoria não encontrada")
    return cat


def _ensure_project(db: Session, projeto_id: Optional[int], usuario_id: int) -> Optional[Projeto]:
    if projeto_id is None:
        return None
    if isinstance(projeto_id, bool) or not isinstance(projeto_id, int):
        raise ValueError("projeto_id inválido")
    proj = _get_projeto_owned(db, projeto_id, usuario_id)
    if not proj:
        raise LookupError("Projeto não encontrado")
    return proj


def _set_efetivado_fields(op: Operacao, efetivado: bool, dt: date):
    op.operacoes_efetivado = 1 if efetivado else 0
    op.operacoes_data_efetivado = datetime(dt.year, dt.month, dt.day) if efetivado else None


def _mark_agent(op: Operacao, key: AgentApiKey):
    op.operacoes_source = "agent"
    op.operacoes_agent_key_id = key.id
    op.operacoes_updated_at = _utcnow()
    if not op.operacoes_version:
        op.operacoes_version = 1


@router.post("/records")
async def create_record(
    request: Request,
    ctx: AgentAuthContext = Depends(require_agent_scope(SCOPE_WRITE)),
    db: Session = Depends(get_db),
):
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "JSON inválido.")

    if not isinstance(body, dict):
        return _json_error(422, "validation_error", "Body deve ser um objeto JSON.")

    idempotency_key = body.get("idempotency_key")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        return _json_error(422, "validation_error", "idempotency_key é obrigatória.")
    idempotency_key = idempotency_key.strip()[:128]

    endpoint = request.url.path
    req_hash = _request_hash(body)
    existing = _idempo_lookup(db, ctx.key.id, idempotency_key, endpoint)
    if existing:
        if existing.request_hash != req_hash:
            _audit(db, key=ctx.key, endpoint=endpoint, method=request.method, status_code=409, record_type=existing.record_type, record_id=existing.record_id)
            return _json_error(409, "idempotency_conflict", "idempotency_key já usada com payload diferente.")
        return JSONResponse(status_code=existing.response_status, content=existing.response_json)

    rec_type = body.get("type")
    data = body.get("data")
    if rec_type not in TYPE_TO_TIPO:
        return _json_error(422, "validation_error", "type inválido.")

    try:
        common = _validate_common_data(data)
    except ValueError as e:
        return _json_error(422, "validation_error", str(e))

    try:
        projeto = _ensure_project(db, common.get("projeto_id"), ctx.usuario_id)
    except (ValueError, LookupError) as e:
        return _json_error(422, "validation_error", str(e))

    try:
        if rec_type in ("expense", "income"):
            account_id = data.get("account_id")
            if isinstance(account_id, bool) or not isinstance(account_id, int):
                return _json_error(422, "validation_error", "account_id é obrigatório.")
            conta = _get_conta_owned(db, account_id, ctx.usuario_id)
            if not conta:
                return _json_error(404, "not_found", "Conta não encontrada.")
            try:
                categoria = _ensure_category(db, data.get("category_id"), ctx.usuario_id)
            except (ValueError, LookupError) as e:
                code = 404 if isinstance(e, LookupError) else 422
                return _json_error(code, "not_found" if code == 404 else "validation_error", str(e))

            valor = _amount_to_decimal_stored(common["amount_brl"])
            if rec_type == "expense":
                valor = -abs(valor)
            else:
                valor = abs(valor)

            op = Operacao(
                operacoes_data_lancamento=common["date"],
                operacoes_descricao=common["description"],
                operacoes_conta=conta.conta_id,
                operacoes_valor=valor,
                operacoes_tipo=TYPE_TO_TIPO[rec_type],
                operacoes_categoria=categoria.categorias_id if categoria else None,
                operacoes_projeto=projeto.projeto_id if projeto else None,
                operacoes_efetivado=1 if common["efetivado"] else 0,
                operacoes_data_efetivado=datetime(common["date"].year, common["date"].month, common["date"].day) if common["efetivado"] else None,
                operacoes_validacao=1,
                operacoes_agrupado=0,
                operacoes_sem_saldo=0,
                operacoes_version=1,
            )
            _mark_agent(op, ctx.key)
            db.add(op)
            db.commit()
            db.refresh(op)

            payload = {"ok": True, "record": _serialize_operacao(db, op)}
            _store_idempo(db, key_id=ctx.key.id, idempotency_key=idempotency_key, endpoint=endpoint, record_type=rec_type, record_id=op.operacoes_id, request_hash=req_hash, response_status=201, response_json=payload)
            _audit(db, key=ctx.key, endpoint=endpoint, method=request.method, status_code=201, record_type=rec_type, record_id=op.operacoes_id, after_json=payload["record"])
            return JSONResponse(status_code=201, content=payload)

        # transfer / invoice_payment
        from_id = data.get("from_account_id")
        to_id = data.get("to_account_id")
        if isinstance(from_id, bool) or not isinstance(from_id, int) or isinstance(to_id, bool) or not isinstance(to_id, int):
            return _json_error(422, "validation_error", "from_account_id e to_account_id são obrigatórios.")
        if from_id == to_id:
            return _json_error(422, "validation_error", "Contas de origem e destino devem ser diferentes.")

        conta_origem = _get_conta_owned(db, from_id, ctx.usuario_id)
        conta_destino = _get_conta_owned(db, to_id, ctx.usuario_id)
        if not conta_origem or not conta_destino:
            return _json_error(404, "not_found", "Conta de origem ou destino não encontrada.")

        if rec_type == "invoice_payment":
            # pagamento de fatura: destino deve ser cartão
            if conta_destino.tipo_conta != 4:
                return _json_error(422, "validation_error", "Para invoice_payment, to_account_id deve ser conta do tipo cartão.")

        valor = _amount_to_decimal_stored(common["amount_brl"])

        fat_saida = None
        fat_entrada = None
        if conta_origem.tipo_conta == 4:
            fat_saida = get_or_create_fatura(db, conta_origem.conta_id, common["date"])
        if conta_destino.tipo_conta == 4:
            # pagamento de fatura entra na fatura aberta/atual do cartão
            fat_entrada = get_or_create_fatura(db, conta_destino.conta_id, common["date"], pagamento=True)

        op_saida = Operacao(
            operacoes_data_lancamento=common["date"],
            operacoes_descricao=common["description"],
            operacoes_conta=conta_origem.conta_id,
            operacoes_valor=-abs(valor),
            operacoes_tipo=4,
            operacoes_fatura=fat_saida,
            operacoes_projeto=projeto.projeto_id if projeto else None,
            operacoes_efetivado=1 if common["efetivado"] else 0,
            operacoes_data_efetivado=datetime(common["date"].year, common["date"].month, common["date"].day) if common["efetivado"] else None,
            operacoes_validacao=1,
            operacoes_agrupado=0,
            operacoes_sem_saldo=0,
            operacoes_version=1,
        )
        op_entrada = Operacao(
            operacoes_data_lancamento=common["date"],
            operacoes_descricao=common["description"],
            operacoes_conta=conta_destino.conta_id,
            operacoes_valor=abs(valor),
            operacoes_tipo=4,
            operacoes_fatura=fat_entrada,
            operacoes_projeto=projeto.projeto_id if projeto else None,
            operacoes_efetivado=1 if common["efetivado"] else 0,
            operacoes_data_efetivado=datetime(common["date"].year, common["date"].month, common["date"].day) if common["efetivado"] else None,
            operacoes_validacao=1,
            operacoes_agrupado=0,
            operacoes_sem_saldo=0,
            operacoes_version=1,
        )
        _mark_agent(op_saida, ctx.key)
        _mark_agent(op_entrada, ctx.key)
        db.add(op_saida)
        db.add(op_entrada)
        db.flush()
        op_saida.operacoes_transf_rel = op_entrada.operacoes_id
        op_entrada.operacoes_transf_rel = op_saida.operacoes_id
        db.commit()
        db.refresh(op_saida)
        db.refresh(op_entrada)

        if fat_saida:
            recalcular_total_fatura(db, fat_saida)
        if fat_entrada and fat_entrada != fat_saida:
            recalcular_total_fatura(db, fat_entrada)

        record = _serialize_operacao(db, op_saida)
        # garantir type invoice_payment quando pedido
        if rec_type == "invoice_payment":
            record["type"] = "invoice_payment"
        payload = {"ok": True, "record": record}
        _store_idempo(db, key_id=ctx.key.id, idempotency_key=idempotency_key, endpoint=endpoint, record_type=rec_type, record_id=op_saida.operacoes_id, request_hash=req_hash, response_status=201, response_json=payload)
        _audit(db, key=ctx.key, endpoint=endpoint, method=request.method, status_code=201, record_type=rec_type, record_id=op_saida.operacoes_id, after_json=payload["record"])
        return JSONResponse(status_code=201, content=payload)

    except Exception as e:
        db.rollback()
        _audit(db, key=ctx.key, endpoint=endpoint, method=request.method, status_code=500, record_type=rec_type)
        return _json_error(500, "internal_error", "Erro interno ao criar registro.")


def _apply_common_patch(op: Operacao, data: dict, common: dict, *, categoria=None, projeto=None, conta=None):
    if "date" in data:
        op.operacoes_data_lancamento = common["date"]
        # se efetivado, alinhar data_efetivado quando data mudou? manter simples
        if op.operacoes_efetivado:
            op.operacoes_data_efetivado = datetime(common["date"].year, common["date"].month, common["date"].day)
    if "description" in data:
        op.operacoes_descricao = common["description"]
    if "efetivado" in data:
        ref_date = op.operacoes_data_lancamento or common.get("date") or date.today()
        _set_efetivado_fields(op, common["efetivado"], ref_date)
    if categoria is not None or ("category_id" in data):
        op.operacoes_categoria = categoria.categorias_id if categoria else None
    if projeto is not None or ("projeto_id" in data):
        op.operacoes_projeto = projeto.projeto_id if projeto else None
    if conta is not None:
        op.operacoes_conta = conta.conta_id


@router.patch("/records/{record_id}")
async def patch_record(
    record_id: int,
    request: Request,
    ctx: AgentAuthContext = Depends(require_agent_scope(SCOPE_WRITE)),
    db: Session = Depends(get_db),
):
    try:
        body = await request.json()
    except Exception:
        return _json_error(400, "invalid_json", "JSON inválido.")
    if not isinstance(body, dict):
        return _json_error(422, "validation_error", "Body deve ser um objeto JSON.")

    op = _get_record_or_404(db, record_id)
    if not op:
        return _json_error(404, "not_found", "Registro não encontrado.")

    # no type change
    if "type" in body and body.get("type") != _infer_record_type(op, db.query(Operacao).filter(Operacao.operacoes_id == op.operacoes_transf_rel).first() if op.operacoes_transf_rel else None):
        return _json_error(422, "validation_error", "Não é permitido alterar type.")

    expected_version = body.get("version")
    if not isinstance(expected_version, int):
        return _json_error(422, "validation_error", "version é obrigatória para PATCH.")
    if int(op.operacoes_version or 1) != expected_version:
        _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=409, record_type=_infer_record_type(op), record_id=record_id)
        return _json_error(409, "version_conflict", "Versão divergente. Recarregue o registro e tente novamente.")

    data = body.get("data")
    if not isinstance(data, dict) or not data:
        return _json_error(422, "validation_error", "data é obrigatório para PATCH parcial.")

    # normalize only provided fields
    common = {}
    try:
        if "date" in data:
            common["date"] = _parse_date(data.get("date"))
        if "description" in data:
            common["description"] = _normalize_description(data.get("description"))
            if not common["description"]:
                raise ValueError("description não pode ser vazia")
        if "amount_brl" in data:
            common["amount_brl"] = _parse_amount_brl(data.get("amount_brl"))
        if "efetivado" in data:
            common["efetivado"] = _parse_bool(data.get("efetivado"))
        if "projeto_id" in data:
            common["projeto_id"] = data.get("projeto_id")
    except ValueError as e:
        return _json_error(422, "validation_error", str(e))

    before = _serialize_operacao(db, op)
    related = db.query(Operacao).filter(Operacao.operacoes_id == op.operacoes_transf_rel).first() if op.operacoes_transf_rel else None
    rec_type = _infer_record_type(op, related)

    try:
        projeto = _ensure_project(db, common.get("projeto_id"), ctx.usuario_id) if "projeto_id" in common else None
        categoria = _ensure_category(db, data.get("category_id"), ctx.usuario_id) if "category_id" in data else None

        if rec_type in ("expense", "income"):
            conta = None
            if "account_id" in data:
                account_id = data.get("account_id")
                if isinstance(account_id, bool) or not isinstance(account_id, int):
                    return _json_error(422, "validation_error", "account_id inválido")
                conta = _get_conta_owned(db, account_id, ctx.usuario_id)
                if not conta:
                    return _json_error(404, "not_found", "Conta não encontrada.")

            _apply_common_patch(op, data, common, categoria=categoria if "category_id" in data else None, projeto=projeto if "projeto_id" in data else None, conta=conta)
            if "amount_brl" in common:
                valor = _amount_to_decimal_stored(common["amount_brl"])
                op.operacoes_valor = -abs(valor) if rec_type == "expense" else abs(valor)
            if "category_id" in data:
                op.operacoes_categoria = categoria.categorias_id if categoria else None
            if "projeto_id" in data:
                op.operacoes_projeto = projeto.projeto_id if projeto else None

            op.operacoes_version = int(op.operacoes_version or 1) + 1
            op.operacoes_updated_at = _utcnow()
            op.operacoes_source = op.operacoes_source or "agent"
            op.operacoes_agent_key_id = op.operacoes_agent_key_id or ctx.key.id
            db.commit()
            db.refresh(op)
            payload = {"ok": True, "record": _serialize_operacao(db, op)}
            _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=200, record_type=rec_type, record_id=op.operacoes_id, before_json=before, after_json=payload["record"])
            return JSONResponse(content=payload)

        # transfer / invoice_payment: atomic pair update
        if not related:
            return _json_error(409, "invalid_state", "Transferência sem par vinculado.")

        # determine legs
        if Decimal(op.operacoes_valor or 0) < 0:
            out_op, in_op = op, related
        else:
            out_op, in_op = related, op

        # account changes
        if "from_account_id" in data:
            from_id = data.get("from_account_id")
            if isinstance(from_id, bool) or not isinstance(from_id, int):
                return _json_error(422, "validation_error", "from_account_id inválido")
            conta_from = _get_conta_owned(db, from_id, ctx.usuario_id)
            if not conta_from:
                return _json_error(404, "not_found", "Conta de origem não encontrada.")
            out_op.operacoes_conta = conta_from.conta_id
        if "to_account_id" in data:
            to_id = data.get("to_account_id")
            if isinstance(to_id, bool) or not isinstance(to_id, int):
                return _json_error(422, "validation_error", "to_account_id inválido")
            conta_to = _get_conta_owned(db, to_id, ctx.usuario_id)
            if not conta_to:
                return _json_error(404, "not_found", "Conta de destino não encontrada.")
            in_op.operacoes_conta = conta_to.conta_id

        # validate invoice_payment target card
        if rec_type == "invoice_payment":
            conta_to_final = db.query(ContaBancaria).filter(ContaBancaria.conta_id == in_op.operacoes_conta).first()
            if not conta_to_final or conta_to_final.tipo_conta != 4:
                return _json_error(422, "validation_error", "Para invoice_payment, to_account_id deve ser conta do tipo cartão.")

        # amount
        if "amount_brl" in common:
            valor = _amount_to_decimal_stored(common["amount_brl"])
            out_op.operacoes_valor = -abs(valor)
            in_op.operacoes_valor = abs(valor)

        # common fields applied to both
        for target in (out_op, in_op):
            if "date" in common:
                target.operacoes_data_lancamento = common["date"]
            if "description" in common:
                target.operacoes_descricao = common["description"]
            if "efetivado" in common:
                _set_efetivado_fields(target, common["efetivado"], target.operacoes_data_lancamento or common.get("date") or date.today())
            if "projeto_id" in data:
                target.operacoes_projeto = projeto.projeto_id if projeto else None
            target.operacoes_version = int(target.operacoes_version or 1) + 1
            target.operacoes_updated_at = _utcnow()
            target.operacoes_source = target.operacoes_source or "agent"
            target.operacoes_agent_key_id = target.operacoes_agent_key_id or ctx.key.id

        # fatura association for card legs
        old_faturas = {out_op.operacoes_fatura, in_op.operacoes_fatura}
        for target in (out_op, in_op):
            conta = db.query(ContaBancaria).filter(ContaBancaria.conta_id == target.operacoes_conta).first()
            if conta and conta.tipo_conta == 4:
                is_pag = (Decimal(target.operacoes_valor or 0) > 0)
                target.operacoes_fatura = get_or_create_fatura(db, conta.conta_id, target.operacoes_data_lancamento or date.today(), pagamento=is_pag)
            else:
                target.operacoes_fatura = None

        db.commit()
        faturas_to_recalc = set(old_faturas)
        for target in (out_op, in_op):
            db.refresh(target)
            if target.operacoes_fatura:
                faturas_to_recalc.add(target.operacoes_fatura)
        for fid in [f for f in faturas_to_recalc if f]:
            recalcular_total_fatura(db, fid)

        payload = {"ok": True, "record": _serialize_operacao(db, out_op)}
        if rec_type == "invoice_payment":
            payload["record"]["type"] = "invoice_payment"
        _audit(db, key=ctx.key, endpoint=request.url.path, method=request.method, status_code=200, record_type=rec_type, record_id=out_op.operacoes_id, before_json=before, after_json=payload["record"])
        return JSONResponse(content=payload)

    except Exception:
        db.rollback()
        return _json_error(500, "internal_error", "Erro interno ao editar registro.")
