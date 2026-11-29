import hashlib
import os
import secrets
import threading
from datetime import datetime, timedelta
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

    with engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["ingest_pairing_codes", "pending_transactions", "ingest_devices", "operacoes", "faturas_cartoes", "contas_bancarias", "categorias", "usuarios"]:
            conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        conn.commit()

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
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def test_pairing_migration_idempotent(mysql_test_db):
    import subprocess
    import sys
    from app.database import Base

    u = mysql_test_db["url"]
    engine = mysql_test_db["engine"]
    assert str(u.database).endswith("_test")
    assert int(u.port or 3306) == int(os.getenv("TEST_MYSQL_DEV_PORT", "3307"))

    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    with engine.connect() as conn:
        conn.execute(text("SET FOREIGN_KEY_CHECKS=0"))
        for t in ["ingest_pairing_codes"]:
            conn.execute(text(f"DROP TABLE IF EXISTS `{t}`"))
        conn.execute(text("SET FOREIGN_KEY_CHECKS=1"))
        conn.commit()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(Path(__file__).resolve().parent.parent)
    env["INGEST_MIGRATION_DATABASE_URL"] = u.render_as_string(hide_password=False)
    cmd = [sys.executable, "scripts/migrate_ingest_pairing.py", "--database-url", env["INGEST_MIGRATION_DATABASE_URL"]]
    r1 = subprocess.run(cmd, cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert r1.returncode == 0, (r1.stdout or "") + "\n" + (r1.stderr or "")
    r2 = subprocess.run(cmd, cwd=Path(__file__).resolve().parent.parent, env=env, capture_output=True, text=True)
    assert r2.returncode == 0, (r2.stdout or "") + "\n" + (r2.stderr or "")


def test_pairing_race_single_use(mysql_session):
    """Duas requisições simultâneas com o mesmo código => exatamente uma 200."""
    from fastapi.testclient import TestClient
    from app.main import app
    from app.database import get_db
    from app.models import IngestPairingCode, IngestDevice
    import app.routers.ingest as ingest_mod

    db = mysql_session
    engine = db.get_bind()
    Session = sessionmaker(autocommit=False, autoflush=False, bind=engine)
    user = _seed_user(db)

    code = secrets.token_urlsafe(24)
    pairing = IngestPairingCode(
        owner_id=user.usuario_id,
        code_hash=hashlib.sha256(code.encode()).hexdigest(),
        device_name="Celular Race",
        created_at=datetime.now(),
        expires_at=datetime.now() + timedelta(minutes=5),
    )
    db.add(pairing)
    db.commit()

    def override_get_db():
        s = Session()
        try:
            yield s
        finally:
            s.close()

    app.dependency_overrides[get_db] = override_get_db
    ingest_mod._rate_hits.clear()
    ingest_mod._auth_fail_hits.clear()

    results = []
    barrier = threading.Barrier(2)

    def worker():
        with TestClient(app) as c:
            barrier.wait(timeout=10)
            r = c.post("/ingest/pair", json={"code": code})
            results.append(r.status_code)

    t1 = threading.Thread(target=worker)
    t2 = threading.Thread(target=worker)
    t1.start(); t2.start()
    t1.join(timeout=30); t2.join(timeout=30)
    app.dependency_overrides.clear()

    assert sorted(results) == [200, 404], results
    # exatamente um dispositivo criado
    check = Session()
    try:
        devs = check.query(IngestDevice).filter(IngestDevice.owner_id == user.usuario_id).all()
        assert len(devs) == 1
        p = check.query(IngestPairingCode).filter(IngestPairingCode.id == pairing.id).first()
        assert p.used_at is not None
        assert p.device_id == devs[0].id
    finally:
        check.close()
