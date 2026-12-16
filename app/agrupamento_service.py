"""Serviço de lançamento agrupado (pai + detalhes/filhos).

Modelo de saldo (decisão do plano):
- o pai entra em todas as somas (é a linha do banco/OFX);
- a perna de filho na conta do pai é coberta pelo pai -> `sem_saldo=1`
  (excluída de somas e de listagens de raiz);
- pernas em outras contas somam normalmente;
- pai transferência guarda só a perna de origem (sem par): o destino é
  definido pelos filhos, evitando dupla contagem na conta de destino.

Observações:
- filho de transferência cria par completo; a perna na conta do pai é a
  "primária" (recebe `operacoes_pai_id`), a outra perna fica como par
  normal (aparece no extrato e soma no saldo da conta de destino).
- `grupo_id` do filho é próprio (None): não herda do pai para não entrar
  em séries/parcelamentos existentes.
"""
from datetime import date, datetime
from decimal import Decimal
from typing import List, Optional, Set, Tuple, Union

from sqlalchemy.orm import Session

from app.agrupamento_rules import (
    TIPO_PAGAMENTO_FATURA,
    TIPO_RECEITA,
    TIPO_TRANSFERENCIA,
    FilhoDetalhe,
    parse_valor,
    soma_filhos,
    suporta_agrupamento,
    validar_composicao,
    valor_pai_assinado,
)
from app.models import ContaBancaria, Operacao
from app.routers.lancamentos_utils import (
    get_or_create_fatura,
    log_evento,
    recalcular_total_fatura,
)


class AgrupamentoError(ValueError):
    """Erro de validação de lançamento agrupado (lista de mensagens)."""

    def __init__(self, erros: List[str]):
        self.erros = list(erros)
        super().__init__(" ".join(self.erros))


def sem_saldo_de(conta, conta_pai) -> int:
    """1 quando a perna está na conta do pai (coberta pelo pai; não soma)."""
    if conta is None or conta_pai is None:
        return 0
    try:
        return 1 if int(conta) == int(conta_pai) else 0
    except (TypeError, ValueError):
        return 0


def filho_primario_de(db: Session, op: Optional[Operacao]) -> Optional[Operacao]:
    """Filho primário de um lançamento (ele mesmo, o par, ou None)."""
    if op is None:
        return None
    if op.operacoes_pai_id:
        return op
    if op.operacoes_transf_rel:
        par = db.get(Operacao, op.operacoes_transf_rel)
        if par is not None and par.operacoes_pai_id:
            return par
    return None


def contexto_agrupamento(
    db: Session, op: Optional[Operacao]
) -> Tuple[Optional[Operacao], Optional[Operacao]]:
    """(pai, filho_primario).

    - (op, None): op é o pai agrupado;
    - (pai, filho): op é filho ou par de filho;
    - (None, None): op não participa de agrupamento.
    """
    if op is None:
        return None, None
    if op.operacoes_agrupado:
        return op, None
    filho = filho_primario_de(db, op)
    if filho is None:
        return None, None
    pai = db.get(Operacao, filho.operacoes_pai_id)
    if pai is None:
        return None, None
    return pai, filho


def _como_data(valor) -> Optional[date]:
    if valor is None or valor == "":
        return None
    if isinstance(valor, date):
        return valor
    try:
        return date.fromisoformat(str(valor))
    except ValueError:
        return None


def _como_datetime_efetivado(efetivado, data_efetivado) -> Optional[datetime]:
    if not efetivado:
        return None
    if data_efetivado:
        if isinstance(data_efetivado, datetime):
            return data_efetivado
        try:
            return datetime.fromisoformat(str(data_efetivado))
        except ValueError:
            return datetime.now()
    return datetime.now()


def _fatura_da_conta(db: Session, conta_id, data_lancamento) -> Optional[int]:
    """Vincula à fatura quando a conta é cartão (igual à criação normal)."""
    if conta_id is None or data_lancamento is None:
        return None
    conta = db.get(ContaBancaria, int(conta_id))
    if conta is not None and int(conta.tipo_conta or 0) == 4:
        return get_or_create_fatura(db, int(conta_id), data_lancamento)
    return None


