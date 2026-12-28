"""
routers/auth.py — Rotas de login e logout.
"""
from pathlib import Path
import hashlib
from datetime import datetime

from fastapi import APIRouter, Request, Depends, Form
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session

from app.database import get_db
from app.auth import verificar_credenciais, criar_sessao, encerrar_sessao, ler_sessao, hash_senha
from app.models import PasswordResetToken, Usuario

router = APIRouter(tags=["auth"])

BASE_DIR = Path(__file__).resolve().parent.parent
from app.templates import templates


@router.get("/login", response_class=HTMLResponse)
async def login_page(request: Request):
    # Se já logado, redireciona
    if ler_sessao(request):
        return RedirectResponse(url="/dashboard", status_code=302)
    return templates.TemplateResponse("auth/login.html", {"request": request, "erro": None})


@router.post("/login")
async def login_post(
    request: Request,
    login: str = Form(...),
    senha: str = Form(...),
    db: Session = Depends(get_db),
):
    usuario = verificar_credenciais(db, login, senha)
    if not usuario:
        return templates.TemplateResponse(
            "auth/login.html",
            {"request": request, "erro": "Login ou senha inválidos."},
            status_code=401,
        )
    response = RedirectResponse(url="/dashboard", status_code=302)
    criar_sessao(response, usuario.usuario_id, usuario.usuario_login)
    return response


@router.post("/logout")
async def logout():
    response = RedirectResponse(url="/login", status_code=303)
    encerrar_sessao(response)
    return response


def _hash_token_sha256(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


@router.get("/reset-senha", response_class=HTMLResponse)
async def reset_senha_page(request: Request, token: str = "", db: Session = Depends(get_db)):
    token = (token or "").strip()
    erro = None
    valido = False
    if not token:
        erro = "Token ausente."
    else:
        th = _hash_token_sha256(token)
        row = db.query(PasswordResetToken).filter(PasswordResetToken.token_hash == th).first()
        now = datetime.utcnow()
        if not row or row.used_at is not None or row.expires_at < now:
            erro = "Link inválido ou expirado."
        else:
            valido = True
    return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": erro, "valido": valido, "token": token})


@router.post("/reset-senha", response_class=HTMLResponse)
async def reset_senha_post(
    request: Request,
    token: str = Form(...),
    senha: str = Form(...),
    senha2: str = Form(...),
    db: Session = Depends(get_db),
):
    token = (token or "").strip()
    if not token:
        return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": "Token ausente.", "valido": False, "token": ""}, status_code=400)
    if not senha or len(senha) < 6:
        return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": "A senha deve ter ao menos 6 caracteres.", "valido": True, "token": token}, status_code=400)
    if senha != senha2:
        return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": "As senhas não conferem.", "valido": True, "token": token}, status_code=400)

    th = _hash_token_sha256(token)
    row = db.query(PasswordResetToken).filter(PasswordResetToken.token_hash == th).first()
    now = datetime.utcnow()
    if not row or row.used_at is not None or row.expires_at < now:
        return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": "Link inválido ou expirado.", "valido": False, "token": ""}, status_code=400)

    user = db.query(Usuario).filter(Usuario.usuario_id == row.user_id).first()
    if not user or int(user.usuario_ativo or 0) != 1:
        return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": "Usuário inválido ou inativo.", "valido": False, "token": ""}, status_code=400)

    user.usuario_senha = hash_senha(senha)
    row.used_at = now
    # invalida outros tokens do usuário
    outros = db.query(PasswordResetToken).filter(
        PasswordResetToken.user_id == user.usuario_id,
        PasswordResetToken.used_at.is_(None),
    ).all()
    for t in outros:
        t.used_at = now
    db.commit()
    return templates.TemplateResponse("auth/reset_senha.html", {"request": request, "erro": None, "valido": False, "token": "", "sucesso": True})
