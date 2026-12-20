"""routers/relatorios.py — Relatórios e totais por categoria."""
from pathlib import Path
from datetime import date
from fastapi import APIRouter, Request, Depends, Query
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy.orm import Session
from sqlalchemy import func, extract, case, text

from app.database import get_db
from app.auth import require_login
from app.saldo_helper import com_saldo
from app.models import Operacao, Categoria, ContaBancaria

router = APIRouter(prefix="/relatorios", tags=["relatorios"])
from app.templates import templates


@router.get("/categorias", response_class=HTMLResponse)
async def totais_categoria(
    request: Request,
    m: int = Query(default=date.today().month),
    y: int = Query(default=date.today().year),
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    # Totais por categoria — 1 query com JOIN + GROUP BY
    # Usamos CASE para concatenar o nome do pai se existir
    from sqlalchemy.orm import aliased
    Pai = aliased(Categoria)
    
    totais_query = (
        db.query(
            case(
                (Categoria.categorias_pai_id.isnot(None), func.concat(Pai.categorias_nome, " > ", Categoria.categorias_nome)),
                else_=Categoria.categorias_nome
            ).label("nome_completo"),
            func.sum(Operacao.operacoes_valor).label("total")
        )
        .join(Operacao, Operacao.operacoes_categoria == Categoria.categorias_id)
        .outerjoin(Pai, Categoria.categorias_pai_id == Pai.categorias_id)
        .filter(
            extract('month', Operacao.operacoes_data_lancamento) == m,
            extract('year', Operacao.operacoes_data_lancamento) == y,
            Operacao.operacoes_validacao == 1,
            com_saldo(Operacao.operacoes_sem_saldo),
        )
        .group_by(text("nome_completo"))
        .order_by(func.sum(Operacao.operacoes_valor))
        .all()
    )
    
    return templates.TemplateResponse("relatorios/totais_categoria.html", {
        "request": request, "sessao": sessao,
        "totais": totais_query, "mes": m, "ano": y,
    })


@router.get("/pendencias", response_class=HTMLResponse)
async def pendencias(
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    """Lançamentos não confirmados (por conta) e sem categoria."""
    # Não confirmados (efetivado = 0), agrupados por conta
    nao_confirmados = (
        db.query(Operacao)
        .outerjoin(ContaBancaria, ContaBancaria.conta_id == Operacao.operacoes_conta)
        .filter(
            Operacao.operacoes_validacao == 1,
            com_saldo(Operacao.operacoes_sem_saldo),
            func.coalesce(Operacao.operacoes_efetivado, 0) != 1,
            Operacao.operacoes_data_lancamento <= date.today(),
        )
        .order_by(
            ContaBancaria.nome_conta.asc(),
            Operacao.operacoes_data_lancamento.asc(),
            Operacao.operacoes_id.asc(),
        )
        .all()
    )

    por_conta = {}
    for op in nao_confirmados:
        conta_nome = op.conta.nome_conta if op.conta else "(Sem conta)"
        conta_id = op.operacoes_conta or 0
        key = (conta_id, conta_nome)
        por_conta.setdefault(key, []).append(op)

    grupos_conta = [
        {"conta_id": k[0], "conta_nome": k[1], "itens": v}
        for k, v in por_conta.items()
    ]

    # Sem categoria: receitas/despesas/investimentos (tipo 1/2/3) que deveriam ter categoria
    sem_categoria = (
        db.query(Operacao)
        .outerjoin(ContaBancaria, ContaBancaria.conta_id == Operacao.operacoes_conta)
        .outerjoin(Categoria, Categoria.categorias_id == Operacao.operacoes_categoria)
        .filter(
            Operacao.operacoes_validacao == 1,
            com_saldo(Operacao.operacoes_sem_saldo),
            Operacao.operacoes_tipo.in_([1, 2, 3]),
            Operacao.operacoes_categoria.is_(None),
            Operacao.operacoes_data_lancamento <= date.today(),
        )
        .order_by(
            Operacao.operacoes_data_lancamento.desc(),
            Operacao.operacoes_id.desc(),
        )
        .all()
    )

    return templates.TemplateResponse("relatorios/pendencias.html", {
        "request": request,
        "sessao": sessao,
        "grupos_conta": grupos_conta,
        "sem_categoria": sem_categoria,
        "total_nao_confirmados": len(nao_confirmados),
        "total_sem_categoria": len(sem_categoria),
    })
