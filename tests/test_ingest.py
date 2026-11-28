import hashlib
import secrets
from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest
from fastapi.testclient import TestClient

from app.models import IngestDevice, PendingTransaction, Operacao, ContaBancaria, Categoria
from tests.conftest import login_client


@pytest.fixture(autouse=True)
def _reset_ingest_limits():
    import app.routers.ingest as ingest_mod
    ingest_mod._rate_hits.clear()
    ingest_mod._auth_fail_hits.clear()
    yield
    ingest_mod._rate_hits.clear()
    ingest_mod._auth_fail_hits.clear()


def make_device(db_session, owner_id, name="celular", revoked=0):
    token = secrets.token_urlsafe(32)
    token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
    d = IngestDevice(owner_id=owner_id, name=name, token_hash=token_hash, revoked=revoked, created_at=datetime.now())
    db_session.add(d)
    db_session.commit()
    db_session.refresh(d)
    return d, token


def make_item(**overrides):
    base = {
        "dedup_hash": "a" * 64,
        "source_package": "com.bank.app",
        "kind": "debit",
        "amount": 12.34,
        "merchant": "Loja X",
        "occurred_at": (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat(),
    }
    base.update(overrides)
    return base


def ingest(client, token, items):
    return client.post(
        "/ingest/notifications",
        headers={"Authorization": f"Bearer {token}"},
        json={"items": items},
    )


def test_ingest_valid_and_duplicate(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    payload_items = [make_item(dedup_hash="1" * 64), make_item(dedup_hash="2" * 64)]
    r1 = ingest(client, token, payload_items)
    assert r1.status_code == 200
    assert r1.json() == {"received": 2, "inserted": 2, "duplicates": 0}

    r2 = ingest(client, token, payload_items)
    assert r2.status_code == 200
    assert r2.json() == {"received": 2, "inserted": 0, "duplicates": 2}


@pytest.mark.parametrize("auth_header", [None, "Bearer invalido", "Bearer " + "x" * 10])
def test_ingest_invalid_token(client, db_session, user_a, auth_header):
    headers = {"Authorization": auth_header} if auth_header else {}
    r = client.post("/ingest/notifications", headers=headers, json={"items": [make_item()]})
    assert r.status_code == 401


def test_ingest_revoked_token(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id, revoked=1)
    r = ingest(client, token, [make_item()])
    assert r.status_code == 401


@pytest.mark.parametrize("auth_header,use_revoked", [
    (None, False),
    ("Bearer invalido", False),
    ("Bearer " + "x" * 10, False),
    ("Bearer revoked", True),
])
def test_ingest_empty_items_invalid_or_revoked_token_returns_401(client, db_session, user_a, auth_header, use_revoked):
    """Auth deve acontecer antes da validação do corpo: token inválido/ausente/revogado + {"items":[]} => 401."""
    if use_revoked:
        _, token = make_device(db_session, user_a.usuario_id, revoked=1)
        headers = {"Authorization": f"Bearer {token}"}
    else:
        make_device(db_session, user_a.usuario_id)  # garante que existe device, mas token usado é inválido/ausente
        headers = {"Authorization": auth_header} if auth_header else {}
    r = client.post("/ingest/notifications", headers=headers, json={"items": []})
    assert r.status_code == 401


def test_ingest_empty_items_valid_token_returns_422(client, db_session, user_a):
    """Token válido + {"items":[]} deve falhar na validação do corpo (422), não na auth."""
    _, token = make_device(db_session, user_a.usuario_id)
    r = client.post("/ingest/notifications", headers={"Authorization": f"Bearer {token}"}, json={"items": []})
    assert r.status_code == 422


def test_ingest_extra_field_rejected(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    item = make_item()
    item["raw_text"] = "segredo"
    r = ingest(client, token, [item])
    assert r.status_code == 422


@pytest.mark.parametrize("bad,field", [
    ({"amount": 0}, "amount"),
    ({"amount": -1}, "amount"),
    ({"kind": "pix"}, "kind"),
    ({"occurred_at": (datetime.now(timezone.utc) + timedelta(hours=25)).isoformat()}, "occurred_at"),
])
def test_ingest_invalid_fields(client, db_session, user_a, bad, field):
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(**bad)])
    assert r.status_code == 422


def test_ingest_batch_too_large(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    items = [make_item(dedup_hash=f"{i:064x}") for i in range(101)]
    r = ingest(client, token, items)
    assert r.status_code == 422


def test_owner_isolation(client, db_session, user_a, user_b):
    _, token_a = make_device(db_session, user_a.usuario_id, name="A")
    _, token_b = make_device(db_session, user_b.usuario_id, name="B")
    r = ingest(client, token_a, [make_item(dedup_hash="3" * 64)])
    assert r.status_code == 200

    # user_b loga e não vê pendente de A
    login_client(client, "userb")
    r = client.get("/pending?status=pending", headers={"Accept": "application/json"})
    assert r.status_code == 200
    ids = [it["id"] for it in r.json()["items"]]
    # pega id do pending de A
    p_a = db_session.query(PendingTransaction).filter(PendingTransaction.owner_id == user_a.usuario_id).first()
    assert p_a.id not in ids

    # user_b tenta confirmar/descartar pendente de A => 404
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p_a.id}/confirm", data={"conta": 1, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 404
    r = client.post(f"/pending/{p_a.id}/discard", data={"csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 404


def test_device_token_cannot_access_pending(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    r = client.get(
        "/pending?status=pending",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json"},
        follow_redirects=False,
    )
    # não deve autenticar como usuário; token de dispositivo não dá acesso
    assert r.status_code in (303, 401, 403)


def test_user_session_cannot_access_ingest(client, db_session, user_a):
    login_client(client, "usera")
    # sessão de usuário não substitui token de dispositivo
    r = client.post("/ingest/notifications", json={"items": [make_item()]})
    assert r.status_code == 401


def _seed_conta_categoria(db_session):
    conta = ContaBancaria(nome_conta="Conta Teste", tipo_conta=1)
    cat = Categoria(categorias_nome="Alimentação")
    db_session.add_all([conta, cat])
    db_session.commit()
    db_session.refresh(conta)
    db_session.refresh(cat)
    return conta, cat


def test_confirm_creates_operacao_and_atomic(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="4" * 64, kind="debit", amount=50.00, merchant="Padaria")])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).first()
    conta, cat = _seed_conta_categoria(db_session)

    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(
        f"/pending/{p.id}/confirm",
        data={
            "conta": conta.conta_id,
            "categoria": cat.categorias_id,
            "descricao": "Padaria confirmada",
            "valor": "50,00",
            "data": "2026-05-10",
            "csrftoken": csrf,
        },
        headers={"Accept": "application/json"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["ok"] is True

    db_session.expire_all()
    p2 = db_session.query(PendingTransaction).filter(PendingTransaction.id == p.id).first()
    assert p2.status == "confirmed"
    assert p2.confirmed_transaction_id is not None
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p2.confirmed_transaction_id).first()
    assert op is not None
    assert float(op.operacoes_valor) == -50.00
    assert op.operacoes_tipo == 3
    assert op.operacoes_conta == conta.conta_id
    assert op.operacoes_categoria == cat.categorias_id
    assert op.operacoes_descricao == "Padaria confirmada"

    # atomicidade: simula falha forçando erro - cria novo pending e quebra confirm
    r = ingest(client, token, [make_item(dedup_hash="5" * 64, kind="debit", amount=30.00)])
    assert r.status_code == 200
    p3 = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "5" * 64).first()

    # monkeypatch via endpoint inválido não é simples aqui; em vez disso, testa rollback por conta inválida não cria op
    csrf = client.cookies.get("csrftoken")
    ops_before = db_session.query(Operacao).count()
    r = client.post(
        f"/pending/{p3.id}/confirm",
        data={"conta": 999999, "categoria": "", "valor": "30,00", "data": "2026-05-10", "csrftoken": csrf},
        headers={"Accept": "application/json"},
    )
    assert r.status_code == 422
    db_session.expire_all()
    p3r = db_session.query(PendingTransaction).filter(PendingTransaction.id == p3.id).first()
    assert p3r.status == "pending"
    assert p3r.confirmed_transaction_id is None
    assert db_session.query(Operacao).count() == ops_before


def test_confirm_discard_already_processed(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    ingest(client, token, [make_item(dedup_hash="6" * 64)])
    p = db_session.query(PendingTransaction).first()
    conta, _ = _seed_conta_categoria(db_session)

    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 200

    csrf = client.cookies.get("csrftoken")
    r2 = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r2.status_code == 409
    r3 = client.post(f"/pending/{p.id}/discard", data={"csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r3.status_code == 409

    # discard já processado
    ingest(client, token, [make_item(dedup_hash="7" * 64)])
    p2 = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "7" * 64).first()
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p2.id}/discard", data={"csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 200
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p2.id}/discard", data={"csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 409


def _confirm_pending(client, db_session, pending_id, conta_id, categoria_id=None):
    csrf = client.cookies.get("csrftoken")
    data = {"conta": conta_id, "csrftoken": csrf}
    if categoria_id is not None:
        data["categoria"] = categoria_id
    return client.post(f"/pending/{pending_id}/confirm", data=data, headers={"Accept": "application/json"})


@pytest.mark.parametrize("occurred_at,expected_date", [
    ("2026-11-29T01:30:00Z", "2026-11-28"),
    ("2026-11-28T12:00:00Z", "2026-11-28"),
    ("2026-11-01T02:00:00Z", "2026-10-31"),  # virada de mês
])
def test_confirm_uses_sp_timezone_for_utc_occurred_at(client, db_session, user_a, occurred_at, expected_date):
    _, token = make_device(db_session, user_a.usuario_id)
    dh = hashlib.sha256(occurred_at.encode()).hexdigest()
    r = ingest(client, token, [make_item(dedup_hash=dh, occurred_at=occurred_at)])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == dh).first()
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    r = _confirm_pending(client, db_session, p.id, conta.conta_id, cat.categorias_id)
    assert r.status_code == 200
    db_session.expire_all()
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p.confirmed_transaction_id).first()
    assert op.operacoes_data_lancamento.isoformat() == expected_date


