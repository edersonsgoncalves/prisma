import os
import hashlib
import secrets
import threading
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.mysql


def _get_test_database_url() -> str:
    url = os.getenv("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL não definida; suíte mysql pulada")
    return url


def _assert_safe_test_url(url: str):
    u = make_url(url)
    db_name = (u.database or "")
    port = int(u.port or 3306)
    allowed_port = int(os.getenv("TEST_MYSQL_DEV_PORT", "3307"))
    if not db_name.endswith("_test"):
        raise AssertionError(f"Banco de teste inválido: deve terminar em _test (recebido: {db_name!r})")
    if port != allowed_port:
        raise AssertionError(f"Porta inválida para banco de teste: esperada {allowed_port}, recebida {port}")
    return u


@pytest.fixture(scope="session")
def mysql_test_db():
    url = _get_test_database_url()
    u = _assert_safe_test_url(url)

    # Conecta apenas ao banco de teste já provisionado no dev. Não cria DB.
    try:
        engine = create_engine(u, poolclass=NullPool, connect_args={"connect_timeout": 3})
        with engine.connect() as conn:
            conn.execute(text("SELECT 1"))
    except Exception as e:
        pytest.skip(f"MySQL de teste indisponível: {type(e).__name__}")

    yield {"engine": engine, "db_name": u.database, "port": int(u.port or 3306), "url": u}
    engine.dispose()


@pytest.fixture()
def mysql_session(mysql_test_db):
    engine = mysql_test_db["engine"]
    db_name = mysql_test_db["db_name"]
    port = mysql_test_db["port"]
    allowed_port = int(os.getenv("TEST_MYSQL_DEV_PORT", "3307"))
    assert db_name.endswith("_test")
    assert port == allowed_port

    # limpa tabelas relevantes apenas no banco de teste
    with engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["pending_transactions", "ingest_devices", "operacoes", "faturas_cartoes", "contas_bancarias", "categorias", "usuarios"]:
            conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        conn.commit()

    # cria tabelas mínimas necessárias via modelos, vinculadas ao engine de teste
    from app.database import Base
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    db = Session()
    try:
        yield db
    finally:
        db.close()


def _seed_user(db):
    from app.models import Usuario
    u = Usuario(usuario_login="u1", usuario_senha="x", usuario_nome="U1", usuario_ativo=1)
    db.add(u); db.commit(); db.refresh(u)
    return u


def _seed_conta_cat(db):
    from app.models import ContaBancaria, Categoria, TipoOperacao
    # garante tipos de operação necessários
    for tid, nome in [(1, "Receita"), (2, "Investimento"), (3, "Despesa"), (4, "Transferência")]:
        if not db.query(TipoOperacao).filter(TipoOperacao.tipo_operacao_id == tid).first():
            db.add(TipoOperacao(tipo_operacao_id=tid, tipo_operacao_nome=nome))
    db.commit()
    c = ContaBancaria(nome_conta="Conta", tipo_conta=1)
    cat = Categoria(categorias_nome="Cat")
    db.add_all([c, cat]); db.commit(); db.refresh(c); db.refresh(cat)
    return c, cat