def _criar_filho(
    db: Session,
    pai: Operacao,
    f: FilhoDetalhe,
    faturas: Set[int],
) -> List[Operacao]:
    conta_pai = int(pai.operacoes_conta)
    dt = f.data or pai.operacoes_data_lancamento
    efetivado = int(pai.operacoes_efetivado or 0)
    dt_ef = pai.operacoes_data_efetivado
    valor = abs(parse_valor(f.valor) or Decimal("0"))
    descricao = f.descricao or pai.operacoes_descricao or ""
    ops: List[Operacao] = []

    if int(f.tipo) == TIPO_TRANSFERENCIA:
        origem, destino = int(f.conta), int(f.conta_destino)
        # Perna primária = perna na conta do pai (coberta pelo pai).
        if origem == conta_pai:
            primaria_conta, par_conta, sinal = origem, destino, -1
        else:
            primaria_conta, par_conta, sinal = destino, origem, 1

        primaria = Operacao(
            operacoes_data_lancamento=dt,
            operacoes_descricao=descricao,
            operacoes_conta=primaria_conta,
            operacoes_valor=valor * sinal,
            operacoes_tipo=TIPO_TRANSFERENCIA,
            operacoes_categoria=f.categoria,
            operacoes_efetivado=efetivado,
            operacoes_data_efetivado=dt_ef,
            operacoes_validacao=1,
            operacoes_pai_id=pai.operacoes_id,
            operacoes_sem_saldo=sem_saldo_de(primaria_conta, conta_pai),
        )
        par = Operacao(
            operacoes_data_lancamento=dt,
            operacoes_descricao=descricao,
            operacoes_conta=par_conta,
            operacoes_valor=valor * sinal * -1,
            operacoes_tipo=TIPO_TRANSFERENCIA,
            operacoes_categoria=f.categoria,
            operacoes_efetivado=efetivado,
            operacoes_data_efetivado=dt_ef,
            operacoes_validacao=1,
            operacoes_sem_saldo=sem_saldo_de(par_conta, conta_pai),
        )
        db.add(primaria)
        db.add(par)
        db.flush()
        primaria.operacoes_transf_rel = par.operacoes_id
        par.operacoes_transf_rel = primaria.operacoes_id
        ops = [primaria, par]
    else:
        sinal = -1 if int(f.tipo) == 3 else 1
        op = Operacao(
            operacoes_data_lancamento=dt,
            operacoes_descricao=descricao,
            operacoes_conta=int(f.conta),
            operacoes_valor=valor * sinal,
            operacoes_tipo=int(f.tipo),
            operacoes_categoria=f.categoria,
            operacoes_efetivado=efetivado,
            operacoes_data_efetivado=dt_ef,
            operacoes_validacao=1,
            operacoes_pai_id=pai.operacoes_id,
            operacoes_sem_saldo=sem_saldo_de(f.conta, conta_pai),
        )
        db.add(op)
        ops = [op]

    for o in ops:
        fid = _fatura_da_conta(db, o.operacoes_conta, dt)
        if fid:
            o.operacoes_fatura = fid
            faturas.add(fid)

    return ops


def _validar(db: Session, tipo, conta, filhos: List[FilhoDetalhe], valor_pai=None) -> None:
    """Valida composição + existência das contas; lança AgrupamentoError."""
    erros: List[str] = []
    try:
        tipo_i = int(tipo)
        conta_i = int(conta) if conta else None
    except (TypeError, ValueError):
        raise AgrupamentoError(["Informe tipo e conta do lançamento principal."])

    if suporta_agrupamento(tipo_i):
        ids = {conta_i} if conta_i else set()
        for f in filhos:
            if f.conta:
                ids.add(int(f.conta))
            if f.conta_destino:
                ids.add(int(f.conta_destino))
        if ids:
            existentes = {
                c.conta_id
                for c in db.query(ContaBancaria)
                .filter(ContaBancaria.conta_id.in_(ids))
                .all()
            }
            faltantes = sorted(ids - existentes)
            if faltantes:
                erros.append(
                    "Conta(s) inexistente(s): " + ", ".join(str(i) for i in faltantes) + "."
                )

    erros.extend(validar_composicao(tipo_i, conta_i, filhos, valor_pai=valor_pai))
    if erros:
        raise AgrupamentoError(erros)


