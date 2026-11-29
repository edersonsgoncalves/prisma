"""Gerenciamento de dispositivos de ingestão e pareamento por QR (rotas web autenticadas)."""
from __future__ import annotations

import hashlib
import io
import json
import os
import re
import secrets
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import segno
from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import IngestDevice, IngestPairingCode
from app.templates import templates

router = APIRouter(prefix="/ingest/devices", tags=["ingest-devices"])

PAIRING_TTL_MINUTES = 5
PAIRING_CLEANUP_HOURS = 24
PAIR_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _get_pns_public_base_url() -> tuple[str | None, str | None]:
    """Lê e valida PNS_PUBLIC_BASE_URL. Nunca usa Host/X-Forwarded-Host."""
    raw = (os.getenv("PNS_PUBLIC_BASE_URL") or "").strip()
    if not raw:
        return None, "PNS_PUBLIC_BASE_URL não configurada no ambiente."
    url = raw.rstrip("/")
    try:
        parts = urlsplit(url)
    except Exception:
        return None, "PNS_PUBLIC_BASE_URL inválida."
    scheme = (parts.scheme or "").lower()
    allow_http = (os.getenv("PNS_PAIRING_ALLOW_INSECURE_HTTP") or "").lower() in {"1", "true", "yes", "on"}
    if scheme == "https":
        pass
    elif scheme == "http" and allow_http:
        pass
    else:
        return None, "PNS_PUBLIC_BASE_URL deve usar https:// (http:// apenas com PNS_PAIRING_ALLOW_INSECURE_HTTP=true em desenvolvimento)."
    if not parts.netloc:
        return None, "PNS_PUBLIC_BASE_URL inválida: host ausente."
    if parts.username or parts.password:
        return None, "PNS_PUBLIC_BASE_URL inválida: não deve conter credenciais."
    if parts.path or parts.query or parts.fragment:
        # permite apenas base sem path/query/fragment
        return None, "PNS_PUBLIC_BASE_URL inválida: informe apenas a origem (sem caminho/query/fragment)."
    return f"{scheme}://{parts.netloc}", None


def _qr_svg(data: str) -> str:
    qr = segno.make(data, error="M")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", xmldecl=False, svgns=True, scale=4, border=2, dark="#000000", light="#ffffff")
    return buf.getvalue().decode("utf-8")


def _cleanup_old_codes(db: Session, owner_id: int, now: datetime) -> None:
    cutoff = now - timedelta(hours=PAIRING_CLEANUP_HOURS)
    (
        db.query(IngestPairingCode)
        .filter(IngestPairingCode.owner_id == owner_id, IngestPairingCode.created_at < cutoff)
        .delete(synchronize_session=False)
    )


def _cancel_active_codes(db: Session, owner_id: int, now: datetime) -> None:
    (
        db.query(IngestPairingCode)
        .filter(
            IngestPairingCode.owner_id == owner_id,
            IngestPairingCode.used_at.is_(None),
            IngestPairingCode.cancelled_at.is_(None),
            IngestPairingCode.expires_at > now,
        )
        .update({IngestPairingCode.cancelled_at: now}, synchronize_session=False)
    )


def _pairing_status(code: IngestPairingCode, now: datetime) -> str:
    if code.cancelled_at is not None:
        return "cancelled"
    if code.used_at is not None:
        return "used"
    if code.expires_at <= now:
        return "expired"
    return "pending"


