import argparse
import os
import sys
from pathlib import Path

# Adiciona o diretório raiz ao sys.path para importar app
sys.path.append(str(Path(__file__).resolve().parent.parent))

from sqlalchemy import create_engine, text


def _exec(conn, sql: str, label: str):
    print(f"Aplicando: {label}...")
    conn.execute(text(sql))
    conn.commit()
    print(f"OK: {label}")


def _resolve_engine(database_url: str | None = None):
    url = database_url or os.getenv("INGEST_MIGRATION_DATABASE_URL")
    if url:
        return create_engine(url, pool_pre_ping=True)
    from app.database import engine  # fallback padrão do app
    return engine


def _table_exists(conn, table: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT COUNT(*) AS c
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = :table
            """
        ),
        {"table": table},
    ).mappings().first()
    return bool(row and int(row["c"]) > 0)


def migrate(database_url: str | None = None):
    engine = _resolve_engine(database_url)
    db_name = getattr(engine.url, "database", None)
    print(f"Iniciando migração ingest_pairing_codes no banco '{db_name}'...")

    with engine.connect() as conn:
        if _table_exists(conn, "ingest_pairing_codes"):
            print("OK: ingest_pairing_codes já existe (idempotente)")
        else:
            _exec(
                conn,
                """
                CREATE TABLE IF NOT EXISTS ingest_pairing_codes (
                    id INT NOT NULL AUTO_INCREMENT,
                    owner_id INT NOT NULL,
                    code_hash CHAR(64) NOT NULL,
                    device_name VARCHAR(80) NOT NULL,
                    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    expires_at DATETIME NOT NULL,
                    used_at DATETIME NULL,
                    cancelled_at DATETIME NULL,
                    device_id INT NULL,
                    PRIMARY KEY (id),
                    UNIQUE KEY uq_pairing_code_hash (code_hash),
                    KEY ix_pairing_owner_expires (owner_id, expires_at),
                    CONSTRAINT fk_pairing_owner FOREIGN KEY (owner_id) REFERENCES usuarios(usuario_id),
                    CONSTRAINT fk_pairing_device FOREIGN KEY (device_id) REFERENCES ingest_devices(id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """,
                "create ingest_pairing_codes",
            )

    print("Migração concluída com sucesso!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migração: tabela ingest_pairing_codes para pareamento por QR")
    parser.add_argument("--database-url", dest="database_url", help="URL SQLAlchemy do banco alvo (override)")
    args = parser.parse_args()
    migrate(database_url=args.database_url)
