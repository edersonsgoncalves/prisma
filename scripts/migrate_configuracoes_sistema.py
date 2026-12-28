"""
Cria tabelas para configurações do sistema e redefinição de senha.

Uso:
  python scripts/migrate_configuracoes_sistema.py
"""
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import text
from app.database import engine

DDL = [
    """
    CREATE TABLE IF NOT EXISTS app_settings (
        setting_key VARCHAR(100) NOT NULL PRIMARY KEY,
        setting_value TEXT NULL,
        updated_at DATETIME NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS password_reset_tokens (
        id INT AUTO_INCREMENT PRIMARY KEY,
        user_id INT NOT NULL,
        token_hash VARCHAR(64) NOT NULL,
        expires_at DATETIME NOT NULL,
        used_at DATETIME NULL,
        created_at DATETIME NOT NULL,
        created_by INT NULL,
        UNIQUE KEY uq_password_reset_token_hash (token_hash),
        KEY ix_password_reset_user_id (user_id),
        KEY ix_password_reset_expires_at (expires_at),
        CONSTRAINT fk_password_reset_user FOREIGN KEY (user_id) REFERENCES usuarios(usuario_id)
    )
    """,
]


def main():
    with engine.begin() as conn:
        for stmt in DDL:
            conn.execute(text(stmt))
            # print a short name
            name = stmt.split("EXISTS",1)[1].split("(")[0].strip() if "EXISTS" in stmt else "(stmt)"
            print(f"ok: {name}")
    print("Concluído.")


if __name__ == "__main__":
    main()
