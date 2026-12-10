"""routers/faturas.py — Faturas de cartão de crédito."""
from decimal import Decimal, InvalidOperation
from pathlib import Path
from datetime import date, datetime
from dateutil.relativedelta import relativedelta
from fastapi import APIRouter, Request, Depends, Query, Form, UploadFile, File, HTTPException
from fastapi.responses import HTMLResponse, RedirectResponse, JSONResponse
from fastapi.templating import Jinja2Templates
from app.templates import templates
from sqlalchemy.orm import Session, joinedload
from sqlalchemy import extract, func, inspect,select
import csv
import io
import json

from app.database import get_db
from app.auth import require_login
from app.saldo_helper import com_saldo
from app.models import FaturaCartao, Operacao, ContaBancaria, Categoria, CartaoAdicional, Projeto
from app.routers.lancamentos_utils import log_evento, recalcular_total_fatura
from app.helpers import formata_moeda_brl, mostra_data, cor_valor, mes_por_extenso, formata_parcela

router = APIRouter(prefix="/faturas", tags=["faturas"])
BASE_DIR = Path(__file__).resolve().parent.parent
# templates = Jinja2Templates(directory=str(BASE_DIR / "templates"))

MESES_PT = {
    1: 'Jan', 2: 'Fev', 3: 'Mar', 4: 'Abr',
    5: 'Mai', 6: 'Jun', 7: 'Jul', 8: 'Ago',
    9: 'Set', 10: 'Out', 11: 'Nov', 12: 'Dez'
}

MESES_PT_COMPLETO = {
    1: 'Janeiro', 2: 'Fevereiro', 3: 'Março', 4: 'Abril',
    5: 'Maio', 6: 'Junho', 7: 'Julho', 8: 'Agosto',
    9: 'Setembro', 10: 'Outubro', 11: 'Novembro', 12: 'Dezembro'
}


