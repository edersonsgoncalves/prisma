import hashlib
import secrets
from datetime import date, datetime
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.models import AgentApiKey, Categoria, ContaBancaria, Operacao, Projeto
from tests.conftest import login_client


def _sha256(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8")).hexdigest()


def make_key(db_session, usuario_id, *, scopes=None, revoked=False, name="Muse"):
    plain = "prisma_agent_" + secrets.token_urlsafe(16)
    row = AgentApiKey(
        usuario_id=usuario_id,
        nome=name,
        key_hash=_sha256(plain),
        key_prefix=plain[:12],
        scopes_json=scopes or ["agent:bootstrap", "agent:read", "agent:write"],
        created_at=datetime.utcnow(),
        revoked_at=datetime.utcnow() if revoked else None,
    )
    db_session.add(row)
    db_session.commit()
    db_session.refresh(row)
    return row, plain


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def make_conta(db_session, nome="Conta", tipo=1, fechamento=None, prev_debito=None):
    c = ContaBancaria(
        nome_conta=nome,
        tipo_conta=tipo,
        contas_cartao_fechamento=fechamento,
        contas_prev_debito=prev_debito,
    )
    db_session.add(c)
    db_session.commit()
    db_session.refresh(c)
    return c


def make_categoria(db_session, nome="Mercado"):
    c = Categoria(categorias_nome=nome)
    db_session.add(c)
    db_session.commit()
    db_session.refresh(c)
    return c


def test_bootstrap_requires_scope(client, db_session, user_a):
    _, token = make_key(db_session, user_a.usuario_id, scopes=["agent:read"])
    r = client.get("/api/agent/bootstrap", headers=auth(token))
    assert r.status_code == 403
    body = r.json()
    assert body["ok"] is False
    assert body["error"] == "forbidden"


def test_bootstrap_success(client, db_session, user_a):
    conta = make_conta(db_session, "Nubank", 1)
    cat = make_categoria(db_session, "Alimentação")
    proj = Projeto(projetos_nome="Viagem")
    db_session.add(proj)
    db_session.commit()

    _, token = make_key(db_session, user_a.usuario_id, scopes=["agent:bootstrap"])
    r = client.get("/api/agent/bootstrap", headers=auth(token))
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True
    assert body["user"]["usuario_id"] == user_a.usuario_id
    assert any(a["id"] == conta.conta_id and a["name"] == "Nubank" for a in body["accounts"])
    assert any(c["id"] == cat.categorias_id and c["name"] == "Alimentação" for c in body["categories"])
    assert any(p["name"] == "Viagem" for p in body["projects"])
    assert "contract" in body
    assert "endpoints" in body["contract"]


def test_create_expense_and_read(client, db_session, user_a):
    conta = make_conta(db_session, "Carteira", 2)
    cat = make_categoria(db_session, "Mercado")
    _, token = make_key(db_session, user_a.usuario_id)

    payload = {
        "type": "expense",
        "idempotency_key": "k1",
        "data": {
            "date": "2026-12-10",
            "description": "Padaria",
            "amount_brl": 12.34,
            "account_id": conta.conta_id,
            "category_id": cat.categorias_id,
            "efetivado": True,
        },
    }
    r = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r.status_code == 201
    body = r.json()
    assert body["ok"] is True
    rec = body["record"]
    assert rec["type"] == "expense"
    assert rec["description"] == "Padaria"
    assert rec["amount_brl"] == "12.34"
    assert rec["account_id"] == conta.conta_id
    assert rec["category_name"] == "Mercado"
    assert rec["efetivado"] is True
    assert rec["version"] == 1
    assert rec["source"] == "agent"

    r2 = client.get(f"/api/agent/records/{rec['id']}", headers=auth(token))
    assert r2.status_code == 200
    assert r2.json()["record"]["id"] == rec["id"]

    r3 = client.get("/api/agent/records?type=expense&account_id=%s" % conta.conta_id, headers=auth(token))
    assert r3.status_code == 200
    items = r3.json()["items"]
    assert len(items) == 1
    assert items[0]["id"] == rec["id"]


def test_idempotency_same_payload_returns_same_record(client, db_session, user_a):
    conta = make_conta(db_session)
    _, token = make_key(db_session, user_a.usuario_id)
    payload = {
        "type": "income",
        "idempotency_key": "same-key",
        "data": {"date": "2026-12-11", "description": "Salário", "amount_brl": "1000.00", "account_id": conta.conta_id},
    }
    r1 = client.post("/api/agent/records", headers=auth(token), json=payload)
    r2 = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r1.status_code == 201
    assert r2.status_code == 201
    assert r1.json()["record"]["id"] == r2.json()["record"]["id"]
    assert db_session.query(Operacao).count() == 1


def test_idempotency_conflict_different_payload(client, db_session, user_a):
    conta = make_conta(db_session)
    _, token = make_key(db_session, user_a.usuario_id)
    p1 = {"type": "income", "idempotency_key": "dup-key", "data": {"date": "2026-12-11", "description": "A", "amount_brl": 10, "account_id": conta.conta_id}}
    p2 = {"type": "income", "idempotency_key": "dup-key", "data": {"date": "2026-12-11", "description": "B", "amount_brl": 10, "account_id": conta.conta_id}}
    assert client.post("/api/agent/records", headers=auth(token), json=p1).status_code == 201
    r = client.post("/api/agent/records", headers=auth(token), json=p2)
    assert r.status_code == 409
    assert r.json()["error"] == "idempotency_conflict"


def test_create_transfer_creates_pair(client, db_session, user_a):
    origem = make_conta(db_session, "Banco", 1)
    destino = make_conta(db_session, "Carteira", 2)
    _, token = make_key(db_session, user_a.usuario_id)

    payload = {
        "type": "transfer",
        "idempotency_key": "tr-1",
        "data": {
            "date": "2026-12-12",
            "description": "PIX",
            "amount_brl": 50.00,
            "from_account_id": origem.conta_id,
            "to_account_id": destino.conta_id,
            "efetivado": True,
        },
    }
    r = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r.status_code == 201
    rec = r.json()["record"]
    assert rec["type"] == "transfer"
    assert rec["from_account_id"] == origem.conta_id
    assert rec["to_account_id"] == destino.conta_id
    assert rec["amount_brl"] == "50.00"
    assert len(rec["pair_ids"]) == 2

    ops = db_session.query(Operacao).order_by(Operacao.operacoes_id).all()
    assert len(ops) == 2
    vals = sorted([Decimal(o.operacoes_valor) for o in ops])
    assert vals == [Decimal("-50.00"), Decimal("50.00")]
    assert ops[0].operacoes_transf_rel == ops[1].operacoes_id
    assert ops[1].operacoes_transf_rel == ops[0].operacoes_id


def test_invoice_payment_requires_card_destination(client, db_session, user_a):
    banco = make_conta(db_session, "Banco", 1)
    nao_cartao = make_conta(db_session, "Carteira", 2)
    _, token = make_key(db_session, user_a.usuario_id)
    payload = {
        "type": "invoice_payment",
        "idempotency_key": "inv-err",
        "data": {
            "date": "2026-12-12",
            "description": "Pgto fatura",
            "amount_brl": 100,
            "from_account_id": banco.conta_id,
            "to_account_id": nao_cartao.conta_id,
        },
    }
    r = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r.status_code == 422
    assert r.json()["ok"] is False


def test_invoice_payment_creates_pair_and_links_card_fatura(client, db_session, user_a):
    banco = make_conta(db_session, "Banco", 1)
    cartao = make_conta(db_session, "Cartão", 4, fechamento=25, prev_debito=10)
    _, token = make_key(db_session, user_a.usuario_id)
    payload = {
        "type": "invoice_payment",
        "idempotency_key": "inv-1",
        "data": {
            "date": "2026-12-12",
            "description": "Pagamento fatura",
            "amount_brl": 200.00,
            "from_account_id": banco.conta_id,
            "to_account_id": cartao.conta_id,
            "efetivado": True,
        },
    }
    r = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r.status_code == 201
    rec = r.json()["record"]
    assert rec["type"] == "invoice_payment"
    assert rec["to_account_id"] == cartao.conta_id

    ops = db_session.query(Operacao).order_by(Operacao.operacoes_id).all()
    assert len(ops) == 2
    entrada_cartao = [o for o in ops if o.operacoes_conta == cartao.conta_id][0]
    assert Decimal(entrada_cartao.operacoes_valor) == Decimal("200.00")
    assert entrada_cartao.operacoes_fatura is not None


def test_patch_expense_requires_version_and_updates(client, db_session, user_a):
    conta = make_conta(db_session, "Conta", 1)
    _, token = make_key(db_session, user_a.usuario_id)
    create = {
        "type": "expense",
        "idempotency_key": "p1",
        "data": {"date": "2026-12-01", "description": "Antes", "amount_brl": 10, "account_id": conta.conta_id, "efetivado": False},
    }
    r = client.post("/api/agent/records", headers=auth(token), json=create)
    rec = r.json()["record"]

    # missing version
    r2 = client.patch(f"/api/agent/records/{rec['id']}", headers=auth(token), json={"data": {"description": "Depois"}})
    assert r2.status_code == 422

    # wrong version
    r3 = client.patch(f"/api/agent/records/{rec['id']}", headers=auth(token), json={"version": 99, "data": {"description": "Depois"}})
    assert r3.status_code == 409

    # success
    r4 = client.patch(
        f"/api/agent/records/{rec['id']}",
        headers=auth(token),
        json={"version": 1, "data": {"description": "Depois", "amount_brl": 20.5, "efetivado": True}},
    )
    assert r4.status_code == 200
    rec2 = r4.json()["record"]
    assert rec2["description"] == "Depois"
    assert rec2["amount_brl"] == "20.50"
    assert rec2["efetivado"] is True
    assert rec2["version"] == 2


def test_patch_transfer_updates_both_legs_atomically(client, db_session, user_a):
    origem = make_conta(db_session, "Origem", 1)
    destino = make_conta(db_session, "Destino", 1)
    origem2 = make_conta(db_session, "Origem2", 1)
    _, token = make_key(db_session, user_a.usuario_id)

    create = {
        "type": "transfer",
        "idempotency_key": "pt1",
        "data": {"date": "2026-12-01", "description": "T1", "amount_brl": 30, "from_account_id": origem.conta_id, "to_account_id": destino.conta_id},
    }
    rec = client.post("/api/agent/records", headers=auth(token), json=create).json()["record"]
    pair_id = [i for i in rec["pair_ids"] if i != rec["id"]][0]

    r = client.patch(
        f"/api/agent/records/{rec['id']}",
        headers=auth(token),
        json={"version": 1, "data": {"description": "T2", "amount_brl": 45, "from_account_id": origem2.conta_id}},
    )
    assert r.status_code == 200
    body = r.json()["record"]
    assert body["description"] == "T2"
    assert body["amount_brl"] == "45.00"
    assert body["from_account_id"] == origem2.conta_id

    ops = {o.operacoes_id: o for o in db_session.query(Operacao).all()}
    assert len(ops) == 2
    out_op = [o for o in ops.values() if Decimal(o.operacoes_valor) < 0][0]
    in_op = [o for o in ops.values() if Decimal(o.operacoes_valor) > 0][0]
    assert out_op.operacoes_conta == origem2.conta_id
    assert Decimal(out_op.operacoes_valor) == Decimal("-45.00")
    assert Decimal(in_op.operacoes_valor) == Decimal("45.00")
    assert out_op.operacoes_descricao == "T2"
    assert in_op.operacoes_descricao == "T2"
    assert out_op.operacoes_version == 2
    assert in_op.operacoes_version == 2


def test_auth_required_and_revoked(client, db_session, user_a):
    conta = make_conta(db_session)
    payload = {"type": "income", "idempotency_key": "x1", "data": {"date": "2026-12-01", "description": "X", "amount_brl": 1, "account_id": conta.conta_id}}
    assert client.post("/api/agent/records", json=payload).status_code == 401

    _, token = make_key(db_session, user_a.usuario_id, revoked=True)
    r = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r.status_code == 401


def test_missing_idempotency_key(client, db_session, user_a):
    conta = make_conta(db_session)
    _, token = make_key(db_session, user_a.usuario_id)
    payload = {"type": "income", "data": {"date": "2026-12-01", "description": "X", "amount_brl": 1, "account_id": conta.conta_id}}
    r = client.post("/api/agent/records", headers=auth(token), json=payload)
    assert r.status_code == 422
    assert r.json()["error"] == "validation_error"


def test_config_page_create_and_revoke_key(client, db_session, user_a):
    login_client(client, "usera", "senha123")

    # page loads
    r = client.get("/configuracoes/api-agentes")
    assert r.status_code == 200

    # create
    r2 = client.get("/configuracoes/api-agentes")  # ensure csrftoken cookie
    csrf = client.cookies.get("csrftoken")
    r3 = client.post(
        "/configuracoes/api-agentes/criar",
        data={"nome": "Muse", "scopes": ["agent:bootstrap", "agent:read", "agent:write"], "csrftoken": csrf},
        follow_redirects=False,
    )
    assert r3.status_code == 200
    assert "prisma_agent_" in r3.text
    assert "Muse" in r3.text

    key = db_session.query(AgentApiKey).filter(AgentApiKey.usuario_id == user_a.usuario_id).first()
    assert key is not None
    assert key.revoked_at is None

    # revoke
    r4 = client.get("/configuracoes/api-agentes")
    csrf = client.cookies.get("csrftoken")
    r5 = client.post(f"/configuracoes/api-agentes/{key.id}/revogar", data={"csrftoken": csrf}, follow_redirects=False)
    assert r5.status_code == 303
    db_session.refresh(key)
    assert key.revoked_at is not None
