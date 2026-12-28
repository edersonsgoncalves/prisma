"""Configurações - API de Agentes / Sistema / Usuários."""

from __future__ import annotations

import hashlib
import os
import secrets
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import hash_senha, require_login
from app.database import get_db
from app.models import AgentApiKey, PasswordResetToken, Usuario
from app.settings_service import get_pns_public_base_url, get_setting, set_setting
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


def _hash_token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _reset_link(request: Request, token: str) -> str:
    # usa base da requisição atual (admin autenticado). Não logar o token.
    base = str(request.base_url).rstrip("/")
    return f"{base}/reset-senha?token={token}"


@router.get("/sistema", response_class=HTMLResponse)
async def sistema_page(request: Request, db: Session = Depends(get_db), sessao: dict = Depends(require_login)):
    pns_url, pns_error = get_pns_public_base_url(db)
    pns_env = (os.getenv("PNS_PUBLIC_BASE_URL") or "").strip()
    pns_db = get_setting(db, "PNS_PUBLIC_BASE_URL") or ""
    usuarios = db.query(Usuario).order_by(Usuario.usuario_id.asc()).all()
    return templates.TemplateResponse("configuracoes_sistema.html", {
        "request": request,
        "sessao": sessao,
        "usuarios": usuarios,
        "pns_url": pns_url,
        "pns_error": pns_error,
        "pns_env": pns_env,
        "pns_db": pns_db,
        "msg": request.query_params.get("msg"),
        "erro": request.query_params.get("erro"),
        "reset_link": None,
        "reset_user": None,
    })


@router.post("/sistema/pns")
async def sistema_salvar_pns(
    request: Request,
    pns_public_base_url: str = Form(""),
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    val = (pns_public_base_url or "").strip().rstrip("/")
    # valida usando a mesma regra (sem db para validar o valor em si; mas aqui validamos direto)
    if val:
        # validação básica reaproveitando lógica do service
        os.environ.get("PNS_PAIRING_ALLOW_INSECURE_HTTP")  # noop
        # usa set temporário via service: valida chamando set + leitura
        from urllib.parse import urlsplit
        try:
            parts = urlsplit(val)
        except Exception:
            return RedirectResponse(url="/configuracoes/sistema?erro=PNS_PUBLIC_BASE_URL+inv%C3%A1lida", status_code=303)
        scheme = (parts.scheme or "").lower()
        allow_http = (os.getenv("PNS_PAIRING_ALLOW_INSECURE_HTTP") or "").lower() in {"1", "true", "yes", "on"}
        if scheme not in ("https", "http") or (scheme == "http" and not allow_http):
            return RedirectResponse(url="/configuracoes/sistema?erro=PNS_PUBLIC_BASE_URL+deve+usar+https%3A%2F%2F+(ou+http+apenas+em+dev)", status_code=303)
        if not parts.netloc or parts.username or parts.password or parts.path or parts.query or parts.fragment:
            return RedirectResponse(url="/configuracoes/sistema?erro=PNS_PUBLIC_BASE_URL+inv%C3%A1lida+(use+apenas+a+origem)", status_code=303)
        val = f"{scheme}://{parts.netloc}"
    set_setting(db, "PNS_PUBLIC_BASE_URL", val or None)
    db.commit()
    return RedirectResponse(url="/configuracoes/sistema?msg=PNS_PUBLIC_BASE_URL+salva", status_code=303)


@router.post("/usuarios/criar", response_class=HTMLResponse)
async def usuarios_criar(
    request: Request,
    nome: str = Form(""),
    login: str = Form(...),
    senha: str = Form(""),
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    login = (login or "").strip()
    nome = (nome or "").strip() or None
    if not login:
        return RedirectResponse(url="/configuracoes/sistema?erro=Login+obrigat%C3%B3rio", status_code=303)
    existing = db.query(Usuario).filter(Usuario.usuario_login == login).first()
    if existing:
        return RedirectResponse(url="/configuracoes/sistema?erro=Login+j%C3%A1+existe", status_code=303)
    if not senha or len(senha) < 6:
        return RedirectResponse(url="/configuracoes/sistema?erro=Senha+deve+ter+ao+menos+6+caracteres", status_code=303)
    u = Usuario(usuario_login=login, usuario_nome=nome, usuario_senha=hash_senha(senha), usuario_ativo=1)
    db.add(u)
    db.commit()
    return RedirectResponse(url="/configuracoes/sistema?msg=Usu%C3%A1rio+criado", status_code=303)


@router.post("/usuarios/{user_id}/toggle-ativo")
async def usuarios_toggle_ativo(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    u = db.query(Usuario).filter(Usuario.usuario_id == user_id).first()
    if not u:
        return RedirectResponse(url="/configuracoes/sistema?erro=Usu%C3%A1rio+n%C3%A3o+encontrado", status_code=303)
    # evita desativar a si mesmo acidentalmente
    if u.usuario_id == sessao.get("id") and int(u.usuario_ativo or 0) == 1:
        return RedirectResponse(url="/configuracoes/sistema?erro=Voc%C3%AA+n%C3%A3o+pode+desativar+seu+pr%C3%B3prio+usu%C3%A1rio", status_code=303)
    u.usuario_ativo = 0 if int(u.usuario_ativo or 0) == 1 else 1
    db.commit()
    return RedirectResponse(url="/configuracoes/sistema?msg=Status+do+usu%C3%A1rio+atualizado", status_code=303)


@router.post("/usuarios/{user_id}/gerar-reset-link", response_class=HTMLResponse)
async def usuarios_gerar_reset_link(
    user_id: int,
    request: Request,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    u = db.query(Usuario).filter(Usuario.usuario_id == user_id).first()
    if not u:
        return RedirectResponse(url="/configuracoes/sistema?erro=Usu%C3%A1rio+n%C3%A3o+encontrado", status_code=303)

    # invalida tokens anteriores não usados
    now = datetime.utcnow()
    antigos = db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == u.usuario_id,
        PasswordResetToken.used_at.is_(None),
    ).all()
    for t in antigos:
        t.used_at = now  # invalida

    token = secrets.token_urlsafe(32)
    row = PasswordResetToken(
        user_id=u.usuario_id,
        token_hash=_hash_token_sha256(token),
        expires_at=now + timedelta(minutes=60),
        used_at=None,
        created_at=now,
        created_by=sessao.get("id"),
    )
    db.add(row)
    db.commit()

    pns_url, pns_error = get_pns_public_base_url(db)
    pns_env = (os.getenv("PNS_PUBLIC_BASE_URL") or "").strip()
    pns_db = get_setting(db, "PNS_PUBLIC_BASE_URL") or ""
    usuarios = db.query(Usuario).order_by(Usuario.usuario_id.asc()).all()
    return templates.TemplateResponse("configuracoes_sistema.html", {
        "request": request,
        "sessao": sessao,
        "usuarios": usuarios,
        "pns_url": pns_url,
        "pns_error": pns_error,
        "pns_env": pns_env,
        "pns_db": pns_db,
        "msg": f"Link de redefinição gerado para {u.usuario_login} (válido por 60 min, uso único).",
        "erro": None,
        "reset_link": _reset_link(request, token),
        "reset_user": u.usuario_login,
    })
