"""Edição de lançamentos via POST /lancamentos/editar/{id}.

Regressão do bug da fatura de cartão: o select de conta da página da fatura não
tinha opção para conta cartão (tipo 4), o navegador omitia o campo `conta` do
POST e o endpoint respondia 422 {"type":"missing","loc":["body","conta"]}.
"""
from datetime import date
from decimal import Decimal

import pytest

from app.models import ContaBancaria, Operacao
from tests.conftest import login_client


@pytest.fixture()
def conta_cartao(db_session):
    c = ContaBancaria(nome_conta="Cartão (Fatura)", tipo_conta=4)
    db_session.add(c)
    db_session.commit()
    db_session.refresh(c)
    return c


@pytest.fixture()
def conta_corrente(db_session):
    c = ContaBancaria(nome_conta="Conta Corrente", tipo_conta=1)
    db_session.add(c)
    db_session.commit()
    db_session.refresh(c)
    return c


@pytest.fixture()
def lancamento(db_session, conta_cartao, user_a):
    op = Operacao(
        operacoes_data_lancamento=date(2026, 12, 10),
        operacoes_descricao="Compra na fatura",
        operacoes_conta=conta_cartao.conta_id,
        operacoes_valor=Decimal("-150.00"),
        operacoes_tipo=3,
        operacoes_validacao=1,
    )
    db_session.add(op)
    db_session.commit()
    db_session.refresh(op)
    return op


def _form(client, **extra):
    csrf = client.cookies.get("csrftoken")
    data = {
        "descricao": "Compra editada",
        "valor": "150,00",
        "tipo": "3",
        "data": "2026-12-10",
        "csrftoken": csrf,
    }
    data.update(extra)
    return data


def test_editar_sem_campo_conta_mantem_conta_atual(client, db_session, lancamento, conta_cartao):
    """POST sem `conta` (campo omitido pelo select) não pode dar 422."""
    login_client(client, "usera")
    r = client.post(
        f"/lancamentos/editar/{lancamento.operacoes_id}",
        data=_form(client),
        follow_redirects=False,
    )
    assert r.status_code == 303

    db_session.refresh(lancamento)
    assert lancamento.operacoes_conta == conta_cartao.conta_id
    assert lancamento.operacoes_descricao == "Compra editada"


def test_editar_com_campo_conta_troca_de_conta(client, db_session, lancamento, conta_corrente):
    """Envio normal com `conta` continua trocando a conta."""
    login_client(client, "usera")
    r = client.post(
        f"/lancamentos/editar/{lancamento.operacoes_id}",
        data=_form(client, conta=str(conta_corrente.conta_id)),
        follow_redirects=False,
    )
    assert r.status_code == 303

    db_session.refresh(lancamento)
    assert lancamento.operacoes_conta == conta_corrente.conta_id


def test_editar_conta_invalida_continua_422(client, db_session, lancamento):
    """Valor não numérico em `conta` continua sendo rejeitado (não é o bug)."""
    login_client(client, "usera")
    r = client.post(
        f"/lancamentos/editar/{lancamento.operacoes_id}",
        data=_form(client, conta="nao-numerico"),
        follow_redirects=False,
    )
    assert r.status_code == 422