def criar_agrupado(
    db: Session,
    *,
    tipo,
    conta,
    descricao: str,
    data,
    valor,
    efetivado: int = 0,
    data_efetivado=None,
    categoria=None,
    projeto=None,
    adicional_id=None,
    filhos: Optional[List[Union[dict, FilhoDetalhe]]] = None,
    usuario_id=None,
) -> Operacao:
    """Cria o lançamento pai + filhos em uma única transação."""
    tipo_i = int(tipo)
    filhos_d = [
        f if isinstance(f, FilhoDetalhe) else FilhoDetalhe.de_dict(f)
        for f in (filhos or [])
    ]
    valor_pai = parse_valor(valor)
    _validar(db, tipo_i, conta, filhos_d, valor_pai=valor_pai)

    dt = _como_data(data)
    if dt is None:
        raise AgrupamentoError(["Informe a data do lançamento."])

    soma = soma_filhos(filhos_d)
    pai = Operacao(
        operacoes_data_lancamento=dt,
        operacoes_descricao=descricao,
        operacoes_conta=int(conta),
        operacoes_valor=valor_pai_assinado(tipo_i, soma),
        operacoes_tipo=tipo_i,
        operacoes_categoria=int(categoria) if categoria else None,
        operacoes_efetivado=int(efetivado or 0),
        operacoes_data_efetivado=_como_datetime_efetivado(efetivado, data_efetivado),
        operacoes_validacao=1,
        operacoes_agrupado=1,
        operacoes_projeto=int(projeto) if projeto else None,
        operacoes_adicional_id=int(adicional_id) if adicional_id else None,
    )
    # Conta cartão: o pai precisa estar vinculado à fatura, senão as pernas
    # cobertas (sem_saldo=1) ficariam fora das somas e a fatura perderia valor.
    faturas: Set[int] = set()
    fatura_pai = _fatura_da_conta(db, conta, dt)
    if fatura_pai:
        pai.operacoes_fatura = fatura_pai
        faturas.add(fatura_pai)

    db.add(pai)
    db.flush()

    for f in filhos_d:
        _criar_filho(db, pai, f, faturas)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)

    log_evento(
        db,
        "INSERT",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Lançamento agrupado '{descricao}' com {len(filhos_d)} detalhe(s)",
        usuario_id,
    )
    db.commit()
    return pai


def converter_em_agrupado(
    db: Session,
    op: Operacao,
    filhos: Optional[List[Union[dict, FilhoDetalhe]]] = None,
    usuario_id=None,
) -> Operacao:
    """Transforma um lançamento existente em pai de um agrupado.

    O valor do pai passa a ser a soma dos filhos (o valor original pode
    mudar). Se o lançamento for uma transferência com par, a perna de
    destino é removida — os detalhes passam a definir os destinos.
    """
    # Canonicaliza o par para o lado "pai" correto:
    # - transferência: pai = perna de saída (negativa/origem)
    # - pagamento de fatura: pai = perna de entrada no cartão/fatura (positiva),
    #   pois o destino fixo é o cartão/fatura e as origens variam.
    if op.operacoes_transf_rel:
        par = db.get(Operacao, op.operacoes_transf_rel)
        if par is not None:
            tipo_i0 = int(op.operacoes_tipo or 0)
            if tipo_i0 == TIPO_TRANSFERENCIA and (op.operacoes_valor or 0) > 0:
                op = par
            elif tipo_i0 == TIPO_PAGAMENTO_FATURA and (op.operacoes_valor or 0) < 0:
                op = par

    if op.operacoes_agrupado:
        raise AgrupamentoError(["Este lançamento já é um agrupado."])
    if op.operacoes_pai_id:
        raise AgrupamentoError(
            ["Este lançamento já é detalhe de outro lançamento."]
        )

    tipo_i = int(op.operacoes_tipo or 0)
    if not suporta_agrupamento(tipo_i):
        raise AgrupamentoError(
            [f"Tipo de lançamento '{tipo_i}' não suporta agrupamento."]
        )

    filhos_d = [
        f if isinstance(f, FilhoDetalhe) else FilhoDetalhe.de_dict(f)
        for f in (filhos or [])
    ]
    # Valida composição; o valor do pai será a soma dos filhos.
    _validar(db, tipo_i, op.operacoes_conta, filhos_d, valor_pai=None)

    faturas: Set[int] = set()

    from app.routers.lancamentos import _desvincular_pending_confirmado

    # Transferência com par: remove a perna de destino (os detalhes definem
    # os destinos) para não contar o movimento duas vezes.
    if op.operacoes_transf_rel:
        par = db.get(Operacao, op.operacoes_transf_rel)
        if par is not None:
            if par.operacoes_fatura:
                faturas.add(par.operacoes_fatura)
            _desvincular_pending_confirmado(db, [par.operacoes_id])
            db.delete(par)
        op.operacoes_transf_rel = None

    op.operacoes_agrupado = 1
    # Conta cartão: garante vínculo do pai com a fatura (as pernas cobertas
    # ficam fora das somas, então quem representa o valor é o pai).
    if not op.operacoes_fatura:
        fatura_pai = _fatura_da_conta(
            db, op.operacoes_conta, op.operacoes_data_lancamento
        )
        if fatura_pai:
            op.operacoes_fatura = fatura_pai
    if op.operacoes_fatura:
        faturas.add(op.operacoes_fatura)
    db.add(op)
    db.flush()

    for f in filhos_d:
        _criar_filho(db, op, f, faturas)

    # Valor do pai = soma dos filhos (pode diferir do valor original).
    recalcular_pai(db, op)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)

    log_evento(
        db,
        "UPDATE",
        "AGRUPAMENTO",
        op.operacoes_id,
        f"Lançamento '{op.operacoes_descricao}' detalhado com {len(filhos_d)} detalhe(s)",
        usuario_id,
    )
    db.commit()
    return op