def test_confirm_naive_occurred_at_keeps_current_behavior(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    occurred_at = "2026-11-28T23:30:00"  # naive, sem tz
    dh = hashlib.sha256(occurred_at.encode()).hexdigest()
    r = ingest(client, token, [make_item(dedup_hash=dh, occurred_at=occurred_at)])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == dh).first()
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    r = _confirm_pending(client, db_session, p.id, conta.conta_id, cat.categorias_id)
    assert r.status_code == 200
    db_session.expire_all()
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p.confirmed_transaction_id).first()
    # comportamento atual: data extraída do valor naive como estava
    assert op.operacoes_data_lancamento.isoformat() == "2026-11-28"


def test_confirm_unknown_without_tipo_returns_422(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="c" * 64, kind="unknown", amount=10.0)])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "c" * 64).first()
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(
        f"/pending/{p.id}/confirm",
        data={"conta": conta.conta_id, "categoria": cat.categorias_id, "csrftoken": csrf},
        headers={"Accept": "application/json"},
    )
    assert r.status_code == 422
    db_session.expire_all()
    p2 = db_session.query(PendingTransaction).filter(PendingTransaction.id == p.id).first()
    assert p2.status == "pending"
    assert p2.confirmed_transaction_id is None
    assert db_session.query(Operacao).count() == 0