@router.get("", response_class=HTMLResponse)
async def listar_faturas(
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    faturas = (
        db.query(FaturaCartao)
        .options(joinedload(FaturaCartao.cartao))
        .order_by(FaturaCartao.data_vencimento.desc())
        .all()
    )
    return templates.TemplateResponse("faturas.html", {
        "request": request, "sessao": sessao, "faturas": faturas, "hoje": date.today(),
    })

@router.get("/{fatura_id}", response_class=HTMLResponse)
async def detalhe_fatura(
    fatura_id: int,
    request: Request,
    sessao=Depends(require_login),
    db: Session = Depends(get_db),
):
    fatura = (
        db.query(FaturaCartao)
        .options(joinedload(FaturaCartao.cartao).joinedload(ContaBancaria.adicionais))
        .filter(FaturaCartao.fatura_id == fatura_id)
        .first()
    )
    
    if not fatura:
        from fastapi.responses import RedirectResponse
        return RedirectResponse(url="/faturas")

# --- LÓGICA DE NAVEGAÇÃO ENTRE FATURAS ---
    # No seu modelo, o campo é 'conta_id'
    id_do_cartao = fatura.conta_id
    data_ref = fatura.data_vencimento

    # 1. Fatura Anterior (A mais próxima antes da atual)
    fatura_anterior = (
        db.query(FaturaCartao.fatura_id)
        .filter(FaturaCartao.conta_id == id_do_cartao, 
                FaturaCartao.data_vencimento < data_ref)
        .order_by(FaturaCartao.data_vencimento.desc())
        .first()
    )

    # 2. Próxima Fatura (A mais próxima depois da atual)
    proxima_fatura = (
        db.query(FaturaCartao.fatura_id)
        .filter(FaturaCartao.conta_id == id_do_cartao, 
                FaturaCartao.data_vencimento > data_ref)
        .order_by(FaturaCartao.data_vencimento.asc())
        .first()
    )

    # 3. Fatura "Lógica" Atual (Baseada na data de hoje)
    from datetime import date
    hoje = date.today()
    inicio_mes = hoje.replace(day=1)
    
    id_atual_logic = (
        db.query(FaturaCartao.fatura_id)
        .filter(
            FaturaCartao.conta_id == id_do_cartao,
            FaturaCartao.data_vencimento >= inicio_mes,
            FaturaCartao.fechado == 0  # No seu modelo é SmallInteger, usamos 0 para aberta
        )
        .order_by(FaturaCartao.data_vencimento.asc())
        .first()
    )

    # Se não houver uma aberta para este mês, pegamos a última fatura existente desse cartão
    if not id_atual_logic:
        id_atual_logic = (
            db.query(FaturaCartao.fatura_id)
            .filter(FaturaCartao.conta_id == id_do_cartao)
            .order_by(FaturaCartao.data_vencimento.desc())
            .first()
        )
    # --- FIM DA LÓGICA DE NAVEGAÇÃO ---

    # --- ÍNDICE DE MESES ---
    faturas_do_cartao = (
        db.query(FaturaCartao)
        .filter(FaturaCartao.conta_id == id_do_cartao)
        .order_by(FaturaCartao.data_vencimento.asc())
        .all()
    )
    
    indice_faturas = []
    for f in faturas_do_cartao:
        if f.data_vencimento:
            indice_faturas.append({
                "id": f.fatura_id,
                "mes": f.data_vencimento.month,
                "ano": f.data_vencimento.year,
                "nome_abreviado": MESES_PT[f.data_vencimento.month],
                "fechado": f.fechado
            })
    
    # Mês formatado em PT
    mes_venc_pt = ""
    if fatura.data_vencimento:
        mes_venc_pt = f"{MESES_PT_COMPLETO[fatura.data_vencimento.month]} {fatura.data_vencimento.year}"

    operacoes_todas = (
        db.query(Operacao)
        .options(
            joinedload(Operacao.adicional),
            joinedload(Operacao.transf_rel_obj).joinedload(Operacao.conta),
            joinedload(Operacao.categoria_obj),
        )
        .filter(
            Operacao.operacoes_fatura == fatura_id,
            Operacao.operacoes_validacao == 1,
            com_saldo(Operacao.operacoes_sem_saldo),
        )
        .order_by(Operacao.operacoes_data_lancamento)
        .all()
    )

    # Separação: Lançamentos normais vs Pagamentos de Fatura (Tipo 0)
    pagamentos = [op for op in operacoes_todas if op.operacoes_tipo == 0]
    operacoes = [op for op in operacoes_todas if op.operacoes_tipo != 0]
    
    # Agrupamento para a UI: Evita erro de 'NoneType' vs 'int' no Jinja2
    # Ordenamos primeiro por adicional_id (None -> 0) e depois por data
    ops_sorted = sorted(operacoes, key=lambda x: (x.operacoes_adicional_id or 0, x.operacoes_data_lancamento))
    
    from itertools import groupby
    operacoes_agrupadas = []
    for add_id, group in groupby(ops_sorted, key=lambda x: x.operacoes_adicional_id):
        operacoes_agrupadas.append((add_id, list(group)))
    
    # Precisamos das contas para o modal de transferência
    contas = db.query(ContaBancaria).order_by(ContaBancaria.nome_conta).all()
    categorias = db.query(Categoria).order_by(
        func.coalesce(Categoria.categorias_pai_id, Categoria.categorias_id),
        Categoria.categorias_pai_id.isnot(None),
        Categoria.categorias_nome
    ).all()
    projetos = db.query(Projeto).order_by(Projeto.projetos_nome).all()

    # --- ENRIQUECIMENTO DE DADOS PARA A SIDEBAR ---
    stats = {
        "saldo_anterior": Decimal("0.00"),
        "total_pago": Decimal("0.00"),
        "despesas": Decimal("0.00"),
        "total_conciliado": Decimal("0.00"),
        "total_nao_conciliado": Decimal("0.00"),
        "total_fatura": Decimal("0.00"),
        "total_creditos_fatura": Decimal ("0.00"),
    }
    
    if fatura_anterior:
        f_ant = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == fatura_anterior.fatura_id).first()
        if f_ant:
            stats["saldo_anterior"] = f_ant.valor_total or Decimal("0.00")

    # Calcula valor total da fatura
    stats["total_fatura"] = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_valor < 0,
        Operacao.operacoes_tipo !=0,
        Operacao.operacoes_validacao == 1,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")
    
    # Calcula valor de créditos que possam exitir
    stats["total_creditos_fatura"] = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_valor > 0,
        Operacao.operacoes_tipo !=0,
        Operacao.operacoes_validacao == 1,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")

    # Soma de pagamentos (Tipos 0 e 4 para manter compatibilidade)
    stats["total_pago"] = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_valor > 0,
        Operacao.operacoes_tipo.in_([0, 4]),
        Operacao.operacoes_validacao == 1,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")

    # Soma de despesas (valores negativos)
    stats["despesas"] = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_tipo != 0,
        Operacao.operacoes_validacao == 1,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")

    # Estatísticas de Conciliação
    stats["total_conciliado"] = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_efetivado == 1,
        Operacao.operacoes_tipo != 0,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")

    stats["total_nao_conciliado"] = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_efetivado == 0,
        Operacao.operacoes_tipo != 0,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")

    # Informações de Limite
    limite = fatura.cartao.contas_limite or Decimal("0.00")
    # Utilizado: saldo atual do cartão (soma de todas as operações válidas na conta do cartão)
    utilizado = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_conta == id_do_cartao,
        Operacao.operacoes_validacao == 1,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")
    
    utilizado_abs = abs(utilizado)
    limite_info = {
        "limite": limite,
        "utilizado": utilizado_abs,
        "disponivel": limite - utilizado_abs
    }

    status = ""
    if fatura.fechado == 1:
        status = "Fatura fechada"
    else: 
        if fatura.data_vencimento < date.today():
            diff_dias = (date.today() - fatura.data_vencimento).days
            status = f"Vencido há {diff_dias} dias"
        elif fatura.data_vencimento > date.today():
            diff_dias = (fatura.data_vencimento - date.today()).days
            status = f"Vence em {diff_dias} dias"
        elif fatura.data_vencimento == date.today():
            status = "Vencimento hoje"
    
    # -----------------------------------------------

    return templates.TemplateResponse("faturas_detalhes.html", {
        "request": request, 
        "sessao": sessao,
        "fatura": fatura, 
        "operacoes": operacoes,
        "contas_todas": contas, 
        "categorias": categorias,
        "projetos": projetos,
        "id_anterior": fatura_anterior.fatura_id if fatura_anterior else None,
        "id_proxima": proxima_fatura.fatura_id if proxima_fatura else None,
        "id_atual_logica": id_atual_logic.fatura_id if id_atual_logic else None,
        "stats": stats,
        "limite_info": limite_info,
        "indice_faturas": indice_faturas,
        "mes_venc_pt": mes_venc_pt,
        "faturas_todas": faturas_do_cartao,
        "operacoes_agrupadas": operacoes_agrupadas,
        "pagamentos": pagamentos,
        "status": status,
    })