def recalcular_pai(db: Session, pai: Operacao) -> Decimal:
    """Valor do pai = soma dos filhos (regra de negócio)."""
    # Flush para garantir que adições/exclusões pendentes entrem na soma
    # (a sessão pode ter autoflush desabilitado).
    db.flush()
    filhos = (
        db.query(Operacao)
        .filter(
            Operacao.operacoes_pai_id == pai.operacoes_id,
            Operacao.operacoes_validacao == 1,
        )
        .all()
    )
    soma = sum((abs(o.operacoes_valor or 0) for o in filhos), Decimal("0"))
    pai.operacoes_valor = valor_pai_assinado(int(pai.operacoes_tipo or 0), soma)
    db.add(pai)
    return soma


def _filhos_de(db: Session, pai: Operacao) -> List[Operacao]:
    return (
        db.query(Operacao)
        .filter(
            Operacao.operacoes_pai_id == pai.operacoes_id,
            Operacao.operacoes_validacao == 1,
        )
        .order_by(Operacao.operacoes_id)
        .all()
    )


def detalhes_por_pai(db: Session, pai_ids) -> dict:
    """Mapa `{pai_id: [filho, ...]}` para renderizar a linha expansível.

    Carrega conta e par (destino das transferências) em lote, evitando
    N+1 no extrato.
    """
    ids = [int(i) for i in (pai_ids or []) if i]
    if not ids:
        return {}

    from sqlalchemy.orm import joinedload

    filhos = (
        db.query(Operacao)
        .options(
            joinedload(Operacao.conta),
            joinedload(Operacao.transf_rel_obj).joinedload(Operacao.conta),
        )
        .filter(
            Operacao.operacoes_pai_id.in_(ids),
            Operacao.operacoes_validacao == 1,
        )
        .order_by(Operacao.operacoes_id)
        .all()
    )

    mapa: dict = {i: [] for i in ids}
    for f in filhos:
        mapa.setdefault(f.operacoes_pai_id, []).append(f)
    return mapa


