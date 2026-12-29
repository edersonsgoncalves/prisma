"""Gerenciamento de dispositivos de ingestão e pareamento por QR (rotas web autenticadas)."""
from __future__ import annotations

import base64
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
from app.settings_service import get_pns_public_base_url
from app.templates import templates

router = APIRouter(prefix="/ingest/devices", tags=["ingest-devices"])

PAIRING_TTL_MINUTES = 5
PAIRING_CLEANUP_HOURS = 24
PAIR_CODE_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")


def _hash_code(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


def _get_pns_public_base_url(db: Session | None = None) -> tuple[str | None, str | None]:
    """Lê e valida PNS_PUBLIC_BASE_URL (DB > env). Nunca usa Host/X-Forwarded-Host."""
    return get_pns_public_base_url(db)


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
    active = (
        db.query(IngestPairingCode)
        .filter(
            IngestPairingCode.owner_id == owner_id,
            IngestPairingCode.used_at.is_(None),
            IngestPairingCode.cancelled_at.is_(None),
            IngestPairingCode.expires_at > now,
        )
        .all()
    )
    for pairing in active:
        pairing.cancelled_at = now
        _revoke_unused_device(db, pairing)


def _revoke_unused_device(db: Session, pairing: IngestPairingCode) -> bool:
    """Revoga o dispositivo criado junto ao pareamento se ele ainda nunca conectou.

    O código de pareamento é também o token do dispositivo; por isso um pareamento
    cancelado/expirado sem uso precisa invalidar o token correspondente.
    """
    if pairing.device_id is None or pairing.used_at is not None:
        return False
    device = db.query(IngestDevice).filter(IngestDevice.id == pairing.device_id).first()
    if device is not None and device.revoked == 0 and device.last_seen_at is None:
        device.revoked = 1
        db.add(device)
        return True
    return False


def _expire_unused_devices(db: Session, owner_id: int, now: datetime) -> None:
    """Revoga dispositivos de pareamentos expirados que nunca conectaram (lazy)."""
    expired = (
        db.query(IngestPairingCode)
        .filter(
            IngestPairingCode.owner_id == owner_id,
            IngestPairingCode.used_at.is_(None),
            IngestPairingCode.cancelled_at.is_(None),
            IngestPairingCode.expires_at <= now,
            IngestPairingCode.device_id.isnot(None),
        )
        .all()
    )
    changed = False
    for pairing in expired:
        changed = _revoke_unused_device(db, pairing) or changed
    if changed:
        db.commit()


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
    _expire_unused_devices(db, owner_id, datetime.now())
    devices = (
        db.query(IngestDevice)
        .filter(IngestDevice.owner_id == owner_id)
        .order_by(IngestDevice.created_at.desc(), IngestDevice.id.desc())
        .all()
    )
    base_url, base_url_error = _get_pns_public_base_url(db)
    return templates.TemplateResponse(
        "ingest_devices.html",
        {
            "request": request,
            "sessao": sessao,
            "devices": devices,
            "pns_public_base_url": base_url,
            "pns_public_base_url_error": base_url_error,
            "created_device_token": None,
            "created_device_name": None,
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

    base_url, base_url_error = _get_pns_public_base_url(db)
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

    # O código de pareamento é também o token do dispositivo: o aparelho pode usá-lo
    # direto como Bearer (app sem fluxo de troca via POST /ingest/pair).
    device = IngestDevice(
        owner_id=owner_id,
        name=name,
        token_hash=code_hash,
        revoked=0,
        created_at=now,
        last_seen_at=None,
    )
    db.add(device)
    db.flush()

    pairing = IngestPairingCode(
        owner_id=owner_id,
        code_hash=code_hash,
        device_name=name,
        created_at=now,
        expires_at=expires_at,
        used_at=None,
        cancelled_at=None,
        device_id=device.id,
    )
    db.add(pairing)
    db.commit()
    db.refresh(pairing)

    payload_obj = {"v": 1, "url": base_url, "code": code}
    # QR como URL para câmeras normais abrirem uma página (código vai no fragmento, não ao servidor).
    payload_b64 = base64.urlsafe_b64encode(json.dumps(payload_obj, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
    qr_payload = f"{base_url}/ingest/devices/pairing/claim#{payload_b64}"
    qr_svg = _qr_svg(qr_payload)

    response = templates.TemplateResponse(
        "ingest_pairing.html",
        {
            "request": request,
            "sessao": sessao,
            "pairing": pairing,
            "qr_svg": qr_svg,
            "pair_code": code,
            "pair_url": base_url,
            "expires_in_seconds": PAIRING_TTL_MINUTES * 60,
        },
    )
    response.headers["Cache-Control"] = "no-store"
    # código exibido apenas nesta resposta (não persistido/logado)
    return response


@router.post("/manual-token", response_class=HTMLResponse)
async def criar_token_manual(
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

    now = datetime.now()
    token = secrets.token_urlsafe(32)
    token_hash = _hash_code(token)
    device = IngestDevice(
        owner_id=owner_id,
        name=name,
        token_hash=token_hash,
        revoked=0,
        created_at=now,
        last_seen_at=None,
    )
    db.add(device)
    db.commit()
    db.refresh(device)

    devices = (
        db.query(IngestDevice)
        .filter(IngestDevice.owner_id == owner_id)
        .order_by(IngestDevice.created_at.desc(), IngestDevice.id.desc())
        .all()
    )
    base_url, base_url_error = _get_pns_public_base_url(db)
    resp = templates.TemplateResponse(
        "ingest_devices.html",
        {
            "request": request,
            "sessao": sessao,
            "devices": devices,
            "pns_public_base_url": base_url,
            "pns_public_base_url_error": base_url_error,
            "created_device_token": token,
            "created_device_name": name,
        },
    )
    resp.headers["Cache-Control"] = "no-store"
    return resp


@router.get("/pairing/claim", response_class=HTMLResponse)
async def pairing_claim_page(request: Request):
    # Página pública: o código fica no fragmento (#...) e é lido só no browser.
    html = """<!DOCTYPE html>
<html lang="pt-BR"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Parear dispositivo - Prisma</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;padding:24px;background:#13121B;color:#E4E1EE;font-family:system-ui,sans-serif}
.card{max-width:520px;width:100%;background:#1B1B24;border:1px solid #464555;border-radius:16px;padding:24px}
h1{margin:0 0 8px;font-size:22px}p{color:#C7C4D8;font-size:14px;line-height:1.5}
.code{width:100%;box-sizing:border-box;padding:10px 12px;border-radius:8px;border:1px solid #464555;background:#1F1F28;color:#E4E1EE;font-family:monospace;font-size:12px}
.btn{display:inline-block;margin-top:10px;padding:10px 14px;border-radius:8px;border:0;background:#4F46E5;color:#fff;font-weight:600;cursor:pointer}
.muted{font-size:12px;color:#C7C4D8;margin-top:12px}
.err{color:#fca5a5}
</style></head><body><div class="card">
<h1>Parear dispositivo</h1>
<p id="msg">Lendo dados do pareamento...</p>
<div id="box" style="display:none">
  <p><b>URL do servidor</b></p>
  <input id="url" class="code" readonly>
  <p style="margin-top:12px"><b>Código de pareamento</b></p>
  <input id="code" class="code" readonly>
  <button class="btn" id="copy" type="button">Copiar código</button>
  <p class="muted">Abra o app PNS e use a opção de pareamento (leitura de QR ou código manual, se disponível). Se o app ainda não tiver leitura de QR/código, ele precisa ser atualizado.</p>
</div>
<p id="err" class="err" style="display:none"></p>
</div>
<script>
(function(){
  function b64urlToUtf8(s){
    s=s.replace(/-/g,'+').replace(/_/g,'/');
    while(s.length%4) s+='=';
    return decodeURIComponent(escape(atob(s)));
  }
  try{
    var frag=(location.hash||'').replace(/^#/,'');
    if(!frag) throw new Error('Dados ausentes no QR.');
    var obj=JSON.parse(b64urlToUtf8(frag));
    if(!obj.code||!obj.url) throw new Error('QR inválido.');
    document.getElementById('msg').textContent='Use estes dados no app PNS para concluir o pareamento.';
    document.getElementById('url').value=obj.url;
    document.getElementById('code').value=obj.code;
    document.getElementById('box').style.display='block';
    document.getElementById('copy').onclick=function(){
      navigator.clipboard.writeText(obj.code).then(function(){document.getElementById('copy').textContent='Copiado';});
    };
  }catch(e){
    document.getElementById('msg').style.display='none';
    var er=document.getElementById('err'); er.style.display='block'; er.textContent='Não foi possível ler o QR. ' + (e.message||'');
  }
})();
</script></body></html>"""
    return HTMLResponse(content=html, headers={"Cache-Control": "no-store"})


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
    # Revogação lazy de pareamento expirado sem uso (o código é o token do dispositivo).
    _expire_unused_devices(db, owner_id, now)
    db.refresh(pairing)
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
        # cancelar o pareamento revoga o token recém-gerado se o aparelho nunca conectou
        _revoke_unused_device(db, pairing)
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
    # Revogação lazy de pareamento expirado sem uso (o código é o token do dispositivo).
    _expire_unused_devices(db, owner_id, now)
    db.refresh(pairing)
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
