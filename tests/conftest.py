import os
import pytest

# Env vars antes de importar módulos do app que leem env no import
os.environ.setdefault("APP_SECRET_KEY", "test-secret-key-for-pytest-only")
os.environ.setdefault("ALLOW_INSECURE_APP_SECRET", "true")
os.environ.setdefault("SESSION_COOKIE_SECURE", "false")
os.environ.setdefault("DB_USER", "u")
os.environ.setdefault("DB_PASS", "p")
os.environ.setdefault("DB_HOST", "localhost")
os.environ.setdefault("DB_NAME", "test")

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

import app.database as database

# Patch engine antes de importar app.main (main faz create_all no import)
_test_engine = create_engine(
    "sqlite://",
    connect_args={"check_same_thread": False},
    poolclass=StaticPool,
)
database.engine = _test_engine
database.SessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=_test_engine)

from fastapi.testclient import TestClient  # noqa: E402
from app.database import Base, get_db  # noqa: E402
from app.main import app  # noqa: E402
from app.models import Usuario  # noqa: E402
from app.auth import hash_senha  # noqa: E402

# SQLite: BigInteger PK autoincrement precisa ser tratado como INTEGER; MySQL mantém BIGINT
from sqlalchemy import BigInteger, Integer  # noqa: E402
for table in Base.metadata.tables.values():
    for col in table.columns:
        if col.primary_key and isinstance(col.type, BigInteger):
            col.type = BigInteger().with_variant(Integer, "sqlite")
            col.autoincrement = True


@pytest.fixture(autouse=True)
def _db_reset():
    Base.metadata.drop_all(bind=_test_engine)
    Base.metadata.create_all(bind=_test_engine)
    yield
    Base.metadata.drop_all(bind=_test_engine)


@pytest.fixture()
def db_session():
    db = database.SessionLocal()
    try:
        yield db
    finally:
        db.close()


@pytest.fixture()
def client():
    def override_get_db():
        db = database.SessionLocal()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = override_get_db
    with TestClient(app) as c:
        yield c
    app.dependency_overrides.clear()


@pytest.fixture()
def user_a(db_session):
    u = Usuario(usuario_login="usera", usuario_senha=hash_senha("senha123"), usuario_nome="User A", usuario_ativo=1)
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


@pytest.fixture()
def user_b(db_session):
    u = Usuario(usuario_login="userb", usuario_senha=hash_senha("senha123"), usuario_nome="User B", usuario_ativo=1)
    db_session.add(u)
    db_session.commit()
    db_session.refresh(u)
    return u


def login_client(client: TestClient, login: str, senha: str = "senha123"):
    r = client.get("/login")
    assert r.status_code == 200
    csrf = client.cookies.get("csrftoken")
    r = client.post("/login", data={"login": login, "senha": senha, "csrftoken": csrf}, follow_redirects=False)
    return r