def detalhar_agrupado(db: Session, pai: Operacao) -> dict:
    """Serializa pai + filhos para a UI (linha expansível / modal)."""
    itens = []
    for f in _filhos_de(db, pai):
        item = {
            "id": int(f.operacoes_id),
            "tipo": int(f.operacoes_tipo or 0),
            "conta": int(f.operacoes_conta) if f.operacoes_conta is not None else None,
            "valor": float(abs(f.operacoes_valor or 0)),
            "descricao": f.operacoes_descricao or "",
            "categoria": int(f.operacoes_categoria)
            if f.operacoes_categoria is not None
            else None,
            "data": f.operacoes_data_lancamento.isoformat()
            if f.operacoes_data_lancamento
            else None,
            "efetivado": int(f.operacoes_efetivado or 0),
            "sem_saldo": int(f.operacoes_sem_saldo or 0),
            "conta_destino": None,
            "par_id": None,
        }
        if f.operacoes_transf_rel:
            par = db.get(Operacao, f.operacoes_transf_rel)
            if par is not None:
                item["conta_destino"] = (
                    int(par.operacoes_conta) if par.operacoes_conta is not None else None
                )
                item["par_id"] = int(par.operacoes_id)
        itens.append(item)

    soma = sum(Decimal(str(i["valor"])) for i in itens)
    return {
        "pai": {
            "id": int(pai.operacoes_id),
            "tipo": int(pai.operacoes_tipo or 0),
            "conta": int(pai.operacoes_conta)
            if pai.operacoes_conta is not None
            else None,
            "valor": float(pai.operacoes_valor or 0),
            "descricao": pai.operacoes_descricao or "",
            "categoria": int(pai.operacoes_categoria)
            if pai.operacoes_categoria is not None
            else None,
            "data": pai.operacoes_data_lancamento.isoformat()
            if pai.operacoes_data_lancamento
            else None,
            "efetivado": int(pai.operacoes_efetivado or 0),
        },
        "filhos": itens,
        "soma": float(soma),
    }


def adicionar_filho(
    db: Session, pai: Operacao, dados: Union[dict, FilhoDetalhe], usuario_id=None
) -> Operacao:
    """Adiciona um detalhe ao pai e recalcula o valor do pai."""
    f = dados if isinstance(dados, FilhoDetalhe) else FilhoDetalhe.de_dict(dados)
    _validar(db, pai.operacoes_tipo, pai.operacoes_conta, [f], valor_pai=None)

    faturas: Set[int] = set()
    ops = _criar_filho(db, pai, f, faturas)
    recalcular_pai(db, pai)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)

    log_evento(
        db,
        "INSERT",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Detalhe adicionado ao lançamento agrupado '{pai.operacoes_descricao}'",
        usuario_id,
    )
    db.commit()
    return ops[0]


def editar_filho(
    db: Session,
    filho: Operacao,
    dados: Union[dict, FilhoDetalhe],
    usuario_id=None,
) -> Operacao:
    """Edita um detalhe (e o par, quando transferência) e recalcula o pai."""
    pai = db.get(Operacao, filho.operacoes_pai_id)
    if pai is None:
        raise AgrupamentoError(["Lançamento detalhado não encontrado."])

    f = dados if isinstance(dados, FilhoDetalhe) else FilhoDetalhe.de_dict(dados)
    _validar(db, pai.operacoes_tipo, pai.operacoes_conta, [f], valor_pai=None)

    valor = abs(parse_valor(f.valor) or Decimal("0"))
    dt = _como_data(f.data) or filho.operacoes_data_lancamento
    faturas: Set[int] = set()

    if filho.operacoes_fatura:
        faturas.add(filho.operacoes_fatura)

    if int(f.tipo) == TIPO_TRANSFERENCIA and filho.operacoes_transf_rel:
        par = db.get(Operacao, filho.operacoes_transf_rel)
        if par is None:
            raise AgrupamentoError(["Par da transferência detalhada não encontrado."])
        origem, destino = int(f.conta), int(f.conta_destino)
        conta_pai = int(pai.operacoes_conta)
        if origem == conta_pai:
            filho.operacoes_conta, par.operacoes_conta = origem, destino
            filho.operacoes_valor, par.operacoes_valor = -valor, valor
        else:
            filho.operacoes_conta, par.operacoes_conta = destino, origem
            filho.operacoes_valor, par.operacoes_valor = valor, -valor
        if par.operacoes_fatura:
            faturas.add(par.operacoes_fatura)
    else:
        sinal = -1 if int(f.tipo) == 3 else 1
        filho.operacoes_conta = int(f.conta)
        filho.operacoes_valor = valor * sinal

    filho.operacoes_tipo = int(f.tipo)
    filho.operacoes_descricao = f.descricao or filho.operacoes_descricao
    filho.operacoes_categoria = f.categoria
    filho.operacoes_data_lancamento = dt
    filho.operacoes_sem_saldo = sem_saldo_de(filho.operacoes_conta, pai.operacoes_conta)
    if filho.operacoes_transf_rel:
        par = db.get(Operacao, filho.operacoes_transf_rel)
        if par is not None:
            par.operacoes_sem_saldo = sem_saldo_de(
                par.operacoes_conta, pai.operacoes_conta
            )

    # Fatura: recomputa vínculo das pernas (cartão <-> não cartão)
    for o in (filho, db.get(Operacao, filho.operacoes_transf_rel) if filho.operacoes_transf_rel else None):
        if o is None:
            continue
        fid = _fatura_da_conta(db, o.operacoes_conta, o.operacoes_data_lancamento)
        if fid != o.operacoes_fatura:
            if o.operacoes_fatura:
                faturas.add(o.operacoes_fatura)
            o.operacoes_fatura = fid
            if fid:
                faturas.add(fid)

    recalcular_pai(db, pai)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)

    log_evento(
        db,
        "UPDATE",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Detalhe #{filho.operacoes_id} editado no lançamento agrupado",
        usuario_id,
    )
    db.commit()
    return filho