def test_migration_idempotent(mysql_test_db):
    import subprocess, sys
    from app.database import Base

    u = mysql_test_db["url"]
    engine = mysql_test_db["engine"]
    assert str(u.database).endswith("_test")
    assert int(u.port or 3306) == int(os.getenv("TEST_MYSQL_DEV_PORT", "3307"))

    # Prepara pré-requisitos no banco de teste (nunca no banco padrão)
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["pending_transactions", "ingest_devices"]:
            conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        conn.commit()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env["INGEST_MIGRATION_DATABASE_URL"] = u.render_as_string(hide_password=False)
    cmd = [sys.executable, "scripts/migrate_ingest_notificacoes.py", "--database-url", env["INGEST_MIGRATION_DATABASE_URL"]]
    r1 = subprocess.run(cmd, cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert r1.returncode == 0, (r1.stdout or "") + "\n" + (r1.stderr or "")
    r2 = subprocess.run(cmd, cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert r2.returncode == 0, (r2.stdout or "") + "\n" + (r2.stderr or "")


def test_unique_and_race(mysql_session):
    from app.models import IngestDevice, PendingTransaction
    db = mysql_session
    u = _seed_user(db)
    token = secrets.token_urlsafe(32)
    dev = IngestDevice(owner_id=u.usuario_id, name="d", token_hash=hashlib.sha256(token.encode()).hexdigest(), revoked=0, created_at=datetime.now())
    db.add(dev); db.commit(); db.refresh(dev)

    p1 = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="a"*64, source_package="pkg", kind="debit", amount=Decimal("10.00"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
    db.add(p1); db.commit()

    from sqlalchemy.exc import IntegrityError
    p2 = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="a"*64, source_package="pkg", kind="debit", amount=Decimal("10.00"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
    db.add(p2)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    Session = sessionmaker(autocommit=False, autoflush=False, bind=db.get_bind())
    results = []
    def worker():
        s = Session()
        try:
            p = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="b"*64, source_package="pkg", kind="debit", amount=Decimal("10.00"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
            s.add(p)
            s.commit()
            results.append("ok")
        except Exception:
            s.rollback()
            results.append("dup")
        finally:
            s.close()
    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start(); t1.join(); t2.join()
    assert sorted(results) == ["dup", "ok"]


def test_numeric_limits(mysql_session):
    from app.models import IngestDevice, PendingTransaction
    db = mysql_session
    u = _seed_user(db)
    dev = IngestDevice(owner_id=u.usuario_id, name="d", token_hash=hashlib.sha256(b"t").hexdigest(), revoked=0, created_at=datetime.now())
    db.add(dev); db.commit(); db.refresh(dev)
    p = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="c"*64, source_package="pkg", kind="debit", amount=Decimal("9999999999.99"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
    db.add(p); db.commit(); db.refresh(p)
    assert Decimal(str(p.amount)) == Decimal("9999999999.99")


def test_confirm_atomic_rollback(mysql_session):
    from app.models import IngestDevice, PendingTransaction, Operacao
    db = mysql_session
    u = _seed_user(db)
    conta, cat = _seed_conta_cat(db)
    dev = IngestDevice(owner_id=u.usuario_id, name="d", token_hash=hashlib.sha256(b"t2").hexdigest(), revoked=0, created_at=datetime.now())
    db.add(dev); db.commit(); db.refresh(dev)
    p = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="d"*64, source_package="pkg", kind="debit", amount=Decimal("10.00"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
    db.add(p); db.commit(); db.refresh(p)

    ops_before = db.query(Operacao).count()
    try:
        op = Operacao(operacoes_data_lancamento=datetime.utcnow().date(), operacoes_descricao="x", operacoes_conta=conta.conta_id, operacoes_valor=Decimal("-10.00"), operacoes_tipo=3, operacoes_efetivado=0, operacoes_validacao=1)
        db.add(op); db.flush()
        p.status = "confirmed"; p.confirmed_transaction_id = op.operacoes_id
        db.add(p)
        raise RuntimeError("boom")
    except RuntimeError:
        db.rollback()

    db.expire_all()
    p2 = db.query(PendingTransaction).filter(PendingTransaction.id == p.id).first()
    assert p2.status == "pending"
    assert p2.confirmed_transaction_id is None
    assert db.query(Operacao).count() == ops_before


def test_currency_migration_idempotent(mysql_test_db):
    import subprocess, sys
    from app.database import Base

    u = mysql_test_db["url"]
    engine = mysql_test_db["engine"]
    assert str(u.database).endswith("_test")
    assert int(u.port or 3306) == int(os.getenv("TEST_MYSQL_DEV_PORT", "3307"))

    # Prepara pré-requisitos: cria schema base e aplica ingest migration, depois currency.
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["pending_transactions", "ingest_devices"]:
            conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        conn.commit()

    env = os.environ.copy()
    env["INGEST_MIGRATION_DATABASE_URL"] = str(u)
    env["TEST_MYSQL_DEV_PORT"] = str(int(os.getenv("TEST_MYSQL_DEV_PORT", "3307")))
    repo_root = Path(__file__).resolve().parents[1]
    py = sys.executable

    r1 = subprocess.run([py, "scripts/migrate_ingest_notificacoes.py", "--database-url", str(u)], cwd=str(repo_root), env=env, capture_output=True, text=True)
    assert r1.returncode == 0, r1.stdout + "\n" + r1.stderr

    r2 = subprocess.run([py, "scripts/migrate_ingest_currency.py", "--database-url", str(u)], cwd=str(repo_root), env=env, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stdout + "\n" + r2.stderr
    r3 = subprocess.run([py, "scripts/migrate_ingest_currency.py", "--database-url", str(u)], cwd=str(repo_root), env=env, capture_output=True, text=True)
    assert r3.returncode == 0, r3.stdout + "\n" + r3.stderr

    with engine.connect() as conn:
        col = conn.execute(text("""
            SELECT COLUMN_NAME, COLUMN_DEFAULT, IS_NULLABLE, COLUMN_TYPE
            FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME='pending_transactions' AND COLUMN_NAME='currency'
        """)).mappings().first()
        assert col is not None
        assert str(col["IS_NULLABLE"]).upper() == "NO"