@pytest.mark.parametrize("tipo_in,expected_tipo,expected_valor", [
    ("despesa", 3, -15.00),
    ("receita", 1, 15.00),
])
def test_confirm_unknown_with_tipo_creates_correct_operacao(client, db_session, user_a, tipo_in, expected_tipo, expected_valor):
    _, token = make_device(db_session, user_a.usuario_id)
    dh = hashlib.sha256(f"unk-{tipo_in}".encode()).hexdigest()
    r = ingest(client, token, [make_item(dedup_hash=dh, kind="unknown", amount=15.0)])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == dh).first()
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(
        f"/pending/{p.id}/confirm",
        data={"conta": conta.conta_id, "categoria": cat.categorias_id, "tipo": tipo_in, "csrftoken": csrf},
        headers={"Accept": "application/json"},
    )
    assert r.status_code == 200
    db_session.expire_all()
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p.confirmed_transaction_id).first()
    assert op.operacoes_tipo == expected_tipo
    assert float(op.operacoes_valor) == expected_valor


def test_confirm_debit_credit_unchanged(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    dh_d = "d" * 64
    dh_c = "e" * 64
    ingest(client, token, [make_item(dedup_hash=dh_d, kind="debit", amount=20.0)])
    ingest(client, token, [make_item(dedup_hash=dh_c, kind="credit", amount=30.0)])
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    for dh, exp_tipo, exp_val in [(dh_d, 3, -20.0), (dh_c, 1, 30.0)]:
        p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == dh).first()
        csrf = client.cookies.get("csrftoken")
        r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "categoria": cat.categorias_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
        assert r.status_code == 200
        db_session.expire_all()
        op = db_session.query(Operacao).filter(Operacao.operacoes_id == p.confirmed_transaction_id).first()
        assert op.operacoes_tipo == exp_tipo
        assert float(op.operacoes_valor) == exp_val