def _promover_filho_a_independente(filho: Operacao) -> None:
    """Destaca um filho do agrupamento, tornando-o lançamento normal."""
    filho.operacoes_pai_id = None
    # Perna coberta (sem_saldo=1) passa a ser lançamento real/visível.
    filho.operacoes_sem_saldo = 0


def remover_filho(db: Session, filho: Operacao, usuario_id=None) -> Operacao:
    """Remove um detalhe (e o par) e recalcula o pai."""
    pai = db.get(Operacao, filho.operacoes_pai_id)
    if pai is None:
        raise AgrupamentoError(["Lançamento detalhado não encontrado."])

    irmaos = [o for o in _filhos_de(db, pai) if o.operacoes_id != filho.operacoes_id]
    if not irmaos:
        raise AgrupamentoError(
            [
                "Não é possível remover o último detalhe. "
                "Exclua o lançamento principal para remover o agrupamento."
            ]
        )

    faturas: Set[int] = set()
    ids_del = [int(filho.operacoes_id)]
    if filho.operacoes_fatura:
        faturas.add(filho.operacoes_fatura)
    if filho.operacoes_transf_rel:
        par = db.get(Operacao, filho.operacoes_transf_rel)
        if par is not None:
            ids_del.append(int(par.operacoes_id))
            if par.operacoes_fatura:
                faturas.add(par.operacoes_fatura)

    # Desvincula pendências confirmadas antes de excluir
    from app.routers.lancamentos import _desvincular_pending_confirmado

    _desvincular_pending_confirmado(db, ids_del)

    if filho.operacoes_transf_rel:
        par = db.get(Operacao, filho.operacoes_transf_rel)
        if par is not None:
            db.delete(par)
    db.delete(filho)
    recalcular_pai(db, pai)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)

    log_evento(
        db,
        "DELETE",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Detalhe #{filho.operacoes_id} removido do lançamento agrupado",
        usuario_id,
    )
    db.commit()
    return pai


