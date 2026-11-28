"""Gerenciamento de dispositivos de ingestão (rotas web autenticadas)."""
from datetime import datetime

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import IngestDevice
from app.templates import templates

router = APIRouter(prefix="/ingest/devices", tags=["ingest-devices"])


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
    return templates.TemplateResponse(
        "ingest_devices.html",
        {"request": request, "sessao": sessao, "devices": devices},
    )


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
