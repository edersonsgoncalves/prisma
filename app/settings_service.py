"""Configurações simples do sistema (app_settings) com fallback para env."""
from __future__ import annotations

import os
from datetime import datetime
from typing import Optional
from urllib.parse import urlsplit

from sqlalchemy.orm import Session

from app.models import AppSetting


def get_setting(db: Session, key: str, default: Optional[str] = None) -> Optional[str]:
    row = db.query(AppSetting).filter(AppSetting.setting_key == key).first()
    if row and row.setting_value is not None and str(row.setting_value).strip() != "":
        return str(row.setting_value)
    return default


def set_setting(db: Session, key: str, value: Optional[str]) -> None:
    row = db.query(AppSetting).filter(AppSetting.setting_key == key).first()
    now = datetime.utcnow()
    val = value.strip() if isinstance(value, str) else value
    if val == "":
        val = None
    if row:
        row.setting_value = val
        row.updated_at = now
        db.add(row)
    else:
        db.add(AppSetting(setting_key=key, setting_value=val, updated_at=now))


def _env_flag(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None:
        return default
    return val.strip().lower() in {"1", "true", "yes", "on"}


def get_pns_public_base_url(db: Optional[Session] = None) -> tuple[str | None, str | None]:
    """Lê e valida PNS_PUBLIC_BASE_URL. Prioridade: DB (app_settings) > env.
    Nunca usa Host/X-Forwarded-Host.
    """
    raw = None
    if db is not None:
        try:
            raw = get_setting(db, "PNS_PUBLIC_BASE_URL")
        except Exception:
            raw = None
    if not raw:
        raw = (os.getenv("PNS_PUBLIC_BASE_URL") or "").strip()
    if not raw:
        return None, "PNS_PUBLIC_BASE_URL não configurada (configure em Configurações > Sistema ou no ambiente)."

    url = raw.strip().rstrip("/")
    try:
        parts = urlsplit(url)
    except Exception:
        return None, "PNS_PUBLIC_BASE_URL inválida."
    scheme = (parts.scheme or "").lower()
    allow_http = _env_flag("PNS_PAIRING_ALLOW_INSECURE_HTTP", False)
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
        return None, "PNS_PUBLIC_BASE_URL inválida: informe apenas a origem (sem caminho/query/fragment)."
    return f"{scheme}://{parts.netloc}", None