def desvincular_filho(db: Session, filho: Operacao, usuario_id=None) -> dict:
    """Destaca um filho do agrupamento (vira lançamento independente).

    Não apaga o lançamento. Recalcula o pai; se restar apenas 1 filho,
    dissolve o agrupamento (o pai-espelho é removido e o filho restante
    vira lançamento normal), conforme regra de negócio.
    """
    pai = db.get(Operacao, filho.operacoes_pai_id)
    if pai is None:
        raise AgrupamentoError(["Lançamento detalhado não encontrado."])

    irmaos = [o for o in _filhos_de(db, pai) if o.operacoes_id != filho.operacoes_id]
    pai_id = int(pai.operacoes_id)

    # destaca o filho solicitado
    _promover_filho_a_independente(filho)
    db.add(filho)
    db.flush()

    if not irmaos:
        # Era o único: remove o pai-espelho e deixa o filho como lançamento real.
        from app.routers.lancamentos import _desvincular_pending_confirmado

        _desvincular_pending_confirmado(db, [pai_id])
        faturas = {pai.operacoes_fatura} if pai.operacoes_fatura else set()
        db.delete(pai)
        db.commit()
        for fid in faturas:
            if fid:
                recalcular_total_fatura(db, fid)
        log_evento(
            db, "UPDATE", "AGRUPAMENTO", pai_id,
            f"Agrupamento desfeito ao desvincular o único detalhe #{filho.operacoes_id}",
            usuario_id,
        )
        db.commit()
        return {"dissolvido": True, "pai_id": pai_id, "filho_id": int(filho.operacoes_id)}

    if len(irmaos) == 1:
        # Vai sobrar 1: dissolve o agrupamento inteiro (o restante também vira normal).
        restante = irmaos[0]
        _promover_filho_a_independente(restante)
        db.add(restante)
        from app.routers.lancamentos import _desvincular_pending_confirmado

        faturas = {pai.operacoes_fatura} if pai.operacoes_fatura else set()
        _desvincular_pending_confirmado(db, [pai_id])
        desc = pai.operacoes_descricao
        db.delete(pai)
        db.commit()
        for fid in faturas:
            if fid:
                recalcular_total_fatura(db, fid)
        log_evento(
            db, "UPDATE", "AGRUPAMENTO", pai_id,
            f"Agrupamento '{desc}' desfeito (restou 1 transação após desvincular)",
            usuario_id,
        )
        db.commit()
        return {
            "dissolvido": True,
            "pai_id": pai_id,
            "filho_id": int(filho.operacoes_id),
            "restante_id": int(restante.operacoes_id),
        }

    # Ainda há 2+ irmãos: recalcula o pai e mantém agrupamento.
    recalcular_pai(db, pai)
    db.commit()
    log_evento(
        db, "UPDATE", "AGRUPAMENTO", pai_id,
        f"Detalhe #{filho.operacoes_id} desvinculado do lançamento agrupado",
        usuario_id,
    )
    db.commit()
    return {"dissolvido": False, "pai_id": pai_id, "filho_id": int(filho.operacoes_id)}


def editar_pai(
    db: Session,
    pai: Operacao,
    *,
    descricao=None,
    data=None,
    categoria=None,
    projeto=None,
    efetivado=None,
    data_efetivado=None,
    usuario_id=None,
) -> Operacao:
    """Edita metadados do pai (valor/conta são travados: valor vem dos filhos).

    Mudança de status (efetivado) aplica em cascata aos detalhes.
    """
    if descricao is not None:
        pai.operacoes_descricao = descricao
    dt = _como_data(data)
    if dt is not None:
        pai.operacoes_data_lancamento = dt
    if categoria is not None:
        pai.operacoes_categoria = int(categoria) if str(categoria) not in ("", "-1") else None
    if projeto is not None:
        pai.operacoes_projeto = int(projeto) if str(projeto) not in ("", "-1") else None
    if efetivado is not None:
        novo = 1 if int(efetivado) else 0
        if novo != int(pai.operacoes_efetivado or 0):
            pai.operacoes_efetivado = novo
            dt_ef = _como_datetime_efetivado(novo, data_efetivado)
            pai.operacoes_data_efetivado = dt_ef
            for f in _filhos_de(db, pai):
                f.operacoes_efetivado = novo
                f.operacoes_data_efetivado = dt_ef
                db.add(f)
                if f.operacoes_transf_rel:
                    par = db.get(Operacao, f.operacoes_transf_rel)
                    if par is not None:
                        par.operacoes_efetivado = novo
                        par.operacoes_data_efetivado = dt_ef
                        db.add(par)
    db.add(pai)
    db.commit()

    log_evento(
        db,
        "UPDATE",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Lançamento agrupado '{pai.operacoes_descricao}' editado",
        usuario_id,
    )
    db.commit()
    return pai


def excluir_agrupado(db: Session, pai: Operacao, usuario_id=None) -> Set[int]:
    """Exclui o pai e todos os detalhes (e pares). Retorna faturas a recalcular."""
    from app.routers.lancamentos import _desvincular_pending_confirmado

    faturas: Set[int] = set()
    filhos = _filhos_de(db, pai)
    ids_del: List[int] = [int(pai.operacoes_id)]

    for f in filhos:
        ids_del.append(int(f.operacoes_id))
        if f.operacoes_fatura:
            faturas.add(f.operacoes_fatura)
        if f.operacoes_transf_rel:
            par = db.get(Operacao, f.operacoes_transf_rel)
            if par is not None:
                ids_del.append(int(par.operacoes_id))
                if par.operacoes_fatura:
                    faturas.add(par.operacoes_fatura)
                db.delete(par)
        db.delete(f)

    if pai.operacoes_fatura:
        faturas.add(pai.operacoes_fatura)

    _desvincular_pending_confirmado(db, ids_del)
    log_evento(
        db,
        "DELETE",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Lançamento agrupado '{pai.operacoes_descricao}' excluído com {len(filhos)} detalhe(s)",
        usuario_id,
    )
    db.delete(pai)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)
    return faturas


