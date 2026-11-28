import os
import hashlib
import secrets
import threading
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from pathlib import Path

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import NullPool

pytestmark = pytest.mark.mysql


def _load_env():
    env = {}
    p = Path(__file__).resolve().parent.parent / ".env"
    if p.exists():
        for line in p.read_text().splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip()
    return env


@pytest.fixture(scope="session")
def mysql_test_db():
    env = _load_env()
    host = env.get("DB_HOST", "localhost")
    port = int(env.get("DB_PORT", "3306"))
    user = env.get("DB_USER", "")
    pwd = env.get("DB_PASS", "")
    base_db = env.get("DB_NAME", "prisma")
    test_db = f"{base_db}_test"
    if not test_db.endswith("_test"):
        pytest.fail("Nome do banco de teste deve terminar em _test")

    try:
        import pymysql  # noqa: F401
        admin_url = f"mysql+pymysql://{user}:{pwd}@{host}:{port}/?charset=utf8mb4"
        admin_engine = create_engine(admin_url, poolclass=NullPool, connect_args={"connect_timeout": 2})
        with admin_engine.connect() as conn:
            conn.execute(text(f"CREATE DATABASE IF NOT EXISTS `{test_db}` CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"))
            conn.commit()
        admin_engine.dispose()
    except Exception as e:
        pytest.skip(f"MySQL de teste indisponível: {type(e).__name__}")

    db_url = f"mysql+pymysql://{user}:{pwd}@{host}:{port}/{test_db}?charset=utf8mb4"
    engine = create_engine(db_url, poolclass=NullPool)
    yield {"engine": engine, "db_name": test_db, "db_url": db_url}
    engine.dispose()


@pytest.fixture()
def mysql_session(mysql_test_db):
    engine = mysql_test_db["engine"]
    # limpa tabelas relevantes
    with engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["pending_transactions", "ingest_devices", "operacoes", "faturas_cartoes", "contas_bancarias", "categorias", "usuarios"]:
            try:
                conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
            except Exception:
                pass
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        conn.commit()

    # cria tabelas mínimas necessárias via modelos
    import app.database as database
    old_engine, old_session = database.engine, database.SessionLocal
    database.engine = engine
    database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    try:
        from app.database import Base
        # cria todas as tabelas do Base para garantir FKs
        Base.metadata.create_all(bind=engine)
        Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
        db = Session()
        yield db
        db.close()
    finally:
        database.engine = old_engine
        database.SessionLocal = old_session


def _seed_user(db):
    from app.models import Usuario
    u = Usuario(usuario_login="u1", usuario_senha="x", usuario_nome="U1", usuario_ativo=1)
    db.add(u); db.commit(); db.refresh(u)
    return u


def _seed_conta_cat(db):
    from app.models import ContaBancaria, Categoria
    c = ContaBancaria(nome_conta="Conta", tipo_conta=1)
    cat = Categoria(categorias_nome="Cat")
    db.add_all([c, cat]); db.commit(); db.refresh(c); db.refresh(cat)
    return c, cat


def test_migration_idempotent(mysql_test_db):
    # roda script de migração 2x
    import subprocess, sys
    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    cmd = [sys.executable, "scripts/migrate_ingest_notificacoes.py"]
    r1 = subprocess.run(cmd, cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert r1.returncode == 0, r1.stdout + r1.stderr
    r2 = subprocess.run(cmd, cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert r2.returncode == 0, r2.stdout + r2.stderr


def test_unique_and_race(mysql_session):
    from app.models import IngestDevice, PendingTransaction
    db = mysql_session
    u = _seed_user(db)
    token = secrets.token_urlsafe(32)
    dev = IngestDevice(owner_id=u.usuario_id, name="d", token_hash=hashlib.sha256(token.encode()).hexdigest(), revoked=0, created_at=datetime.now())
    db.add(dev); db.commit(); db.refresh(dev)

    # primeiro insert
    p1 = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="a"*64, source_package="pkg", kind="debit", amount=Decimal("10.00"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
    db.add(p1); db.commit()

    # reenvio mesmo dedup => unique constraint
    from sqlalchemy.exc import IntegrityError
    p2 = PendingTransaction(owner_id=u.usuario_id, device_id=dev.id, dedup_hash="a"*64, source_package="pkg", kind="debit", amount=Decimal("10.00"), merchant="m", occurred_at=datetime.utcnow(), status="pending", created_at=datetime.now())
    db.add(p2)
    with pytest.raises(IntegrityError):
        db.commit()
    db.rollback()

    # corrida simulada com 2 sessões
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
        db.commit()
    except RuntimeError:
        db.rollback()

    db.expire_all()
    p2 = db.query(PendingTransaction).filter(PendingTransaction.id == p.id).first()
    assert p2.status == "pending"
    assert p2.confirmed_transaction_id is None
    assert db.query(Operacao).count() == ops_before
