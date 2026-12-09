"""Testes de integração do serviço de lançamento agrupado (SQLite in-memory)."""
from datetime import date
from decimal import Decimal

import pytest

from app import agrupamento_service as service
from app.agrupamento_rules import (
    TIPO_DESPESA,
    TIPO_RECEITA,
    TIPO_TRANSFERENCIA,
)
from app.agrupamento_service import AgrupamentoError
from app.models import ContaBancaria, Operacao

DATA = date(2025, 11, 10)


@pytest.fixture()
def contas(db_session):
    a = ContaBancaria(nome_conta="A (Corrente)", tipo_conta=1)
    b = ContaBancaria(nome_conta="B (Poupança)", tipo_conta=1)
    c = ContaBancaria(nome_conta="C (Invest)", tipo_conta=2)
    db_session.add_all([a, b, c])
    db_session.commit()
    return {"A": a.conta_id, "B": b.conta_id, "C": c.conta_id}


def _criar(db, contas, **kwargs):
    padrao = dict(
        tipo=TIPO_DESPESA,
        conta=contas["A"],
        descricao="Compra mercado",
        data=DATA,
        valor="1000.00",
        filhos=[
            {"tipo": TIPO_TRANSFERENCIA, "conta": contas["A"], "valor": "500.00",
             "conta_destino": contas["B"]},
            {"tipo": TIPO_DESPESA, "conta": contas["C"], "valor": "300.00"},
            {"tipo": TIPO_TRANSFERENCIA, "conta": contas["A"], "valor": "200.00",
             "conta_destino": contas["C"]},
        ],
    )
    padrao.update(kwargs)
    return service.criar_agrupado(db, **padrao)


def test_cria_pai_com_valor_derivado(db_session, contas):
    pai = _criar(db_session, contas)
    db_session.refresh(pai)

    assert pai.operacoes_agrupado == 1
    assert pai.operacoes_valor == Decimal("-1000.00")
    assert pai.operacoes_tipo == TIPO_DESPESA

    filhos = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id
    ).all()
    # 3 detalhes (1 despesa + 2 pernas primárias de transferência)
    assert len(filhos) == 3
    # pernas na conta do pai ficam sem saldo; despesa em outra conta soma
    sem_saldo = [f for f in filhos if f.operacoes_sem_saldo == 1]
    assert len(sem_saldo) == 2
    com_saldo = [f for f in filhos if f.operacoes_sem_saldo == 0]
    assert len(com_saldo) == 1
    # pares das transferências (outras contas) somam normalmente
    pares = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id.is_(None),
        Operacao.operacoes_transf_rel.isnot(None),
    ).all()
    assert len(pares) == 2
    assert all(p.operacoes_sem_saldo == 0 for p in pares)


def test_pai_recalcula_ao_adicionar_e_remover_filho(db_session, contas):
    pai = _criar(db_session, contas, filhos=[
        {"tipo": TIPO_DESPESA, "conta": contas["A"], "valor": "1000.00"},
    ])
    assert pai.operacoes_valor == Decimal("-1000.00")

    service.adicionar_filho(
        db_session, pai,
        {"tipo": TIPO_DESPESA, "conta": contas["B"], "valor": "250.00"},
    )
    db_session.refresh(pai)
    assert pai.operacoes_valor == Decimal("-1250.00")

    filho = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id,
        Operacao.operacoes_conta == contas["B"],
    ).first()
    service.remover_filho(db_session, filho)
    db_session.refresh(pai)
    assert pai.operacoes_valor == Decimal("-1000.00")


def test_nao_remove_ultimo_filho(db_session, contas):
    pai = _criar(db_session, contas, valor="100.00", filhos=[
        {"tipo": TIPO_DESPESA, "conta": contas["A"], "valor": "100.00"},
    ])
    filho = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id
    ).first()
    with pytest.raises(AgrupamentoError):
        service.remover_filho(db_session, filho)


def test_editar_filho_recalcula_pai(db_session, contas):
    pai = _criar(db_session, contas, filhos=[
        {"tipo": TIPO_DESPESA, "conta": contas["A"], "valor": "1000.00"},
    ])
    filho = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id
    ).first()

    service.editar_filho(
        db_session, filho,
        {"tipo": TIPO_DESPESA, "conta": contas["A"], "valor": "750,00"},
    )
    db_session.refresh(pai)
    assert pai.operacoes_valor == Decimal("-750.00")


