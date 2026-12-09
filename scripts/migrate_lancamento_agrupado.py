import sys
from pathlib import Path

# Adiciona o diretório raiz ao sys.path para importar app
sys.path.append(str(Path(__file__).resolve().parent.parent))

from app.database import engine
from sqlalchemy import text


def _exec(conn, sql: str, label: str, ignora_duplicado: bool = True):
    print(f"Aplicando: {label}...")
    try:
        conn.execute(text(sql))
        conn.commit()
        print(f"OK: {label}")
    except Exception as e:
        if ignora_duplicado and "Duplicate column" in str(e):
            print(f"Coluna já existe: {label}")
            conn.rollback()
            return
        if ignora_duplicado and "Duplicate key name" in str(e):
            print(f"Índice já existe: {label}")
            conn.rollback()
            return
        conn.rollback()
        print(f"Erro em {label}: {e}")
        raise


def migrate():
    """Adiciona as colunas/índices do lançamento agrupado (pai + detalhes).

    - operacoes_pai_id: no filho, aponta para o lançamento pai
    - operacoes_agrupado: 1 no pai (valor derivado da soma dos filhos)
    - operacoes_sem_saldo: 1 em perna de filho coberta pela conta do pai
      (excluída de somas de saldo/totais)
    """
    print("Iniciando migração: lançamento agrupado...")

    with engine.connect() as conn:
        _exec(
            conn,
            "ALTER TABLE operacoes ADD COLUMN operacoes_pai_id BIGINT NULL "
            "AFTER operacoes_adicional_id",
            "coluna operacoes_pai_id",
        )
        _exec(
            conn,
            "ALTER TABLE operacoes ADD COLUMN operacoes_agrupado SMALLINT "
            "NOT NULL DEFAULT 0 AFTER operacoes_pai_id",
            "coluna operacoes_agrupado",
        )
        _exec(
            conn,
            "ALTER TABLE operacoes ADD COLUMN operacoes_sem_saldo SMALLINT "
            "NOT NULL DEFAULT 0 AFTER operacoes_agrupado",
            "coluna operacoes_sem_saldo",
        )
        _exec(
            conn,
            "ALTER TABLE operacoes ADD INDEX idx_operacoes_pai_id (operacoes_pai_id)",
            "índice idx_operacoes_pai_id",
        )
        _exec(
            conn,
            "ALTER TABLE operacoes ADD INDEX idx_operacoes_agrupado (operacoes_agrupado)",
            "índice idx_operacoes_agrupado",
        )

    print("Migração concluída com sucesso!")


if __name__ == "__main__":
    migrate()
