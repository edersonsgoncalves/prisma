"""Fila de transações pendentes de ingestão (rotas web autenticadas)."""
from __future__ import annotations

from datetime import datetime, date, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from fastapi import APIRouter, Depends, Form, Query, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from sqlalchemy.orm import Session

from app.auth import require_login
from app.database import get_db
from app.models import Categoria, ContaBancaria, Operacao, PendingTransaction
from app.routers.lancamentos_utils import get_or_create_fatura, recalcular_total_fatura
from app.templates import templates

router = APIRouter(prefix="/pending", tags=["pending"])


def _wants_json(request: Request) -> bool:
    accept = (request.headers.get("accept") or "").lower()
    return "application/json" in accept and "text/html" not in accept


def _owner_id(sessao: dict) -> int:
    return int(sessao.get("id"))


def _serialize_pending(p: PendingTransaction) -> dict:
    return {
        "id": p.id,
        "owner_id": p.owner_id,
        "device_id": p.device_id,
        "dedup_hash": p.dedup_hash,
        "source_package": p.source_package,
        "kind": p.kind,
        "amount": str(p.amount),
        "merchant": p.merchant,
        "occurred_at": p.occurred_at.isoformat() if p.occurred_at else None,
        "status": p.status,
        "confirmed_transaction_id": p.confirmed_transaction_id,
        "created_at": p.created_at.isoformat() if p.created_at else None,
    }


