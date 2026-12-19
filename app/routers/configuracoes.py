"""Configurações - API de Agentes."""

from __future__ import annotations

import hashlib
import secrets
from datetime import datetime

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import AgentApiKey
from app.templates import templates

router = APIRouter(prefix="/configuracoes", tags=["configuracoes"])

ALL_SCOPES = ["agent:bootstrap", "agent:read", "agent:write"]


def _hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@router.get("/api-agentes", response_class=HTMLResponse)
async def api_agentes_page(request: Request, db: Session = Depends(get_db), sessao: dict = Depends(require_login)):
    keys = (
        db.query(AgentApiKey)
        .filter(AgentApiKey.usuario_id == sessao["id"])
        .order_by(AgentApiKey.created_at.desc())
        .all()
    )
    return templates.TemplateResponse("configuracoes_api_agentes.html", {
        "request": request,
        "sessao": sessao,
        "keys": keys,
        "all_scopes": ALL_SCOPES,
        "created_key": None,
        "created_name": None,
    })


@router.post("/api-agentes/criar", response_class=HTMLResponse)
async def api_agentes_criar(
    request: Request,
    nome: str = Form(...),
    scopes: list[str] = Form(default=[]),
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    nome = (nome or "").strip()
    if not nome:
        nome = "Agente"
    selected = [s for s in scopes if s in ALL_SCOPES]
    if not selected:
        selected = ALL_SCOPES.copy()

    plain = "prisma_agent_" + secrets.token_urlsafe(32)
    row = AgentApiKey(
        usuario_id=sessao["id"],
        nome=nome[:100],
        key_hash=_hash_token(plain),
        key_prefix=plain[:12],
        scopes_json=selected,
        created_at=datetime.utcnow(),
    )
    db.add(row)
    db.commit()
    db.refresh(row)

    keys = (
        db.query(AgentApiKey)
        .filter(AgentApiKey.usuario_id == sessao["id"])
        .order_by(AgentApiKey.created_at.desc())
        .all()
    )
    return templates.TemplateResponse("configuracoes_api_agentes.html", {
        "request": request,
        "sessao": sessao,
        "keys": keys,
        "all_scopes": ALL_SCOPES,
        "created_key": plain,
        "created_name": row.nome,
    })


@router.post("/api-agentes/{key_id}/revogar")
async def api_agentes_revogar(
    key_id: int,
    request: Request,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    row = db.query(AgentApiKey).filter(AgentApiKey.id == key_id, AgentApiKey.usuario_id == sessao["id"]).first()
    if row and row.revoked_at is None:
        row.revoked_at = datetime.utcnow()
        db.commit()
    return RedirectResponse(url="/configuracoes/api-agentes", status_code=303)