@router.get("", response_class=HTMLResponse)
async def listar_dispositivos(
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = sessao.get("id")
    devices = (
        db.query(IngestDevice)
        .filter(IngestDevice.owner_id == owner_id)
        .order_by(IngestDevice.created_at.desc(), IngestDevice.id.desc())
        .all()
    )
    base_url, base_url_error = _get_pns_public_base_url()
    return templates.TemplateResponse(
        "ingest_devices.html",
        {
            "request": request,
            "sessao": sessao,
            "devices": devices,
            "pns_public_base_url": base_url,
            "pns_public_base_url_error": base_url_error,
        },
    )


@router.post("/pairing", response_class=HTMLResponse)
async def criar_pareamento(
    request: Request,
    device_name: str = Form(...),
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = sessao.get("id")
    name = (device_name or "").strip()
    if not name or len(name) > 80:
        return templates.TemplateResponse(
            "error.html",
            {"request": request, "sessao": sessao, "status_code": 422, "detail": "Nome do dispositivo deve ter 1..80 caracteres."},
            status_code=422,
        )

    base_url, base_url_error = _get_pns_public_base_url()
    if base_url_error:
        return templates.TemplateResponse(
            "error.html",
            {"request": request, "sessao": sessao, "status_code": 503, "detail": f"Pareamento indisponível: {base_url_error}"},
            status_code=503,
        )

    now = datetime.now()
    _cleanup_old_codes(db, owner_id, now)
    _cancel_active_codes(db, owner_id, now)

    code = secrets.token_urlsafe(24)
    if not PAIR_CODE_RE.match(code):
        # defesa em profundidade; token_urlsafe(24) gera 32 chars válidos
        code = secrets.token_urlsafe(24)
    code_hash = _hash_code(code)
    expires_at = now + timedelta(minutes=PAIRING_TTL_MINUTES)
    pairing = IngestPairingCode(
        owner_id=owner_id,
        code_hash=code_hash,
        device_name=name,
        created_at=now,
        expires_at=expires_at,
        used_at=None,
        cancelled_at=None,
        device_id=None,
    )
    db.add(pairing)
    db.commit()
    db.refresh(pairing)

    qr_payload = json.dumps({"v": 1, "url": base_url, "code": code}, separators=(",", ":"))
    qr_svg = _qr_svg(qr_payload)

    response = templates.TemplateResponse(
        "ingest_pairing.html",
        {
            "request": request,
            "sessao": sessao,
            "pairing": pairing,
            "qr_svg": qr_svg,
            "expires_in_seconds": PAIRING_TTL_MINUTES * 60,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    # o código em texto puro sai de escopo aqui; nunca persistido/logado
    return response


@router.get("/pairing/{pairing_id}/status")
async def status_pareamento(
    pairing_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = sessao.get("id")
    pairing = (
        db.query(IngestPairingCode)
        .filter(IngestPairingCode.id == pairing_id, IngestPairingCode.owner_id == owner_id)
        .first()
    )
    if not pairing:
        return JSONResponse(status_code=404, content={"detail": "Pareamento não encontrado"})
    now = datetime.now()
    return JSONResponse(
        content={"status": _pairing_status(pairing, now), "device_name": pairing.device_name}
    )


@router.post("/pairing/{pairing_id}/cancel")
async def cancelar_pareamento(
    pairing_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = sessao.get("id")
    pairing = (
        db.query(IngestPairingCode)
        .filter(IngestPairingCode.id == pairing_id, IngestPairingCode.owner_id == owner_id)
        .first()
    )
    if not pairing:
        return JSONResponse(status_code=404, content={"detail": "Pareamento não encontrado"})
    now = datetime.now()
    if pairing.used_at is None and pairing.cancelled_at is None and pairing.expires_at > now:
        pairing.cancelled_at = now
        db.add(pairing)
        db.commit()
    return JSONResponse(content={"status": _pairing_status(pairing, now)})


@router.get("/pairing/{pairing_id}", response_class=HTMLResponse)
async def pagina_pareamento(
    pairing_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = sessao.get("id")
    pairing = (
        db.query(IngestPairingCode)
        .filter(IngestPairingCode.id == pairing_id, IngestPairingCode.owner_id == owner_id)
        .first()
    )
    if not pairing:
        return templates.TemplateResponse(
            "error.html",
            {"request": request, "sessao": sessao, "status_code": 404, "detail": "Pareamento não encontrado"},
            status_code=404,
        )
    now = datetime.now()
    status = _pairing_status(pairing, now)
    response = templates.TemplateResponse(
        "ingest_pairing_status.html",
        {"request": request, "sessao": sessao, "pairing": pairing, "status": status},
    )
    response.headers["Cache-Control"] = "no-store"
    return response


@router.post("/{device_id}/revoke")
async def revogar_dispositivo(
    device_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = sessao.get("id")
    device = (
        db.query(IngestDevice)
        .filter(IngestDevice.id == device_id, IngestDevice.owner_id == owner_id)
        .first()
    )
    if not device:
        return templates.TemplateResponse(
            "error.html",
            {"request": request, "sessao": sessao, "status_code": 404, "detail": "Dispositivo não encontrado"},
            status_code=404,
        )
    device.revoked = 1
    device.last_seen_at = device.last_seen_at or datetime.now()
    db.add(device)
    db.commit()
    return RedirectResponse(url="/ingest/devices", status_code=303)