@router.get("/{fatura_id}/fechar")
async def fechar_fatura(
    fatura_id: int,
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    fatura = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == fatura_id).first()
    
    # Validação inicial
    if not fatura or fatura.fechado == 1:
        return RedirectResponse(url=f"/faturas/{fatura_id}", status_code=303)

    # Verifica se há operações não conciliadas
    operacoes_nao_conciliadas = db.query(func.count(Operacao.operacoes_id)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_efetivado == 0,
        Operacao.operacoes_tipo != 0
    ).scalar()

    if operacoes_nao_conciliadas:
        return RedirectResponse(
            url=f"/faturas/{fatura_id}?erro=conciliacao", 
            status_code=303
        )

    # Se data_vencimento for None, usamos a data de hoje como base
    base_venc = fatura.data_vencimento or date.today()
    
    # Se data_fechamento for None, podemos assumir 7 dias antes do vencimento 
    # ou usar a data de hoje. Aqui usaremos hoje como segurança.
    base_fech = fatura.data_fechamento or (base_venc - relativedelta(days=7))

    # Agora a soma nunca falhará
    proxima_venc = base_venc + relativedelta(months=1)
    proxima_fech = base_fech + relativedelta(months=1)

    # Atualiza valores da fatura atual
    valor_total = db.query(func.sum(Operacao.operacoes_valor)).filter(
        Operacao.operacoes_fatura == fatura_id,
        Operacao.operacoes_efetivado == 1,
        Operacao.operacoes_tipo != 0,
        com_saldo(Operacao.operacoes_sem_saldo),
    ).scalar() or Decimal("0.00")

    fatura.valor_total = valor_total

    # 2. Verifica se a próxima fatura já existe para esse cartão
    proxima_mes_ref = proxima_venc.replace(day=1)
    existe = db.query(FaturaCartao).filter(
        FaturaCartao.conta_id == fatura.conta_id,
        FaturaCartao.data_vencimento == proxima_venc
    ).first()
    if not existe:
        existe = db.query(FaturaCartao).filter(
            FaturaCartao.conta_id == fatura.conta_id,
            FaturaCartao.mes_referencia == proxima_mes_ref
        ).first()
    if not existe:
        existe = db.query(FaturaCartao).filter(
            FaturaCartao.conta_id == fatura.conta_id,
            FaturaCartao.fechado == 0,
            FaturaCartao.data_vencimento > fatura.data_vencimento
        ).order_by(FaturaCartao.data_vencimento.asc()).first()

    if not existe:
        nova_fatura = FaturaCartao(
            conta_id=fatura.conta_id,
            data_vencimento=proxima_venc,
            data_fechamento=proxima_fech,
            fechado=0,
            valor_total=0,
            mes_referencia=proxima_venc.replace(day=1) # Recomendado preencher este campo
        )
        db.add(nova_fatura)
        db.flush() # Garante que a nova_fatura ganhe um ID antes do log
    
        fatura_id_final = nova_fatura.fatura_id  # Captura o ID recém-criado
    else:
        fatura_id_final = existe.fatura_id 

    cartao_nome = db.query(ContaBancaria).filter(
        ContaBancaria.conta_id == fatura.conta_id
    ).first()

    cartao_nome_tratado = cartao_nome.nome_conta if cartao_nome else "Sem Nome"


    # Gerar lançamento de pagamento para próxima fatura
    op_pagamento_saida = Operacao(
        operacoes_data_lancamento=base_venc,
        operacoes_valor=-abs(valor_total),
        operacoes_tipo=0,
        operacoes_validacao=1,
        operacoes_efetivado=0,
        operacoes_conta=fatura.cartao.contas_prev_debito,
        operacoes_descricao=f"Pagamento fatura | {cartao_nome_tratado} | Fatura {MESES_PT[fatura.mes_referencia.month]}/{fatura.mes_referencia.strftime('%y')}"
    )
    db.add(op_pagamento_saida)
    db.flush()
    op_pagamento_entrada = Operacao(
        operacoes_data_lancamento=base_venc,
        operacoes_valor=abs(valor_total),
        operacoes_tipo=0,
        operacoes_transf_rel=op_pagamento_saida.operacoes_id,
        operacoes_validacao=1,
        operacoes_efetivado=0,
        operacoes_fatura=fatura_id_final,
        operacoes_conta=fatura.conta_id,
        operacoes_descricao=f"Pagamento fatura | {cartao_nome_tratado} | Fatura {MESES_PT[fatura.mes_referencia.month]}/{fatura.mes_referencia.strftime('%y')}"
    )
    db.add(op_pagamento_entrada)
    db.flush()
    op_pagamento_saida.operacoes_transf_rel = op_pagamento_entrada.operacoes_id

    fatura.fechado = 1
    
    
    log_evento(db, "UPDATE", "FATURA", fatura.fatura_id, 
               f"Fatura fechada no valor de {formata_moeda_brl(abs(valor_total))}. Próxima fatura com vencimento em {mostra_data(proxima_venc)}", 
               sessao.get("id"))
    
    db.commit()
    # Garante total atualizado também no ciclo seguinte (caso já existisse)
    if fatura_id_final != fatura_id:
        recalcular_total_fatura(db, fatura_id_final)

    return RedirectResponse(url=f"/faturas/{fatura_id_final}", status_code=303)


