"""Regras puras de lançamento agrupado (pai + detalhes/filhos).

O pai representa o movimento real que casa com o banco/OFX; os filhos
explicam a composição do valor. O valor do pai é derivado da soma dos
filhos (edição só pelos filhos).

Sem dependência de banco de dados: tudo opera sobre estruturas simples
para permitir testes unitários rápidos (pytest sem DB).
"""
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Dict, Iterable, List, Optional, Union

TIPO_PAGAMENTO_FATURA = 0
TIPO_RECEITA = 1
TIPO_INVESTIMENTO = 2
TIPO_DESPESA = 3
TIPO_TRANSFERENCIA = 4

TOLERANCIA = Decimal("0.01")

# Filhos permitidos por tipo de pai:
# - Pagamento de fatura (0, entrada no cartão/fatura): despesas ou
#   transferências chegando na conta do pai (origem variável, destino fixo
#   = cartão/fatura).
# - Saída (Despesa=3, Transferência saída=4): despesas e transferências
#   saindo da conta do pai.
# - Entrada (Receita=1): receitas e transferências chegando na conta do pai.
_FILHOS_PERMITIDOS: Dict[int, set] = {
    TIPO_PAGAMENTO_FATURA: {TIPO_DESPESA, TIPO_TRANSFERENCIA},
    TIPO_DESPESA: {TIPO_DESPESA, TIPO_TRANSFERENCIA},
    TIPO_RECEITA: {TIPO_RECEITA, TIPO_TRANSFERENCIA},
    TIPO_TRANSFERENCIA: {TIPO_DESPESA, TIPO_TRANSFERENCIA},
}

_NOMES_TIPO = {
    TIPO_PAGAMENTO_FATURA: "pagamento de fatura",
    TIPO_RECEITA: "receita",
    TIPO_INVESTIMENTO: "investimento",
    TIPO_DESPESA: "despesa",
    TIPO_TRANSFERENCIA: "transferência",
}


def nome_tipo(tipo) -> str:
    """Nome amigável do tipo de lançamento (ex.: 3 -> 'despesa')."""
    try:
        return _NOMES_TIPO.get(int(tipo), f"tipo {tipo}")
    except (TypeError, ValueError):
        return "tipo desconhecido"


@dataclass
class FilhoDetalhe:
    """Detalhe (filho) de um lançamento agrupado.

    valor é sempre positivo; o sinal é derivado do tipo.
    Para transferências, `conta` é a origem e `conta_destino` o destino.
    """

    tipo: int
    conta: int
    valor: Union[Decimal, float, int, str]
    conta_destino: Optional[int] = None
    descricao: str = ""
    categoria: Optional[int] = None
    data: Optional[date] = None

    @classmethod
    def de_dict(cls, dados: dict) -> "FilhoDetalhe":
        destino = dados.get("conta_destino")
        categoria = dados.get("categoria")
        valor = parse_valor(dados.get("valor"))
        data_raw = dados.get("data")
        data_filho = None
        if data_raw:
            try:
                data_filho = date.fromisoformat(str(data_raw))
            except ValueError:
                data_filho = None
        return cls(
            tipo=int(dados.get("tipo") or 0),
            conta=int(dados.get("conta") or 0),
            valor=valor if valor is not None else 0,
            conta_destino=int(destino) if destino not in (None, "", 0, "0") else None,
            descricao=str(dados.get("descricao") or ""),
            categoria=int(categoria) if categoria not in (None, "", 0, "0") else None,
            data=data_filho,
        )


def tipos_filho_permitidos(tipo_pai: int) -> List[int]:
    """Tipos de filho aceitos para um tipo de pai (para popular a UI)."""
    return sorted(_FILHOS_PERMITIDOS.get(int(tipo_pai), set()))


def suporta_agrupamento(tipo_pai) -> bool:
    try:
        return int(tipo_pai) in _FILHOS_PERMITIDOS
    except (TypeError, ValueError):
        return False


def parse_valor(valor) -> Optional[Decimal]:
    """Converte um valor em Decimal aceitando formato BRL ('1.234,56')."""
    if isinstance(valor, Decimal):
        return valor
    if isinstance(valor, bool):
        return None
    if isinstance(valor, (int, float)):
        return Decimal(str(valor))
    s = str(valor).strip().replace("R$", "").replace(" ", "")
    if not s:
        return None
    if "," in s:
        s = s.replace(".", "").replace(",", ".")
    try:
        return Decimal(s)
    except (InvalidOperation, ValueError):
        return None