@router.get("", response_class=HTMLResponse)
async def listar_pendentes(
    request: Request,
    status: str = Query(default="pending"),
    page: int = Query(default=1, ge=1),
    per_page: int = Query(default=20, ge=1, le=100),
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = _owner_id(sessao)
    q = db.query(PendingTransaction).filter(PendingTransaction.owner_id == owner_id)
    if status:
        q = q.filter(PendingTransaction.status == status)
    q = q.order_by(PendingTransaction.occurred_at.desc(), PendingTransaction.id.desc())
    total = q.count()
    items = q.offset((page - 1) * per_page).limit(per_page).all()

    if _wants_json(request):
        return JSONResponse({
            "items": [_serialize_pending(p) for p in items],
            "total": total,
            "page": page,
            "per_page": per_page,
        })

    contas = db.query(ContaBancaria).order_by(ContaBancaria.tipo_conta, ContaBancaria.nome_conta).all()
    categorias = db.query(Categoria).order_by(Categoria.categorias_nome).all()
    return templates.TemplateResponse(
        "pending.html",
        {
            "request": request,
            "sessao": sessao,
            "items": items,
            "total": total,
            "page": page,
            "per_page": per_page,
            "status_filter": status,
            "contas": contas,
            "categorias": categorias,
        },
    )


def _parse_decimal_br(val: str) -> Decimal:
    v = (val or "").strip().replace(".", "").replace(",", ".")
    d = Decimal(v)
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _parse_date(val: str) -> date:
    v = (val or "").strip()
    # aceita YYYY-MM-DD ou DD/MM/YYYY
    if "-" in v:
        return date.fromisoformat(v[:10])
    if "/" in v:
        return datetime.strptime(v, "%d/%m/%Y").date()
    return date.fromisoformat(v)


def _occurred_at_to_local_date(occurred_at: datetime) -> date:
    """Converte occurred_at armazenado (UTC naive) para data local America/Sao_Paulo."""
    if occurred_at is None:
        return date.today()
    sp = ZoneInfo("America/Sao_Paulo")
    if occurred_at.tzinfo is None:
        # armazenado como UTC naive; converte para SP antes de extrair data
        return occurred_at.replace(tzinfo=timezone.utc).astimezone(sp).date()
    return occurred_at.astimezone(sp).date()


@router.post("/{pending_id}/confirm")
async def confirmar_pendente(
    pending_id: int,
    request: Request,
    conta: int = Form(...),
    categoria: Optional[str] = Form(default=None),
    descricao: Optional[str] = Form(default=None),
    valor: Optional[str] = Form(default=None),
    data: Optional[str] = Form(default=None),
    tipo: Optional[str] = Form(default=None),
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = _owner_id(sessao)
    p = db.query(PendingTransaction).filter(PendingTransaction.id == pending_id).first()
    if not p or p.owner_id != owner_id:
        if _wants_json(request):
            return JSONResponse({"detail": "Não encontrado"}, status_code=404)
        return templates.TemplateResponse(
            "error.html",
            {"request": request, "sessao": sessao, "status_code": 404, "detail": "Pendente não encontrado"},
            status_code=404,
        )

    if p.status != "pending":
        if _wants_json(request):
            return JSONResponse({"detail": "Item já processado"}, status_code=409)
        return JSONResponse({"detail": "Item já processado"}, status_code=409)

    # conta deve existir
    conta_obj = db.query(ContaBancaria).filter(ContaBancaria.conta_id == conta).first()
    if not conta_obj:
        return JSONResponse({"detail": "Conta inválida"}, status_code=422)

    cat_id = None
    if categoria and str(categoria).strip() and str(categoria) != "-1":
        try:
            cat_id = int(categoria)
        except Exception:
            cat_id = None
        if cat_id is not None:
            cat_ok = db.query(Categoria.categorias_id).filter(Categoria.categorias_id == cat_id).first()
            if not cat_ok:
                return JSONResponse({"detail": "Categoria inválida"}, status_code=422)

    # valor/data editáveis; default vem do pending
    try:
        amount = _parse_decimal_br(valor) if valor and str(valor).strip() else Decimal(str(p.amount)).quantize(Decimal("0.01"))
    except Exception:
        return JSONResponse({"detail": "Valor inválido"}, status_code=422)
    if amount <= 0:
        return JSONResponse({"detail": "Valor inválido"}, status_code=422)

    try:
        dt = _parse_date(data) if data and str(data).strip() else _occurred_at_to_local_date(p.occurred_at)
    except Exception:
        return JSONResponse({"detail": "Data inválida"}, status_code=422)

    desc = (descricao or "").strip() if descricao is not None else ""
    if not desc:
        desc = p.merchant or f"Notificação {p.source_package}"

    # Mapeia tipo: unknown exige escolha explícita; debit/credit têm default editável
    tipo_in = (str(tipo).strip().lower() if tipo is not None else "")
    tipo_map = {
        "1": 1, "receita": 1, "credito": 1, "crédito": 1, "c": 1,
        "3": 3, "despesa": 3, "debito": 3, "débito": 3, "d": 3,
    }
    if p.kind == "unknown":
        if not tipo_in or tipo_in not in tipo_map:
            return JSONResponse({"detail": "Para itens 'unknown', informe o tipo: despesa ou receita."}, status_code=422)
        tipo_op = tipo_map[tipo_in]
    else:
        if tipo_in:
            if tipo_in not in tipo_map:
                return JSONResponse({"detail": "Tipo inválido. Use despesa ou receita."}, status_code=422)
            tipo_op = tipo_map[tipo_in]
        else:
            tipo_op = 1 if p.kind == "credit" else 3

    if tipo_op == 1:
        valor_op = abs(amount)
    else:
        tipo_op = 3
        valor_op = -abs(amount)

    try:
        # Transação atômica: cria lançamento real e marca pending como confirmed
        fat_id = None
        if conta_obj.tipo_conta == 4:
            fat_id = get_or_create_fatura(db, conta, dt)

        op = Operacao(
            operacoes_data_lancamento=dt,
            operacoes_descricao=desc[:255],
            operacoes_conta=conta,
            operacoes_valor=valor_op,
            operacoes_tipo=tipo_op,
            operacoes_categoria=cat_id,
            operacoes_fatura=fat_id,
            operacoes_efetivado=0,
            operacoes_validacao=1,
        )
        db.add(op)
        db.flush()

        p.status = "confirmed"
        p.confirmed_transaction_id = op.operacoes_id
        db.add(p)

        if fat_id:
            from sqlalchemy import func
            from app.models import FaturaCartao
            total = db.query(func.sum(Operacao.operacoes_valor)).filter(
                Operacao.operacoes_fatura == fat_id,
                Operacao.operacoes_tipo != 0,
                Operacao.operacoes_validacao == 1,
            ).scalar() or Decimal("0.00")
            fat_obj = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == fat_id).first()
            if fat_obj:
                fat_obj.valor_total = total
                db.add(fat_obj)

        db.commit()
    except Exception:
        db.rollback()
        return JSONResponse({"detail": "Erro ao confirmar pendente"}, status_code=500)

    if _wants_json(request):
        return JSONResponse({"ok": True, "pending_id": p.id, "confirmed_transaction_id": p.confirmed_transaction_id})
    return RedirectResponse(url="/pending?status=pending", status_code=303)


@router.post("/{pending_id}/discard")
async def descartar_pendente(
    pending_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    owner_id = _owner_id(sessao)
    p = db.query(PendingTransaction).filter(PendingTransaction.id == pending_id).first()
    if not p or p.owner_id != owner_id:
        if _wants_json(request):
            return JSONResponse({"detail": "Não encontrado"}, status_code=404)
        return templates.TemplateResponse(
            "error.html",
            {"request": request, "sessao": sessao, "status_code": 404, "detail": "Pendente não encontrado"},
            status_code=404,
        )
    if p.status != "pending":
        return JSONResponse({"detail": "Item já processado"}, status_code=409)

    p.status = "discarded"
    db.add(p)
    db.commit()

    if _wants_json(request):
        return JSONResponse({"ok": True, "pending_id": p.id, "status": p.status})
    return RedirectResponse(url="/pending?status=pending", status_code=303)
