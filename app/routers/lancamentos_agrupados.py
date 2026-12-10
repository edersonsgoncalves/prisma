"""Rotas de lançamento agrupado (pai + detalhes/filhos).

Todas as rotas respondem JSON (consumidas pelo modal de detalhamento
no extrato). Erros de regra voltam como 400 com {"erros": [...]}.
"""
from typing import List, Optional, Union

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app import agrupamento_service as service
from app.agrupamento_service import AgrupamentoError
from app.auth import require_login
from app.database import get_db
from app.models import Operacao

router = APIRouter(prefix="/lancamentos", tags=["lancamentos"])


class ConverterIn(BaseModel):
    filhos: List[dict] = []


class CriarIn(BaseModel):
    tipo: int
    conta: int
    descricao: str = ""
    data: str
    valor: Union[str, float, int]
    efetivado: int = 0
    data_efetivado: Optional[str] = None
    categoria: Optional[int] = None
    projeto: Optional[int] = None
    adicional_id: Optional[int] = None
    filhos: List[dict] = []


class FilhoIn(BaseModel):
    tipo: int
    conta: int
    valor: Union[str, float, int]
    conta_destino: Optional[int] = None
    descricao: str = ""
    categoria: Optional[int] = None
    data: Optional[str] = None


class PaiEditarIn(BaseModel):
    descricao: Optional[str] = None
    data: Optional[str] = None
    categoria: Optional[int] = None
    projeto: Optional[int] = None
    efetivado: Optional[int] = None
    data_efetivado: Optional[str] = None


def _erro(erros: List[str], status: int = 400) -> JSONResponse:
    return JSONResponse(status_code=status, content={"erros": list(erros)})


def _pai(db: Session, pai_id: int):
    pai = db.get(Operacao, pai_id)
    if pai is None or not pai.operacoes_agrupado:
        return None
    return pai


def _filho(db: Session, filho_id: int) -> Optional[Operacao]:
    """Resolve o filho primário (aceita também o id da perna-par)."""
    op = db.get(Operacao, filho_id)
    if op is None:
        return None
    return service.filho_primario_de(db, op)