def soma_filhos(filhos: Iterable[FilhoDetalhe]) -> Decimal:
    """Soma dos valores absolutos dos filhos."""
    total = Decimal("0")
    for f in filhos:
        v = parse_valor(f.valor)
        if v is not None and v > 0:
            total += v
    return total


def valor_pai_assinado(tipo_pai: int, soma: Decimal) -> Decimal:
    """Valor do pai assinado.

    Entrada (receita, pagamento de fatura no cartão): positivo.
    Saída (despesa, transferência): negativo.
    """
    if int(tipo_pai) in (TIPO_RECEITA, TIPO_PAGAMENTO_FATURA):
        return abs(soma)
    return -abs(soma)


def validar_composicao(
    tipo_pai,
    conta_pai,
    filhos: Iterable[FilhoDetalhe],
    valor_pai: Union[Decimal, float, int, str, None] = None,
) -> List[str]:
    """Valida a composição de um lançamento agrupado.

    Retorna a lista de erros (vazia quando válida).

    Regras:
    - tipo de pai precisa suportar agrupamento;
    - ao menos um filho;
    - tipo do filho deve ser permitido para o tipo do pai;
    - filhos de transferência precisam de destino diferente da origem;
    - transferências devem sair (pai débito/transferência) ou chegar
      (pai crédito) na conta do pai;
    - se `valor_pai` for informado, a soma dos filhos deve bater com ele
      (tolerância de R$ 0,01).
    """
    erros: List[str] = []

    try:
        tipo_pai_i = int(tipo_pai)
    except (TypeError, ValueError):
        return ["Selecione o tipo do lançamento principal."]

    if tipo_pai_i not in _FILHOS_PERMITIDOS:
        return [f"Tipo de lançamento '{tipo_pai_i}' não suporta agrupamento."]

    if not conta_pai:
        erros.append("Selecione a conta do lançamento principal.")

    filhos = list(filhos or [])
    if not filhos:
        erros.append("Adicione ao menos um lançamento detalhado.")
        return erros

    permitidos = _FILHOS_PERMITIDOS[tipo_pai_i]
    soma = Decimal("0")

    for idx, f in enumerate(filhos, start=1):
        rotulo = f"Detalhe {idx}"

        try:
            tipo_f = int(f.tipo)
        except (TypeError, ValueError):
            erros.append(f"{rotulo}: tipo inválido.")
            continue

        if tipo_f not in permitidos:
            nomes = ", ".join(_NOMES_TIPO.get(t, str(t)) for t in sorted(permitidos))
            erros.append(
                f"{rotulo}: tipo '{_NOMES_TIPO.get(tipo_f, tipo_f)}' não é permitido "
                f"para lançamento principal do tipo "
                f"'{_NOMES_TIPO.get(tipo_pai_i, tipo_pai_i)}' (use: {nomes})."
            )
            continue

        valor = parse_valor(f.valor)
        if valor is None:
            erros.append(f"{rotulo}: valor inválido.")
            continue
        if valor <= 0:
            erros.append(f"{rotulo}: o valor deve ser maior que zero.")
            continue

        if tipo_f == TIPO_TRANSFERENCIA:
            if not f.conta:
                erros.append(f"{rotulo}: selecione a conta de origem da transferência.")
            if not f.conta_destino:
                erros.append(f"{rotulo}: selecione a conta de destino da transferência.")
            elif f.conta and int(f.conta_destino) == int(f.conta):
                erros.append(f"{rotulo}: a conta de destino deve ser diferente da origem.")
            elif conta_pai:
                if tipo_pai_i in (TIPO_RECEITA, TIPO_PAGAMENTO_FATURA):
                    if int(f.conta_destino) != int(conta_pai):
                        erros.append(
                            f"{rotulo}: a transferência deve chegar na conta do "
                            f"lançamento principal."
                        )
                elif int(f.conta) != int(conta_pai):
                    erros.append(
                        f"{rotulo}: a transferência deve sair da conta do "
                        f"lançamento principal."
                    )

        soma += valor

    if valor_pai is not None:
        alvo = parse_valor(valor_pai)
        if alvo is None:
            erros.append("Valor do lançamento principal inválido.")
        elif alvo <= 0:
            erros.append("O valor do lançamento principal deve ser maior que zero.")
        elif abs(soma - alvo) > TOLERANCIA:
            erros.append(
                f"A soma dos detalhes ({soma:.2f}) difere do valor principal ({alvo:.2f})."
            )

    return erros
