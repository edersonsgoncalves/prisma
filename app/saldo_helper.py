"""Helper central de somas de saldo para lançamento agrupado.

Regra (plano do lançamento agrupado):
- o pai conta em todas as somas (é a linha real do banco/OFX);
- a perna de filho coberta pela conta do pai fica com `sem_saldo = 1`
  e é excluída de somas e de listagens de raiz;
- pernas em outras contas (`sem_saldo = 0`) somam normalmente.

Todo `func.sum(Operacao.operacoes_valor)` do sistema deve passar por aqui
para não contar duas vezes o mesmo movimento.
"""
from sqlalchemy import case, func
from sqlalchemy.sql import ColumnElement


def com_saldo(coluna_sem_saldo) -> ColumnElement:
    """Cláusula WHERE: apenas linhas que contam em somas de saldo."""
    return func.coalesce(coluna_sem_saldo, 0) == 0


def soma_sem_duplicidade(coluna_valor, coluna_sem_saldo) -> ColumnElement:
    """`SUM(valor)` zerando as pernas cobertas pelo lançamento pai.

    Usar quando a linha não pode sair do WHERE (ex.: agregação com JOIN).
    """
    return func.sum(
        case(
            (func.coalesce(coluna_sem_saldo, 0) == 0, coluna_valor),
            else_=0,
        )
    )
