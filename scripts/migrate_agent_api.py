"""Migração aditiva para API de Agentes (Muse).

Não executa em produção automaticamente. Execute manualmente após revisar:
  python scripts/migrate_agent_api.py

Cria tabelas:
- agent_api_keys
- agent_api_idempotency
- agent_api_audit

Adiciona colunas em operacoes (aditivas, nullable/default):
- operacoes_source
- operacoes_agent_key_id
- operacoes_version
- operacoes_updated_at

Idempotente: verifica existência antes de criar/alterar.
"""
import os
import pymysql
from pathlib import Path
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent.parent / '.env')

DB_HOST = os.getenv('DB_HOST')
DB_PORT = int(os.getenv('DB_PORT', 3306))
DB_USER = os.getenv('DB_USER')
DB_PASS = os.getenv('DB_PASS')
DB_NAME = os.getenv('DB_NAME')


def _table_exists(cur, name: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.tables
        WHERE table_schema = %s AND table_name = %s
        LIMIT 1
        """,
        (DB_NAME, name),
    )
    return cur.fetchone() is not None


def _column_exists(cur, table: str, column: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.columns
        WHERE table_schema = %s AND table_name = %s AND column_name = %s
        LIMIT 1
        """,
        (DB_NAME, table, column),
    )
    return cur.fetchone() is not None


def _index_exists(cur, table: str, index: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.statistics
        WHERE table_schema = %s AND table_name = %s AND index_name = %s
        LIMIT 1
        """,
        (DB_NAME, table, index),
    )
    return cur.fetchone() is not None


def _fk_exists(cur, table: str, fk_name: str) -> bool:
    cur.execute(
        """
        SELECT 1
        FROM information_schema.table_constraints
        WHERE table_schema = %s AND table_name = %s
          AND constraint_name = %s AND constraint_type = 'FOREIGN KEY'
        LIMIT 1
        """,
        (DB_NAME, table, fk_name),
    )
    return cur.fetchone() is not None


def main():
    conn = pymysql.connect(
        host=DB_HOST, port=DB_PORT, user=DB_USER, password=DB_PASS,
        database=DB_NAME, autocommit=False, charset='utf8mb4',
    )
    try:
        with conn.cursor() as cur:
            if not _table_exists(cur, 'agent_api_keys'):
                cur.execute("""
                    CREATE TABLE agent_api_keys (
                        id BIGINT NOT NULL AUTO_INCREMENT,
                        usuario_id INT NOT NULL,
                        nome VARCHAR(100) NOT NULL,
                        key_hash CHAR(64) NOT NULL,
                        key_prefix VARCHAR(12) NOT NULL,
                        scopes_json JSON NOT NULL,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        last_used_at DATETIME NULL,
                        revoked_at DATETIME NULL,
                        PRIMARY KEY (id),
                        UNIQUE KEY uq_agent_api_keys_hash (key_hash),
                        KEY idx_agent_api_keys_usuario (usuario_id),
                        CONSTRAINT fk_agent_api_keys_usuario
                            FOREIGN KEY (usuario_id) REFERENCES usuarios(usuario_id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
                print('created table agent_api_keys')
            else:
                print('table agent_api_keys already exists')

            if not _table_exists(cur, 'agent_api_idempotency'):
                cur.execute("""
                    CREATE TABLE agent_api_idempotency (
                        id BIGINT NOT NULL AUTO_INCREMENT,
                        key_id BIGINT NOT NULL,
                        idempotency_key VARCHAR(128) NOT NULL,
                        endpoint VARCHAR(120) NOT NULL,
                        record_type VARCHAR(40) NULL,
                        record_id BIGINT NULL,
                        request_hash CHAR(64) NOT NULL,
                        response_status SMALLINT NOT NULL,
                        response_json JSON NOT NULL,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (id),
                        UNIQUE KEY uq_agent_api_idempo (key_id, idempotency_key, endpoint),
                        KEY idx_agent_api_idempo_record (record_type, record_id),
                        CONSTRAINT fk_agent_api_idempo_key
                            FOREIGN KEY (key_id) REFERENCES agent_api_keys(id)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
                print('created table agent_api_idempotency')
            else:
                print('table agent_api_idempotency already exists')

            if not _table_exists(cur, 'agent_api_audit'):
                cur.execute("""
                    CREATE TABLE agent_api_audit (
                        id BIGINT NOT NULL AUTO_INCREMENT,
                        key_id BIGINT NULL,
                        usuario_id INT NULL,
                        endpoint VARCHAR(120) NOT NULL,
                        method VARCHAR(10) NOT NULL,
                        record_type VARCHAR(40) NULL,
                        record_id BIGINT NULL,
                        status_code SMALLINT NOT NULL,
                        before_json JSON NULL,
                        after_json JSON NULL,
                        created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
                        PRIMARY KEY (id),
                        KEY idx_agent_api_audit_key (key_id),
                        KEY idx_agent_api_audit_user (usuario_id),
                        KEY idx_agent_api_audit_created (created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
                """)
                print('created table agent_api_audit')
            else:
                print('table agent_api_audit already exists')

            # operacoes additions
            if not _column_exists(cur, 'operacoes', 'operacoes_source'):
                cur.execute("ALTER TABLE operacoes ADD COLUMN operacoes_source VARCHAR(30) NULL")
                print('added operacoes.operacoes_source')
            else:
                print('operacoes.operacoes_source already exists')

            if not _column_exists(cur, 'operacoes', 'operacoes_agent_key_id'):
                cur.execute("ALTER TABLE operacoes ADD COLUMN operacoes_agent_key_id BIGINT NULL")
                print('added operacoes.operacoes_agent_key_id')
            else:
                print('operacoes.operacoes_agent_key_id already exists')

            if not _column_exists(cur, 'operacoes', 'operacoes_version'):
                cur.execute("ALTER TABLE operacoes ADD COLUMN operacoes_version INT NOT NULL DEFAULT 1")
                print('added operacoes.operacoes_version')
            else:
                print('operacoes.operacoes_version already exists')

            if not _column_exists(cur, 'operacoes', 'operacoes_updated_at'):
                cur.execute("ALTER TABLE operacoes ADD COLUMN operacoes_updated_at DATETIME NULL")
                print('added operacoes.operacoes_updated_at')
            else:
                print('operacoes.operacoes_updated_at already exists')

            if _column_exists(cur, 'operacoes', 'operacoes_agent_key_id') and not _index_exists(cur, 'operacoes', 'idx_operacoes_agent_key_id'):
                cur.execute("CREATE INDEX idx_operacoes_agent_key_id ON operacoes (operacoes_agent_key_id)")
                print('created index idx_operacoes_agent_key_id')
            else:
                print('index idx_operacoes_agent_key_id already exists or column missing')

        conn.commit()
        print('ok')
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


if __name__ == '__main__':
    main()