def agrupar_lancamentos_existentes(
    db: Session,
    pai: Operacao,
    filhos_ops: List[Operacao],
    usuario_id=None,
) -> Operacao:
    """Agrupa lançamentos existentes sob um pai (o pai vira espelho/soma).

    Usado na conciliação (ex.: vários pagamentos OFX vinculados ao mesmo item).
    - O pai deve ser um lançamento simples (não agrupado, não filho).
    - Os filhos viram detalhes do pai; sem_saldo é calculado pela conta do pai.
    - Valor do pai passa a ser a soma dos filhos (automático).
    """
    if pai.operacoes_agrupado:
        raise AgrupamentoError(["O lançamento de destino já é um agrupado."])
    if pai.operacoes_pai_id:
        raise AgrupamentoError(["O lançamento de destino já é detalhe de outro agrupado."])
    if not filhos_ops:
        raise AgrupamentoError(["Selecione ao menos um lançamento para agrupar."])

    tipo_pai = int(pai.operacoes_tipo or 0)
    if not suporta_agrupamento(tipo_pai):
        raise AgrupamentoError([f"Tipo de lançamento '{tipo_pai}' não suporta agrupamento."])

    vistos = set()
    for f in filhos_ops:
        fid = int(f.operacoes_id)
        if fid == int(pai.operacoes_id):
            raise AgrupamentoError(["O lançamento de destino não pode ser também um detalhe."])
        if fid in vistos:
            continue
        vistos.add(fid)
        if f.operacoes_agrupado:
            raise AgrupamentoError([f"Lançamento #{fid} já é um agrupado."])
        if f.operacoes_pai_id:
            raise AgrupamentoError([f"Lançamento #{fid} já pertence a um agrupado."])

    conta_pai = pai.operacoes_conta
    pai.operacoes_agrupado = 1
    db.add(pai)
    db.flush()

    faturas: Set[int] = set()
    if pai.operacoes_fatura:
        faturas.add(pai.operacoes_fatura)

    for f in filhos_ops:
        f.operacoes_pai_id = pai.operacoes_id
        f.operacoes_sem_saldo = sem_saldo_de(f.operacoes_conta, conta_pai)
        if not f.operacoes_grupo_id:
            f.operacoes_grupo_id = _novo_grupo()
        # se o pai está numa fatura de cartão e o filho coberto não está, vincula
        if pai.operacoes_fatura and not f.operacoes_fatura and f.operacoes_sem_saldo == 1:
            f.operacoes_fatura = pai.operacoes_fatura
        if f.operacoes_fatura:
            faturas.add(f.operacoes_fatura)
        db.add(f)

    recalcular_pai(db, pai)
    db.commit()

    for fid in faturas:
        recalcular_total_fatura(db, fid)

    log_evento(
        db,
        "UPDATE",
        "AGRUPAMENTO",
        pai.operacoes_id,
        f"Lançamentos agrupados ao item '{pai.operacoes_descricao}' ({len(filhos_ops)} detalhe(s))",
        usuario_id,
    )
    db.commit()
    return pai


def excluir_com_agrupamento(
    db: Session, op: Operacao, usuario_id=None
) -> bool:
    """Exclusão genérica (kebab/bulk) que respeita o agrupamento.

    - pai agrupado: exclui o grupo inteiro;
    - filho ou par de filho: remove o detalhe e recalcula o pai
      (bloqueado se for o último detalhe -> AgrupamentoError).

    Retorna True quando tratou como agrupamento (chamador deve retornar).
    """
    pai, filho = contexto_agrupamento(db, op)
    if pai is None:
        return False
    if filho is None:
        excluir_agrupado(db, pai, usuario_id=usuario_id)
        return True
    remover_filho(db, filho, usuario_id=usuario_id)
    return True
