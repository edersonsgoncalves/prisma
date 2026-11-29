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


def _fk_delete_rule(conn, table: str, constraint_name: str) -> str | None:
    row = conn.execute(
        text(
            """
            SELECT DELETE_RULE
            FROM information_schema.REFERENTIAL_CONSTRAINTS
            WHERE CONSTRAINT_SCHEMA = DATABASE()
              AND CONSTRAINT_NAME = :constraint_name
              AND TABLE_NAME = :table
            """
        ),
        {"table": table, "constraint_name": constraint_name},
    ).mappings().first()
    return str(row["DELETE_RULE"]) if row and row["DELETE_RULE"] else None


def migrate(database_url: str | None = None):
    engine = _resolve_engine(database_url)
    db_name = getattr(engine.url, "database", None)
    table = "pending_transactions"
    fk = "fk_pending_confirmed_tx"
    print(f"Iniciando migração FK {fk} ON DELETE SET NULL no banco '{db_name}'...")

    with engine.connect() as conn:
        rule = _fk_delete_rule(conn, table, fk)
        if rule == "SET NULL":
            print(f"OK: {fk} já usa ON DELETE SET NULL (idempotente)")
            return
        if rule is not None:
            _exec(conn, f"ALTER TABLE {table} DROP FOREIGN KEY {fk}", f"drop {fk} ({rule})")
        else:
            print(f"Aviso: {fk} não encontrada; será criada.")

        _exec(
            conn,
            f"""
            ALTER TABLE {table}
            ADD CONSTRAINT {fk}
            FOREIGN KEY (confirmed_transaction_id) REFERENCES operacoes(operacoes_id)
            ON DELETE SET NULL
            """,
            f"add {fk} ON DELETE SET NULL",
        )

    print("Migração concluída com sucesso!")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Migração: pending_transactions.confirmed_transaction_id ON DELETE SET NULL")
    parser.add_argument("--database-url", dest="database_url", help="URL SQLAlchemy do banco alvo (override)")
    args = parser.parse_args()
    migrate(database_url=args.database_url)