def test_confirm_card_pending_matches_manual_fatura_total(client, db_session, user_a):
    # cartão
    cartao = ContaBancaria(nome_conta="Cartão Teste", tipo_conta=4, contas_cartao_fechamento=25, contas_prev_debito=5)
    db_session.add(cartao)
    db_session.commit()
    db_session.refresh(cartao)

    # fluxo manual: cria operação no cartão pelo endpoint existente
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post("/lancamentos/inserir", data={
        "descricao": "Compra manual",
        "conta": str(cartao.conta_id),
        "valor": "100,00",
        "tipo": "3",
        "data": "2026-11-10",
        "categoria": "-1",
        "efetivado": "0",
        "csrftoken": csrf,
    }, follow_redirects=False)
    assert r.status_code in (200, 302, 303)

    db_session.expire_all()
    from app.models import FaturaCartao
    f_manual = db_session.query(FaturaCartao).filter(FaturaCartao.conta_id == cartao.conta_id).first()
    assert f_manual is not None
    total_manual = float(f_manual.valor_total or 0)

    # fluxo pending: mesmo cartão, mesmo valor/data, via confirm
    _, token = make_device(db_session, user_a.usuario_id)
    dh = "f" * 64
    ingest(client, token, [make_item(dedup_hash=dh, kind="debit", amount=100.00, occurred_at="2026-11-10T12:00:00Z")])
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == dh).first()
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p.id}/confirm", data={
        "conta": cartao.conta_id,
        "valor": "100,00",
        "data": "2026-11-10",
        "csrftoken": csrf,
    }, headers={"Accept": "application/json"})
    assert r.status_code == 200

    db_session.expire_all()
    f_after = db_session.query(FaturaCartao).filter(FaturaCartao.conta_id == cartao.conta_id).first()
    assert f_after is not None
    # mesma fatura, total deve ser manual + 100 (duas operações equivalentes)
    assert float(f_after.valor_total or 0) == total_manual + (-100.00)


def test_device_token_cannot_access_ingest_devices(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    r = client.get("/ingest/devices", headers={"Authorization": f"Bearer {token}"}, follow_redirects=False)
    assert r.status_code in (303, 401, 403)


def test_csrf_exempt_only_exact_ingest_route(client, db_session, user_a):
    # /ingest/notifications sem CSRF mas com Bearer válido => 200
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="9" * 64)])
    assert r.status_code == 200

    # outra rota POST autenticada sem csrftoken => 403
    login_client(client, "usera")
    # remove csrftoken do form propositalmente
    r = client.post("/ingest/devices/999/revoke", data={}, follow_redirects=False)
    assert r.status_code == 403


def test_ingest_body_too_large_returns_413(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    big = "x" * (70 * 1024)
    r = client.post(
        "/ingest/notifications",
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
        content='{"items":[],"pad":"' + big + '"}',
    )
    assert r.status_code == 413


def test_ingest_auth_fail_limit_returns_429(client, db_session, user_a):
    make_device(db_session, user_a.usuario_id)
    for _ in range(10):
        r = client.post("/ingest/notifications", headers={"Authorization": "Bearer invalid"}, json={"items": [make_item()]})
        assert r.status_code == 401
    r = client.post("/ingest/notifications", headers={"Authorization": "Bearer invalid"}, json={"items": [make_item()]})
    assert r.status_code == 429


# ── Currency (v1.1) ──

def _seed_moeda(db_session, abrev="USD", nome="Dólar", simbolo="US$", cotacao="5.00"):
    from app.models import ContasMoeda
    m = db_session.query(ContasMoeda).filter(ContasMoeda.contas_moedas_abrev == abrev).first()
    if m:
        return m
    m = ContasMoeda(contas_moedas_nome=nome, contas_moedas_abrev=abrev, contas_moedas_simbolo=simbolo, contas_moedas_cotacao=cotacao)
    db_session.add(m)
    db_session.commit()
    db_session.refresh(m)
    return m


def test_ingest_currency_default_brl(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    item = make_item(dedup_hash="b1" * 32)
    assert "currency" not in item
    r = ingest(client, token, [item])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "b1" * 32).first()
    assert p is not None
    assert p.currency == "BRL"


def test_ingest_currency_explicit_brl(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="b2" * 32, currency="BRL")])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "b2" * 32).first()
    assert p.currency == "BRL"


def test_ingest_currency_supported_non_brl(client, db_session, user_a):
    _seed_moeda(db_session, "USD")
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="b3" * 32, currency="USD")])
    assert r.status_code == 200
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "b3" * 32).first()
    assert p.currency == "USD"


@pytest.mark.parametrize("bad_currency", ["brl", "US$", "USDT", "R$", "12", ""])
def test_ingest_currency_invalid_format_returns_422(client, db_session, user_a, bad_currency):
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="b4" * 32, currency=bad_currency)])
    assert r.status_code == 422


