"""routers/relatorios.py — Relatórios e totais por categoria."""
from pathlib import Path
from datetime import date
from fastapi import APIRouter, Request, Depends, Query, Body
from fastapi.responses import HTMLResponse, JSONResponse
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
            Operacao.operacoes_tipo.in_([1, 2, 3]),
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

    return templates.TemplateResponse("relatorios/pendencias.html", {
        "request": request,
        "sessao": sessao,
        "grupos_conta": grupos_conta,
        "total_nao_confirmados": len(nao_confirmados),
    })


@router.get("/sem-categoria", response_class=HTMLResponse)
async def sem_categoria_page(
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    """Lançamentos passados (receita/despesa/investimento) sem categoria."""
    sem_categoria = (
        db.query(Operacao)
        .outerjoin(ContaBancaria, ContaBancaria.conta_id == Operacao.operacoes_conta)
        .filter(
            Operacao.operacoes_validacao == 1,
            com_saldo(Operacao.operacoes_sem_saldo),
            Operacao.operacoes_tipo.in_([1, 2, 3]),
            Operacao.operacoes_categoria.is_(None),
            Operacao.operacoes_data_lancamento <= date.today(),
        )
        .order_by(Operacao.operacoes_data_lancamento.desc(), Operacao.operacoes_id.desc())
        .all()
    )

    # categorias para select (com nome completo pai > filho), sem categorias pai que possuem filhas
    from sqlalchemy.orm import aliased
    Pai = aliased(Categoria)
    parent_ids = {
        row[0] for row in db.query(Categoria.categorias_pai_id)
        .filter(Categoria.categorias_pai_id.isnot(None))
        .distinct()
        .all()
    }
    cats = (
        db.query(
            Categoria.categorias_id.label("id"),
            Categoria.categorias_nome.label("nome"),
            Pai.categorias_nome.label("pai"),
            Categoria.categorias_pai_id.label("pai_id"),
            Categoria.categorias_classe.label("classe"),
        )
        .outerjoin(Pai, Categoria.categorias_pai_id == Pai.categorias_id)
        .order_by(func.coalesce(Pai.categorias_nome, Categoria.categorias_nome), Categoria.categorias_pai_id.is_(None).desc(), Categoria.categorias_nome)
        .all()
    )
    categorias = []
    for c in cats:
        if c.id in parent_ids:
            continue  # não exibir categoria pai quando houver filhas
        nome = f"{c.pai} > {c.nome}" if c.pai else c.nome
        categorias.append({"id": c.id, "nome": nome, "classe": c.classe, "pai_id": c.pai_id})

    return templates.TemplateResponse("relatorios/sem_categoria.html", {
        "request": request,
        "sessao": sessao,
        "sem_categoria": sem_categoria,
        "categorias": categorias,
        "total_sem_categoria": len(sem_categoria),
    })


@router.post("/sem-categoria/{operacao_id}/categoria")
async def sem_categoria_set(
    operacao_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"ok": False, "error": "JSON inválido"})

    categoria_id = body.get("categoria_id", None)
    op = db.query(Operacao).filter(
        Operacao.operacoes_id == operacao_id,
        Operacao.operacoes_validacao == 1,
    ).first()
    if not op:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Lançamento não encontrado"})

    if op.operacoes_tipo not in (1, 2, 3):
        return JSONResponse(status_code=422, content={"ok": False, "error": "Tipo de lançamento não permite categoria por esta tela"})

    if categoria_id is not None:
        if isinstance(categoria_id, bool) or not isinstance(categoria_id, int):
            return JSONResponse(status_code=422, content={"ok": False, "error": "categoria_id inválido"})
        cat = db.query(Categoria).filter(Categoria.categorias_id == categoria_id).first()
        if not cat:
            return JSONResponse(status_code=404, content={"ok": False, "error": "Categoria não encontrada"})

        classe = cat.categorias_classe if cat.categorias_classe is not None else 0
        permitidas = {
            1: {0, 1},      # receita
            2: {0, 2, 3},   # investimento (permissivo)
            3: {0, 3},      # despesa
        }.get(op.operacoes_tipo, {0, 1, 2, 3})
        if classe not in permitidas:
            return JSONResponse(status_code=422, content={"ok": False, "error": "Categoria incompatível com o tipo do lançamento"})

    anterior = op.operacoes_categoria
    op.operacoes_categoria = categoria_id
    db.commit()

    nome = None
    if categoria_id:
        cat = db.query(Categoria).filter(Categoria.categorias_id == categoria_id).first()
        if cat:
            if cat.categorias_pai_id:
                pai = db.query(Categoria).filter(Categoria.categorias_id == cat.categorias_pai_id).first()
                nome = f"{pai.categorias_nome} > {cat.categorias_nome}" if pai else cat.categorias_nome
            else:
                nome = cat.categorias_nome

    return JSONResponse(content={"ok": True, "operacao_id": operacao_id, "categoria_id": categoria_id, "categoria_nome": nome, "anterior_id": anterior})

@router.post("/sem-categoria/categoria-lote")
async def sem_categoria_set_lote(
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    try:
        body = await request.json()
    except Exception:
        return JSONResponse(status_code=400, content={"ok": False, "error": "JSON inválido"})

    ids = body.get("operacao_ids")
    categoria_id = body.get("categoria_id")
    if not isinstance(ids, list) or not ids or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
        return JSONResponse(status_code=422, content={"ok": False, "error": "operacao_ids inválido"})
    if isinstance(categoria_id, bool) or not isinstance(categoria_id, int):
        return JSONResponse(status_code=422, content={"ok": False, "error": "categoria_id inválido"})

    cat = db.query(Categoria).filter(Categoria.categorias_id == categoria_id).first()
    if not cat:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Categoria não encontrada"})

    ops = db.query(Operacao).filter(
        Operacao.operacoes_id.in_(ids),
        Operacao.operacoes_validacao == 1,
    ).all()
    found = {o.operacoes_id for o in ops}
    missing = [i for i in ids if i not in found]
    if missing:
        return JSONResponse(status_code=404, content={"ok": False, "error": "Lançamento não encontrado", "missing": missing})

    classe = cat.categorias_classe if cat.categorias_classe is not None else 0
    atualizados = []
    for op in ops:
        if op.operacoes_tipo not in (1, 2, 3):
            return JSONResponse(status_code=422, content={"ok": False, "error": f"Tipo não permitido (op {op.operacoes_id})"})
        permitidas = {1: {0, 1}, 2: {0, 2, 3}, 3: {0, 3}}.get(op.operacoes_tipo, {0, 1, 2, 3})
        if classe not in permitidas:
            return JSONResponse(status_code=422, content={"ok": False, "error": f"Categoria incompatível com o tipo do lançamento (op {op.operacoes_id})"})
        op.operacoes_categoria = categoria_id
        atualizados.append(op.operacoes_id)

    db.commit()

    nome = cat.categorias_nome
    if cat.categorias_pai_id:
        pai = db.query(Categoria).filter(Categoria.categorias_id == cat.categorias_pai_id).first()
        nome = f"{pai.categorias_nome} > {cat.categorias_nome}" if pai else cat.categorias_nome

    return JSONResponse(content={"ok": True, "updated_ids": atualizados, "categoria_id": categoria_id, "categoria_nome": nome})