@router.post("/agrupado/criar")
async def criar_agrupado(
    payload: CriarIn,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    try:
        pai = service.criar_agrupado(
            db,
            tipo=payload.tipo,
            conta=payload.conta,
            descricao=payload.descricao,
            data=payload.data,
            valor=payload.valor,
            efetivado=payload.efetivado,
            data_efetivado=payload.data_efetivado,
            categoria=payload.categoria,
            projeto=payload.projeto,
            adicional_id=payload.adicional_id,
            filhos=payload.filhos,
            usuario_id=sessao.get("id"),
        )
    except AgrupamentoError as e:
        return _erro(e.erros)
    return {"sucesso": True, "id": int(pai.operacoes_id)}


@router.post("/agrupado/converter/{op_id}")
async def converter_em_agrupado(
    op_id: int,
    payload: ConverterIn,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    op = db.get(Operacao, op_id)
    if op is None:
        return _erro(["Lançamento não encontrado."], status=404)
    try:
        service.converter_em_agrupado(
            db, op, filhos=payload.filhos, usuario_id=sessao.get("id")
        )
    except AgrupamentoError as e:
        return _erro(e.erros)
    return {"sucesso": True, "id": int(op.operacoes_id)}


@router.get("/agrupado/{pai_id}")
async def detalhar_agrupado(
    pai_id: int,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    pai = _pai(db, pai_id)
    if pai is None:
        return _erro(["Lançamento agrupado não encontrado."], status=404)
    return service.detalhar_agrupado(db, pai)


@router.post("/agrupado/{pai_id}/filho")
async def adicionar_filho(
    pai_id: int,
    payload: FilhoIn,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    pai = _pai(db, pai_id)
    if pai is None:
        return _erro(["Lançamento agrupado não encontrado."], status=404)
    try:
        service.adicionar_filho(
            db, pai, payload.model_dump(), usuario_id=sessao.get("id")
        )
    except AgrupamentoError as e:
        return _erro(e.erros)
    return {"sucesso": True, **service.detalhar_agrupado(db, pai)}


@router.post("/agrupado/filho/{filho_id}")
async def editar_filho(
    filho_id: int,
    payload: FilhoIn,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    filho = _filho(db, filho_id)
    if filho is None:
        return _erro(["Lançamento detalhado não encontrado."], status=404)
    try:
        service.editar_filho(
            db, filho, payload.model_dump(), usuario_id=sessao.get("id")
        )
    except AgrupamentoError as e:
        return _erro(e.erros)
    pai = db.get(Operacao, filho.operacoes_pai_id)
    return {"sucesso": True, **service.detalhar_agrupado(db, pai)}


@router.post("/agrupado/filho/{filho_id}/remover")
async def remover_filho(
    filho_id: int,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    filho = _filho(db, filho_id)
    if filho is None:
        return _erro(["Lançamento detalhado não encontrado."], status=404)
    try:
        service.remover_filho(db, filho, usuario_id=sessao.get("id"))
    except AgrupamentoError as e:
        return _erro(e.erros)
    pai = db.get(Operacao, filho.operacoes_pai_id)
    return {"sucesso": True, **service.detalhar_agrupado(db, pai)}


@router.post("/agrupado/filho/{filho_id}/desvincular")
async def desvincular_filho(
    filho_id: int,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    filho = _filho(db, filho_id)
    if filho is None:
        return _erro(["Lançamento detalhado não encontrado."], status=404)
    try:
        res = service.desvincular_filho(db, filho, usuario_id=sessao.get("id"))
    except AgrupamentoError as e:
        return _erro(e.erros)
    if res.get("dissolvido"):
        return {"sucesso": True, "dissolvido": True, "pai_id": res["pai_id"]}
    pai = db.get(Operacao, res["pai_id"])
    return {"sucesso": True, "dissolvido": False, **service.detalhar_agrupado(db, pai)}


@router.post("/agrupado/{pai_id}/editar")
async def editar_pai(
    pai_id: int,
    payload: PaiEditarIn,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    pai = _pai(db, pai_id)
    if pai is None:
        return _erro(["Lançamento agrupado não encontrado."], status=404)
    service.editar_pai(
        db,
        pai,
        descricao=payload.descricao,
        data=payload.data,
        categoria=payload.categoria,
        projeto=payload.projeto,
        efetivado=payload.efetivado,
        data_efetivado=payload.data_efetivado,
        usuario_id=sessao.get("id"),
    )
    return {"sucesso": True, **service.detalhar_agrupado(db, pai)}


class AgruparExistentesIn(BaseModel):
    pai_id: int
    filho_ids: List[int] = []


@router.post("/agrupado/agrupar-existentes")
async def agrupar_existentes(
    payload: AgruparExistentesIn,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    pai = db.get(Operacao, payload.pai_id)
    if pai is None:
        return _erro(["Lançamento de destino não encontrado."], status=404)
    filhos = []
    for fid in payload.filho_ids:
        op = db.get(Operacao, int(fid))
        if op is None:
            return _erro([f"Lançamento #{fid} não encontrado."], status=404)
        filhos.append(op)
    try:
        service.agrupar_lancamentos_existentes(
            db, pai, filhos, usuario_id=sessao.get("id")
        )
    except AgrupamentoError as e:
        return _erro(e.erros)
    return {"sucesso": True, "id": int(pai.operacoes_id)}


@router.post("/agrupado/{pai_id}/excluir")
async def excluir_agrupado(
    pai_id: int,
    db: Session = Depends(get_db),
    sessao: dict = Depends(require_login),
):
    pai = _pai(db, pai_id)
    if pai is None:
        return _erro(["Lançamento agrupado não encontrado."], status=404)
    service.excluir_agrupado(db, pai, usuario_id=sessao.get("id"))
    return {"sucesso": True}