def test_editar_filho_transferencia_atualiza_par(db_session, contas):
    pai = _criar(db_session, contas, valor="400.00", filhos=[
        {"tipo": TIPO_TRANSFERENCIA, "conta": contas["A"], "valor": "400.00",
         "conta_destino": contas["B"]},
    ])
    filho = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id
    ).first()
    par = db_session.get(Operacao, filho.operacoes_transf_rel)
    assert par.operacoes_conta == contas["B"]
    assert par.operacoes_valor == Decimal("400.00")

    service.editar_filho(
        db_session, filho,
        {"tipo": TIPO_TRANSFERENCIA, "conta": contas["A"], "valor": "650.00",
         "conta_destino": contas["C"]},
    )
    db_session.refresh(filho)
    db_session.refresh(par)
    assert filho.operacoes_valor == Decimal("-650.00")
    assert par.operacoes_conta == contas["C"]
    assert par.operacoes_valor == Decimal("650.00")
    assert par.operacoes_sem_saldo == 0  # perna em outra conta soma
    db_session.refresh(pai)
    assert pai.operacoes_valor == Decimal("-650.00")


def test_status_em_cascata_para_filhos(db_session, contas):
    pai = _criar(db_session, contas, valor="500.00", filhos=[
        {"tipo": TIPO_DESPESA, "conta": contas["A"], "valor": "300.00"},
        {"tipo": TIPO_TRANSFERENCIA, "conta": contas["A"], "valor": "200.00",
         "conta_destino": contas["B"]},
    ])
    service.editar_pai(db_session, pai, efetivado=1)

    filhos = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id
    ).all()
    assert all(f.operacoes_efetivado == 1 for f in filhos)
    for f in filhos:
        if f.operacoes_transf_rel:
            par = db_session.get(Operacao, f.operacoes_transf_rel)
            assert par.operacoes_efetivado == 1


def test_excluir_agrupado_remove_tudo(db_session, contas):
    pai = _criar(db_session, contas)
    total_antes = db_session.query(Operacao).count()

    service.excluir_agrupado(db_session, pai)

    assert db_session.query(Operacao).count() == 0
    # pai + 3 detalhes + 2 pares de transferência
    assert total_antes == 6


def test_pai_credito_somente_receitas_e_chegada(db_session, contas):
    pai = _criar(
        db_session, contas,
        tipo=TIPO_RECEITA,
        descricao="Salário",
        valor="5000.00",
        filhos=[
            {"tipo": TIPO_RECEITA, "conta": contas["A"], "valor": "3000.00"},
            {"tipo": TIPO_TRANSFERENCIA, "conta": contas["B"], "valor": "2000.00",
             "conta_destino": contas["A"]},
        ],
    )
    db_session.refresh(pai)
    assert pai.operacoes_valor == Decimal("5000.00")


def test_recusa_soma_diferente_do_valor_informado(db_session, contas):
    with pytest.raises(AgrupamentoError) as exc:
        _criar(db_session, contas, valor="9999.99")
    assert any("difere do valor principal" in e for e in exc.value.erros)


def test_recusa_conta_inexistente(db_session, contas):
    with pytest.raises(AgrupamentoError) as exc:
        _criar(db_session, contas, conta=99999)
    assert any("inexistente" in e for e in exc.value.erros)


def test_excluir_com_agrupamento_no_pai_e_no_filho(db_session, contas):
    pai = _criar(db_session, contas)
    filho = db_session.query(Operacao).filter(
        Operacao.operacoes_pai_id == pai.operacoes_id,
        Operacao.operacoes_tipo == TIPO_DESPESA,
    ).first()

    # filho: remove só o detalhe e recalcula o pai
    assert service.excluir_com_agrupamento(db_session, filho) is True
    db_session.refresh(pai)
    assert pai.operacoes_valor == Decimal("-700.00")

    # pai: remove o grupo inteiro
    assert service.excluir_com_agrupamento(db_session, pai) is True
    assert db_session.query(Operacao).count() == 0


def test_excluir_com_agrupamento_fora_de_agrupamento(db_session, contas):
    op = Operacao(
        operacoes_data_lancamento=DATA,
        operacoes_descricao="Solto",
        operacoes_conta=contas["A"],
        operacoes_valor=Decimal("-10.00"),
        operacoes_tipo=TIPO_DESPESA,
        operacoes_validacao=1,
    )
    db_session.add(op)
    db_session.commit()

    assert service.excluir_com_agrupamento(db_session, op) is False
    assert db_session.query(Operacao).count() == 1
