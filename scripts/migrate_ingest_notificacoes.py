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


def migrate(database_url: str | None = None):
    engine = _resolve_engine(database_url)
    db_name = getattr(engine.url, "database", None)
    print(f"Iniciando migração ingest_devices/pending_transactions no banco '{db_name}'...")
    with engine.connect() as conn:
        _exec(conn, """
            CREATE TABLE IF NOT EXISTS ingest_devices (
                id INT NOT NULL AUTO_INCREMENT,
                owner_id INT NOT NULL,
                name VARCHAR(80) NOT NULL,
                token_hash CHAR(64) NOT NULL,
                revoked SMALLINT NOT NULL DEFAULT 0,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                last_seen_at DATETIME NULL,
                PRIMARY KEY (id),
                UNIQUE KEY uq_ingest_devices_token_hash (token_hash),
                KEY ix_ingest_devices_owner_id (owner_id),
                CONSTRAINT fk_ingest_devices_owner
                    FOREIGN KEY (owner_id) REFERENCES usuarios(usuario_id)
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """, "create ingest_devices")

        _exec(conn, """
            CREATE TABLE IF NOT EXISTS pending_transactions (
                id INT NOT NULL AUTO_INCREMENT,
                owner_id INT NOT NULL,
                device_id INT NOT NULL,
                dedup_hash CHAR(64) NOT NULL,
                source_package VARCHAR(100) NOT NULL,
                kind VARCHAR(10) NOT NULL,
                amount NUMERIC(14,2) NOT NULL,
                merchant VARCHAR(120) NULL,
                occurred_at DATETIME NOT NULL,
                status VARCHAR(12) NOT NULL DEFAULT 'pending',
                confirmed_transaction_id BIGINT NULL,
                created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (id),
                UNIQUE KEY uq_pending_device_dedup (device_id, dedup_hash),
                KEY ix_pending_owner_status_occurred (owner_id, status, occurred_at),
                KEY ix_pending_device_id (device_id),
                CONSTRAINT fk_pending_owner
                    FOREIGN KEY (owner_id) REFERENCES usuarios(usuario_id),
                CONSTRAINT fk_pending_device
                    FOREIGN KEY (device_id) REFERENCES ingest_devices(id),
                CONSTRAINT fk_pending_confirmed_tx
                    FOREIGN KEY (confirmed_transaction_id) REFERENCES operacoes(operacoes_id)
                    ON DELETE SET NULL
            ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
        """, "create pending_transactions")
    print("Migração concluída com sucesso!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migração de tabelas de ingestão de notificações")
    parser.add_argument("--database-url", dest="database_url", help="URL SQLAlchemy do banco alvo (override)")
    args = parser.parse_args()
    migrate(database_url=args.database_url)
