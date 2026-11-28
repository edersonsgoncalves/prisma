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


def _column_exists(conn, table: str, column: str) -> bool:
    row = conn.execute(
        text(
            """
            SELECT COUNT(*) AS c
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME = :table
              AND COLUMN_NAME = :column
            """
        ),
        {"table": table, "column": column},
    ).mappings().first()
    return bool(row and int(row["c"]) > 0)


def migrate(database_url: str | None = None):
    engine = _resolve_engine(database_url)
    db_name = getattr(engine.url, "database", None)
    print(f"Iniciando migração currency em pending_transactions no banco '{db_name}'...")
    with engine.connect() as conn:
        if _column_exists(conn, "pending_transactions", "currency"):
            print("OK: currency já existe em pending_transactions (idempotente)")
        else:
            _exec(
                conn,
                """
                ALTER TABLE pending_transactions
                ADD COLUMN currency CHAR(3) NOT NULL DEFAULT 'BRL' AFTER amount
                """,
                "add pending_transactions.currency",
            )
    print("Migração concluída com sucesso!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migração: adiciona currency em pending_transactions")
    parser.add_argument("--database-url", dest="database_url", help="URL SQLAlchemy do banco alvo (override)")
    args = parser.parse_args()
    migrate(database_url=args.database_url)