@router.get("/{fatura_id}/reabrir")
async def reabrir_fatura(
    fatura_id: int,
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    fatura = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == fatura_id).first()
    if not fatura or fatura.fechado != 1:
        return RedirectResponse(url=f"/faturas/{fatura_id}", status_code=303)

    cartao_nome = db.query(ContaBancaria).filter(ContaBancaria.conta_id == fatura.conta_id).first()
    cartao_nome_tratado = cartao_nome.nome_conta if cartao_nome else "Sem Nome"
    desc_pagamento = (
        f"Pagamento fatura | {cartao_nome_tratado} | "
        f"Fatura {MESES_PT[fatura.mes_referencia.month]}/{fatura.mes_referencia.strftime('%y')}"
    )

    pagamentos_auto = db.query(Operacao).filter(
        Operacao.operacoes_tipo == 0,
        Operacao.operacoes_validacao == 1,
        Operacao.operacoes_conta == fatura.conta_id,
        Operacao.operacoes_descricao == desc_pagamento,
        Operacao.operacoes_valor > 0,
    ).all()

    faturas_para_recalcular = set()
    for op_entrada in pagamentos_auto:
        op_saida = None
        if op_entrada.operacoes_transf_rel:
            op_saida = db.query(Operacao).filter(
                Operacao.operacoes_id == op_entrada.operacoes_transf_rel
            ).first()

        if op_saida and int(op_saida.operacoes_tipo) == 0:
            # Desvincula para evitar restrições de FK entre o par
            op_saida.operacoes_transf_rel = None
            op_entrada.operacoes_transf_rel = None
            db.flush()

            if op_saida.operacoes_fatura:
                faturas_para_recalcular.add(op_saida.operacoes_fatura)
            if op_entrada.operacoes_fatura:
                faturas_para_recalcular.add(op_entrada.operacoes_fatura)

            db.delete(op_saida)
            db.delete(op_entrada)

    fatura.fechado = 0
    log_evento(
        db,
        "UPDATE",
        "FATURA",
        fatura.fatura_id,
        f"Fatura reaberta (pagamentos automáticos removidos: {len(pagamentos_auto)})",
        sessao.get("id"),
    )
    db.commit()

    for f_id in faturas_para_recalcular:
        recalcular_total_fatura(db, f_id)

    return RedirectResponse(url=f"/faturas/{fatura_id}", status_code=303)


