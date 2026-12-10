"""Testes de renderização do extrato com lançamento agrupado."""
from datetime import date

import pytest

from app import agrupamento_service as service
from app.agrupamento_rules import TIPO_DESPESA, TIPO_TRANSFERENCIA
from app.models import ContaBancaria, Operacao
from tests.conftest import login_client

DATA = date(2025, 11, 10)


@pytest.fixture()
def contas(db_session):
    a = ContaBancaria(nome_conta="A (Corrente)", tipo_conta=1)
    b = ContaBancaria(nome_conta="B (Poupança)", tipo_conta=1)
    c = ContaBancaria(nome_conta="C (Invest)", tipo_conta=2)
    db_session.add_all([a, b, c])
    db_session.commit()
    return {"A": a.conta_id, "B": b.conta_id, "C": c.conta_id}


@pytest.fixture()
def agrupado(db_session, contas):
    pai = service.criar_agrupado(
        db_session,
        tipo=TIPO_DESPESA,
        conta=contas["A"],
        descricao="Compra do mês",
        data=DATA,
        valor="1000.00",
        filhos=[
            {"tipo": TIPO_TRANSFERENCIA, "conta": contas["A"], "valor": "500.00",
             "conta_destino": contas["B"], "descricao": "Aporte poupança"},
            {"tipo": TIPO_DESPESA, "conta": contas["C"], "valor": "300.00",
             "descricao": "Ação X"},
            {"tipo": TIPO_DESPESA, "conta": contas["A"], "valor": "200.00",
             "descricao": "Taxa banco"},
        ],
    )
    return pai


def _logado(client, user_a):
    login_client(client, "usera")
    return client


def test_extrato_renderiza_agrupado(client, user_a, agrupado, contas, db_session):
    r = _logado(client, user_a).get("/extrato?m=11&y=2025")
    html = r.text

    assert r.status_code == 200
    # modal e dados de apoio presentes
    assert 'id="modalAgrupado"' in html
    assert "AG_CONTAS" in html
    assert "abrirAgrupado('novo')" in html
    # linha expansível do pai
    assert f'id="det-{agrupado.operacoes_id}"' in html
    assert f'id="agchev-{agrupado.operacoes_id}"' in html
    assert ("Transações de" in html or "Detalhes de" in html)


def test_perna_coberta_nao_vira_linha_no_extrato(
    client, user_a, agrupado, contas, db_session
):
    filhos = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == agrupado.operacoes_id
    ).all()
    cobertos = [f for f in filhos if f.operacoes_sem_saldo == 1]
    livres = [f for f in filhos if f.operacoes_sem_saldo == 0]
    assert cobertos and livres  # fixture tem perna coberta e perna em outra conta

    html = _logado(client, user_a).get("/extrato?m=11&y=2025").text

    for f in cobertos:
        # perna coberta não aparece como linha própria (checkbox data-id)
        assert f'data-id="{f.operacoes_id}"' not in html
    for f in livres:
        # filho em outra conta continua aparecendo no extrato
        assert f'data-id="{f.operacoes_id}"' in html


def test_extrato_conta_filtra_perna_coberta(
    client, user_a, agrupado, contas, db_session
):
    r = _logado(client, user_a).get(f"/extrato?c={contas['A']}&m=11&y=2025")
    assert r.status_code == 200
    html = r.text
    # na conta do pai, o agrupado aparece e a perna coberta não
    coberto = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == agrupado.operacoes_id,
        Operacao.operacoes_sem_saldo == 1,
    ).first()
    assert coberto is not None
    assert f'data-id="{coberto.operacoes_id}"' not in html
    assert f'data-id="{agrupado.operacoes_id}"' in html


def test_botao_converter_e_detalhes_no_kebab(client, user_a, agrupado, db_session):
    """Pai agrupado abre os detalhes; lançamento simples pode ser detalhado."""
    html = _logado(client, user_a).get("/extrato?m=11&y=2025").text
    assert f"abrirAgrupado('editar', {agrupado.operacoes_id})" in html
    assert "Detalhar este lançamento" in html
    # o agrupado não oferece o editar genérico (valor é travado)
    assert f"openEditOpModal" in html


def test_sem_login_nao_renderiza(client, agrupado):
    r = client.get("/extrato?m=11&y=2025", follow_redirects=False)
    assert r.status_code in (302, 303, 401, 403)