def test_ingest_currency_unsupported_returns_422(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    r = ingest(client, token, [make_item(dedup_hash="b5" * 32, currency="ZZZ")])
    assert r.status_code == 422
    detail = r.json().get("detail", "")
    assert "ZZZ" in str(detail)


def test_pending_serialization_includes_currency(client, db_session, user_a):
    _seed_moeda(db_session, "EUR", nome="Euro", simbolo="€", cotacao="6.00")
    _, token = make_device(db_session, user_a.usuario_id)
    ingest(client, token, [make_item(dedup_hash="b6" * 32, currency="EUR")])
    login_client(client, "usera")
    r = client.get("/pending?status=pending", headers={"Accept": "application/json"})
    assert r.status_code == 200
    item = next(it for it in r.json()["items"] if it["dedup_hash"] == "b6" * 32)
    assert item["currency"] == "EUR"


def test_confirm_brl_unchanged(client, db_session, user_a):
    _, token = make_device(db_session, user_a.usuario_id)
    ingest(client, token, [make_item(dedup_hash="b7" * 32, kind="debit", amount=25.00, currency="BRL")])
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "b7" * 32).first()
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "categoria": cat.categorias_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 200
    db_session.expire_all()
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p.confirmed_transaction_id).first()
    assert float(op.operacoes_valor) == -25.00


def test_confirm_non_brl_same_account_currency(client, db_session, user_a):
    usd = _seed_moeda(db_session, "USD")
    _, token = make_device(db_session, user_a.usuario_id)
    ingest(client, token, [make_item(dedup_hash="b8" * 32, kind="debit", amount=10.00, currency="USD")])
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "b8" * 32).first()
    conta = ContaBancaria(nome_conta="Conta USD", tipo_conta=1, conta_moeda=usd.idcontas_moedas)
    cat = Categoria(categorias_nome="Cat USD")
    db_session.add_all([conta, cat])
    db_session.commit()
    db_session.refresh(conta)
    db_session.refresh(cat)
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "categoria": cat.categorias_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 200
    db_session.expire_all()
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p.confirmed_transaction_id).first()
    assert float(op.operacoes_valor) == -10.00


def test_confirm_non_brl_different_account_currency_requires_valor_convertido(client, db_session, user_a):
    _seed_moeda(db_session, "USD")
    brl = _seed_moeda(db_session, "BRL", nome="Real", simbolo="R$", cotacao="1.00")
    _, token = make_device(db_session, user_a.usuario_id)
    ingest(client, token, [make_item(dedup_hash="b9" * 32, kind="debit", amount=10.00, currency="USD")])
    p = db_session.query(PendingTransaction).filter(PendingTransaction.dedup_hash == "b9" * 32).first()
    conta = ContaBancaria(nome_conta="Conta BRL", tipo_conta=1, conta_moeda=brl.idcontas_moedas)
    cat = Categoria(categorias_nome="Cat BRL")
    db_session.add_all([conta, cat])
    db_session.commit()
    db_session.refresh(conta)
    db_session.refresh(cat)
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    # sem valor_convertido => 422
    r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "categoria": cat.categorias_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 422
    db_session.expire_all()
    p2 = db_session.query(PendingTransaction).filter(PendingTransaction.id == p.id).first()
    assert p2.status == "pending"

    # com valor_convertido => 200 e usa valor convertido
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "categoria": cat.categorias_id, "valor_convertido": "52,50", "cotacao": "5,25", "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 200
    db_session.expire_all()
    op = db_session.query(Operacao).filter(Operacao.operacoes_id == p2.confirmed_transaction_id).first()
    assert float(op.operacoes_valor) == -52.50


def test_confirm_non_brl_unsupported_returns_422(client, db_session, user_a):
    # cria pending diretamente com currency não suportada (simula estado legado/inconsistente)
    dev, _ = make_device(db_session, user_a.usuario_id)
    p = PendingTransaction(owner_id=user_a.usuario_id, device_id=dev.id, dedup_hash="ba" * 32, source_package="pkg", kind="debit", amount=Decimal("10.00"), currency="ZZZ", merchant="M", occurred_at=datetime.now(), status="pending", created_at=datetime.now())
    db_session.add(p)
    db_session.commit()
    db_session.refresh(p)
    conta, cat = _seed_conta_categoria(db_session)
    login_client(client, "usera")
    csrf = client.cookies.get("csrftoken")
    r = client.post(f"/pending/{p.id}/confirm", data={"conta": conta.conta_id, "categoria": cat.categorias_id, "csrftoken": csrf}, headers={"Accept": "application/json"})
    assert r.status_code == 422
    assert "ZZZ" in str(r.json().get("detail", ""))