@router.post("/pagar")
async def pagar_fatura(
    request: Request,
    descricao: str = Form(...),
    valor: str = Form(...),
    data: str = Form(...),
    conta_origem: int = Form(...),
    conta_destino_fatura: int = Form(...), # ID da FATURA, mas conta_destino real é o cartão
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    fatura = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == conta_destino_fatura).first()
    if not fatura:
        return JSONResponse(status_code=404, content={"erro": "Fatura não encontrada"})

    # Limpa formatação BRL
    valor_limpo = valor.replace(".", "").replace(",", ".")
    valor_float = float(valor_limpo)

    dt_operacao = date.fromisoformat(data)
    
    # A conta_destino da operação é o ID da conta do cartão (fatura.conta_id)
    conta_cartao_id = fatura.conta_id

    # Criamos o pagamento de fatura (par 0/0 para uniformizar com o fechamento automático)
    # 1. Saída da conta bancária
    op_saida = Operacao(
        operacoes_data_lancamento=dt_operacao,
        operacoes_descricao=descricao,
        operacoes_conta=conta_origem,
        operacoes_valor=-valor_float,
        operacoes_tipo=0,  # Pagamento de Fatura
        operacoes_efetivado=1,
        operacoes_data_efetivado=datetime.now(),
        operacoes_validacao=1
    )

    # 2. Entrada no cartão (reduz saldo devedor / quita fatura)
    op_entrada = Operacao(
        operacoes_data_lancamento=dt_operacao,
        operacoes_descricao=descricao,
        operacoes_conta=conta_cartao_id,
        operacoes_valor=valor_float,
        operacoes_fatura=fatura.fatura_id,  # Vincula à fatura paga
        operacoes_tipo=0,  # Pagamento de Fatura
        operacoes_efetivado=1,
        operacoes_data_efetivado=datetime.now(),
        operacoes_validacao=1
    )

    db.add(op_saida)
    db.add(op_entrada)
    db.flush()

    op_saida.operacoes_transf_rel = op_entrada.operacoes_id
    op_entrada.operacoes_transf_rel = op_saida.operacoes_id

    log_evento(db, "INSERT", "PAGAMENTO_FATURA", op_saida.operacoes_id, f"Pagamento de {formata_moeda_brl(valor_float)} para fatura {fatura.fatura_id}", sessao.get("id"))
    db.commit()
    recalcular_total_fatura(db, fatura.fatura_id)

    return RedirectResponse(url=f"/faturas/{fatura.fatura_id}", status_code=303)


@router.post("/mover-lancamento")
async def mover_lancamento_fatura(
    operacao_id: int = Form(...),
    nova_fatura_id: int = Form(...),
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    op = db.query(Operacao).filter(Operacao.operacoes_id == operacao_id).first()
    if not op:
        return RedirectResponse(url="/faturas", status_code=303)

    nova_fatura = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == nova_fatura_id).first()
    if not nova_fatura:
        destino = op.operacoes_fatura or "/faturas"
        return RedirectResponse(url=f"/faturas/{destino}" if isinstance(destino, int) else destino, status_code=303)

    id_antiga = op.operacoes_fatura
    if id_antiga == nova_fatura_id:
        return RedirectResponse(url=f"/faturas/{nova_fatura_id}", status_code=303)

    op.operacoes_fatura = nova_fatura_id
    if int(nova_fatura.fechado or 0) == 1:
        nova_fatura.fechado = 0
        log_evento(db, "UPDATE", "FATURA", nova_fatura.fatura_id, "Fatura reaberta automaticamente por movimentação de lançamento.", sessao.get("id"))

    log_evento(db, "UPDATE", "OPERACAO", operacao_id, f"Movido da fatura {id_antiga} para {nova_fatura_id}", sessao.get("id"))
    db.commit()

    if id_antiga:
        recalcular_total_fatura(db, id_antiga)
    recalcular_total_fatura(db, nova_fatura_id)

    return RedirectResponse(url=f"/faturas/{nova_fatura_id}", status_code=303)


@router.post("/converter-transferencia")
async def converter_em_transferencia(
    operacao_id: int = Form(...),
    conta_destino_id: int = Form(...),
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    op = db.query(Operacao).filter(Operacao.operacoes_id == operacao_id).first()
    if not op or op.operacoes_transf_rel:
        return RedirectResponse(url="/faturas", status_code=303)

    import uuid

    # Determina se a operação faz parte de uma série (grupo_id preenchido)
    grupo_id_original = op.operacoes_grupo_id

    if grupo_id_original:
        # Busca todas as parcelas do grupo que ainda não foram convertidas
        parcelas = (
            db.query(Operacao)
            .filter(
                Operacao.operacoes_grupo_id == grupo_id_original,
                Operacao.operacoes_transf_rel == None,
                Operacao.operacoes_validacao == 1,
            )
            .order_by(Operacao.operacoes_data_lancamento)
            .all()
        )
    else:
        # Lançamento avulso — converte apenas este
        parcelas = [op]

    # Novo grupo para os espelhos (lado destino da transferência)
    grupo_espelhos = f"TRF-CONV-{uuid.uuid4().hex[:8]}"
    faturas_recalc = set()

    for parcela in parcelas:
        # Determina o valor correto de saída/entrada
        valor_abs = abs(float(parcela.operacoes_valor))
        if int(parcela.operacoes_tipo) == 1:  # era receita → entrada da transf
            parcela.operacoes_valor = valor_abs
            valor_espelho = -valor_abs
        else:  # era despesa → saída da transf
            parcela.operacoes_valor = -valor_abs
            valor_espelho = valor_abs

        parcela.operacoes_tipo = 4
        parcela.operacoes_categoria = None
        # Preserva grupo_id original (série de origem) ou atribui o novo grupo
        if not parcela.operacoes_grupo_id:
            parcela.operacoes_grupo_id = grupo_espelhos

        # Cria o espelho na conta destino
        espelho = Operacao(
            operacoes_data_lancamento=parcela.operacoes_data_lancamento,
            operacoes_descricao=parcela.operacoes_descricao,
            operacoes_conta=conta_destino_id,
            operacoes_valor=valor_espelho,
            operacoes_tipo=4,
            operacoes_parcela=parcela.operacoes_parcela,
            operacoes_efetivado=parcela.operacoes_efetivado,
            operacoes_data_efetivado=parcela.operacoes_data_efetivado,
            operacoes_validacao=1,
            operacoes_grupo_id=grupo_espelhos,
        )
        db.add(espelho)
        db.flush()

        parcela.operacoes_transf_rel = espelho.operacoes_id
        espelho.operacoes_transf_rel = parcela.operacoes_id

        if parcela.operacoes_fatura:
            faturas_recalc.add(parcela.operacoes_fatura)

    log_evento(
        db, "UPDATE", "OPERACAO", op.operacoes_id,
        f"Convertido{'a série' if grupo_id_original else ''} para transferência "
        f"({len(parcelas)} lançamento(s) → conta {conta_destino_id})",
        sessao.get("id"),
    )
    db.commit()

    for f_id in faturas_recalc:
        recalcular_total_fatura(db, f_id)

    return RedirectResponse(url=f"/faturas/{op.operacoes_fatura}", status_code=303)


def _parse_valor_lote(raw):
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    s = s.replace("R$", "").replace(" ", "")
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def _parse_data_lote(raw):
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            pass
    return None


def _parse_int_lote(raw):
    if raw is None:
        return None
    s = str(raw).strip()
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _ler_lote_arquivo(filename: str, content: bytes):
    nome = (filename or "").lower()
    texto = content.decode("utf-8-sig")
    registros = []

    if nome.endswith(".json"):
        dados = json.loads(texto)
        if isinstance(dados, dict):
            dados = dados.get("items") or dados.get("lancamentos") or dados.get("registros") or []
        if not isinstance(dados, list):
            raise ValueError("JSON deve ser uma lista de objetos ou conter items/lancamentos/registros.")
        for i, item in enumerate(dados, start=1):
            if not isinstance(item, dict):
                raise ValueError(f"Linha {i}: item JSON inválido.")
            registros.append(item)
        return registros

    # CSV / TXT
    delim = ","
    try:
        sample = texto[:4096]
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t")
        delim = dialect.delimiter
    except Exception:
        if ";" in texto.splitlines()[0] if texto.splitlines() else "":
            delim = ";"

    reader = csv.DictReader(io.StringIO(texto), delimiter=delim)
    for row in reader:
        normalizado = {}
        for k, v in (row or {}).items():
            if k is None:
                continue
            chave = str(k).strip().lower().replace(" ", "_")
            normalizado[chave] = v
        registros.append(normalizado)
    return registros


@router.get("/{fatura_id}/importar-lote", response_class=HTMLResponse)
async def importar_lote_fatura_page(
    fatura_id: int,
    request: Request,
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    fatura = db.query(FaturaCartao).options(joinedload(FaturaCartao.cartao)).filter(FaturaCartao.fatura_id == fatura_id).first()
    if not fatura:
        return RedirectResponse(url="/faturas", status_code=303)
    categorias = db.query(Categoria).order_by(
        func.coalesce(Categoria.categorias_pai_id, Categoria.categorias_id),
        Categoria.categorias_pai_id.isnot(None),
        Categoria.categorias_nome
    ).all()
    adicionais = db.query(CartaoAdicional).filter(CartaoAdicional.conta_id == fatura.conta_id).order_by(CartaoAdicional.adicional_nome).all()
    return templates.TemplateResponse("importar_lote_fatura.html", {
        "request": request,
        "sessao": sessao,
        "fatura": fatura,
        "categorias": categorias,
        "adicionais": adicionais,
    })


@router.post("/{fatura_id}/importar-lote/preview")
async def importar_lote_preview(
    fatura_id: int,
    arquivo: UploadFile = File(...),
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    fatura = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == fatura_id).first()
    if not fatura:
        raise HTTPException(status_code=404, detail="Fatura não encontrada.")
    conteudo = await arquivo.read()
    if len(conteudo) > 2 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Arquivo excede 2MB.")
    try:
        registros = _ler_lote_arquivo(arquivo.filename or "", conteudo)
    except Exception as e:
        raise HTTPException(status_code=400, detail=f"Arquivo inválido: {e}")

    adicionais = db.query(CartaoAdicional).filter(CartaoAdicional.conta_id == fatura.conta_id).all()
    mapa_adicional = {}
    for a in adicionais:
        if a.adicional_nome:
            mapa_adicional[a.adicional_nome.strip().lower()] = a.adicional_id
        if a.cartao_final:
            mapa_adicional[str(a.cartao_final).strip()] = a.adicional_id

    existentes = db.query(Operacao).filter(
        Operacao.operacoes_fatura == fatura.fatura_id,
        Operacao.operacoes_validacao == 1,
    ).all()

    itens = []
    erros = []
    for idx, r in enumerate(registros, start=1):
        get = lambda *keys: next((r.get(k) for k in keys if r.get(k) not in (None, "")), None)
        data_raw = get("data", "date", "data_lancamento", "operacoes_data_lancamento")
        desc_raw = get("descricao", "description", "historico", "memo", "operacoes_descricao")
        valor_raw = get("valor", "value", "amount", "operacoes_valor")
        tipo_raw = get("tipo", "type", "operacoes_tipo")
        parcela_raw = get("parcela", "parcelas", "operacoes_parcela")
        adicional_raw = get("adicional", "adicional_nome", "cartao_final", "operacoes_adicional_id")
        efetivado_raw = get("efetivado", "conciliado", "operacoes_efetivado")
        categoria_raw = get("categoria", "categoria_id", "operacoes_categoria")

        dt = _parse_data_lote(data_raw)
        desc = str(desc_raw).strip() if desc_raw is not None else ""
        valor = _parse_valor_lote(valor_raw)
        tipo = _parse_int_lote(tipo_raw)
        if tipo not in (1, 3):
            tipo = 3
        parcela = str(parcela_raw).strip() if parcela_raw not in (None, "") else None
        efetivado = str(efetivado_raw).strip().lower() in ("1", "true", "sim", "yes", "y")
        categoria_id = _parse_int_lote(categoria_raw)

        adicional_id = _parse_int_lote(adicional_raw)
        if adicional_id is None and adicional_raw not in (None, ""):
            chave = str(adicional_raw).strip().lower()
            adicional_id = mapa_adicional.get(chave) or mapa_adicional.get(str(adicional_raw).strip())

        row_erros = []
        if not dt:
            row_erros.append("data inválida")
        if not desc:
            row_erros.append("descrição obrigatória")
        if valor is None or valor == 0:
            row_erros.append("valor inválido")
        if row_erros:
            erros.append({"linha": idx, "erros": row_erros})
            continue

        sinal = -1 if tipo == 3 else 1
        valor_assinado = float(abs(valor) * sinal)

        # Detecção de duplicidade contra lançamentos existentes da fatura
        dup_status = "novo"
        dup_match = None
        for ex in existentes:
            ex_val = float(ex.operacoes_valor or 0)
            ex_dt = ex.operacoes_data_lancamento
            ex_tipo = int(ex.operacoes_tipo or 0)
            mesma_data = ex_dt == dt
            diff_valor = abs(ex_val - valor_assinado)
            mesmo_valor = diff_valor < 0.01
            valor_proximo = diff_valor <= 0.05
            mesmo_tipo = ex_tipo == tipo
            desc_ex = (ex.operacoes_descricao or "").strip().lower()
            desc_novo = desc.strip().lower()
            mesma_desc = desc_ex == desc_novo
            if mesma_data and mesmo_valor and mesmo_tipo and mesma_desc:
                dup_status = "duplicado"
                dup_match = ex
                break
            if mesma_data and mesmo_valor and mesmo_tipo:
                if dup_status != "duplicado":
                    dup_status = "possivel_duplicado"
                    dup_match = ex
            elif mesma_data and valor_proximo and mesmo_tipo:
                if dup_status == "novo":
                    dup_status = "possivel_duplicado"
                    dup_match = ex
            elif mesmo_valor and mesmo_tipo and abs((ex_dt - dt).days) <= 2 and dup_status == "novo":
                dup_status = "possivel_duplicado"
                dup_match = ex

        # Duplicado exato: ignorar por padrão. Possível duplicado: inserir por padrão, mas sinalizar.
        acao = "ignorar" if dup_status == "duplicado" else "inserir"
        itens.append({
            "linha": idx,
            "data": dt.isoformat(),
            "descricao": desc,
            "valor": float(abs(valor)),
            "tipo": tipo,
            "parcela": parcela,
            "adicional_id": adicional_id,
            "efetivado": 1 if efetivado else 0,
            "categoria_id": categoria_id,
            "valor_assinado": valor_assinado,
            "dup_status": dup_status,
            "dup_operacao_id": dup_match.operacoes_id if dup_match else None,
            "dup_descricao": dup_match.operacoes_descricao if dup_match else None,
            "acao": acao,
        })

    return JSONResponse({"total_lido": len(registros), "total_validos": len(itens), "erros": erros, "itens": itens[:500], "truncado": len(itens) > 500})


@router.post("/{fatura_id}/importar-lote/confirmar")
async def importar_lote_confirmar(
    fatura_id: int,
    request: Request,
    db: Session = Depends(get_db),
    sessao=Depends(require_login),
):
    fatura = db.query(FaturaCartao).filter(FaturaCartao.fatura_id == fatura_id).first()
    if not fatura:
        raise HTTPException(status_code=404, detail="Fatura não encontrada.")
    body = await request.json()
    itens = body.get("itens") if isinstance(body, dict) else body
    if not isinstance(itens, list) or not itens:
        raise HTTPException(status_code=400, detail="Nenhum item para importar.")

    inseridos = 0
    ignorados = 0
    vinculados = 0
    for item in itens:
        try:
            acao = str(item.get("acao") or "inserir").lower()
            if acao in ("ignorar", "skip"):
                ignorados += 1
                continue
            if acao in ("vincular", "link"):
                vinculados += 1
                continue

            dt = date.fromisoformat(str(item.get("data")))
            desc = str(item.get("descricao") or "").strip()
            valor = Decimal(str(item.get("valor")))
            tipo = int(item.get("tipo") or 3)
            if tipo not in (1, 3):
                tipo = 3
            if not desc or valor == 0:
                continue
            valor_final = -abs(valor) if tipo == 3 else abs(valor)
            adicional_id = item.get("adicional_id")
            adicional_id = int(adicional_id) if adicional_id not in (None, "", 0, "0") else None
            categoria_id = item.get("categoria_id")
            categoria_id = int(categoria_id) if categoria_id not in (None, "", 0, "0") else None
            parcela = item.get("parcela") or None
            efetivado = 1 if str(item.get("efetivado", 0)).lower() in ("1", "true", "sim") else 0

            op = Operacao(
                operacoes_data_lancamento=dt,
                operacoes_descricao=desc,
                operacoes_conta=fatura.conta_id,
                operacoes_valor=valor_final,
                operacoes_tipo=tipo,
                operacoes_fatura=fatura.fatura_id,
                operacoes_validacao=1,
                operacoes_efetivado=efetivado,
                operacoes_data_efetivado=datetime.now() if efetivado else None,
                operacoes_adicional_id=adicional_id,
                operacoes_categoria=categoria_id,
                operacoes_parcela=parcela,
            )
            db.add(op)
            inseridos += 1
        except Exception:
            continue

    if inseridos or vinculados:
        if inseridos and int(fatura.fechado or 0) == 1:
            fatura.fechado = 0
            log_evento(db, "UPDATE", "FATURA", fatura.fatura_id, "Fatura reaberta automaticamente por importação em lote.", sessao.get("id"))
        log_evento(db, "INSERT", "FATURA_IMPORTACAO_LOTE", fatura.fatura_id, f"Importação em lote: {inseridos} inserido(s), {vinculados} vinculado(s), {ignorados} ignorado(s)", sessao.get("id"))
    db.commit()
    recalcular_total_fatura(db, fatura.fatura_id)
    return JSONResponse({"ok": True, "inseridos": inseridos, "vinculados": vinculados, "ignorados": ignorados, "fatura_id": fatura.fatura_id})
