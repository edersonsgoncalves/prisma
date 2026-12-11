from decimal import Decimal

from app.agrupamento_rules import (
    TIPO_DESPESA,
    TIPO_PAGAMENTO_FATURA,
    TIPO_RECEITA,
    TIPO_TRANSFERENCIA,
    FilhoDetalhe,
    soma_filhos,
    suporta_agrupamento,
    tipos_filho_permitidos,
    valor_pai_assinado,
    validar_composicao,
)

CONTA_A = 10
CONTA_B = 20
CONTA_C = 30


def filho(tipo, conta, valor, destino=None, descricao=""):
    return FilhoDetalhe(
        tipo=tipo, conta=conta, valor=valor, conta_destino=destino, descricao=descricao
    )


# ─────────────────────────────────────────────
# Exemplo do usuário: pai débito R$ 1.000,00
# ─────────────────────────────────────────────
def test_exemplo_usuario_debito_composta_valida():
    filhos = [
        filho(TIPO_TRANSFERENCIA, CONTA_A, "500.00", destino=CONTA_B),
        filho(TIPO_DESPESA, CONTA_C, "300.00"),  # pode ser em outra conta
        filho(TIPO_TRANSFERENCIA, CONTA_A, "200.00", destino=CONTA_C),
    ]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert erros == []
    assert soma_filhos(filhos) == Decimal("1000.00")


def test_conservacao_soma_diferente_do_pai_erro():
    filhos = [
        filho(TIPO_TRANSFERENCIA, CONTA_A, "500.00", destino=CONTA_B),
        filho(TIPO_DESPESA, CONTA_A, "300.00"),
    ]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("difere do valor principal" in e for e in erros)


def test_conservacao_tolerancia_centavos_ok():
    filhos = [filho(TIPO_DESPESA, CONTA_A, "999.99")]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert erros == []


# ─────────────────────────────────────────────
# Tipos de filho por tipo de pai
# ─────────────────────────────────────────────
def test_pai_debito_nao_aceita_receita():
    filhos = [filho(TIPO_RECEITA, CONTA_A, "1000.00")]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("não é permitido" in e for e in erros)


def test_pai_transferencia_saida_aceita_despesa_e_transferencia():
    # Pai transferência (saída) pode agrupar despesas e transferências saindo.
    filhos = [
        filho(TIPO_TRANSFERENCIA, CONTA_A, "600.00", destino=CONTA_B),
        filho(TIPO_DESPESA, CONTA_A, "400.00"),
    ]
    erros = validar_composicao(TIPO_TRANSFERENCIA, CONTA_A, filhos, valor_pai="1000.00")
    assert erros == []


def test_pai_transferencia_saida_rejeita_receita():
    filhos = [filho(TIPO_RECEITA, CONTA_A, "1000.00")]
    erros = validar_composicao(TIPO_TRANSFERENCIA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("não é permitido" in e for e in erros)


def test_pai_transferencia_destinos_variados_ok():
    filhos = [
        filho(TIPO_TRANSFERENCIA, CONTA_A, "600.00", destino=CONTA_B),
        filho(TIPO_TRANSFERENCIA, CONTA_A, "400.00", destino=CONTA_C),
    ]
    erros = validar_composicao(TIPO_TRANSFERENCIA, CONTA_A, filhos, valor_pai="1000.00")
    assert erros == []


def test_pai_pagamento_fatura_aceita_apenas_transferencias_de_origem():
    # Pagamento de fatura: destino fixo = cartão/fatura (conta do pai),
    # origens podem variar (transferências chegando no cartão).
    filhos = [
        filho(TIPO_TRANSFERENCIA, CONTA_B, "700.00", destino=CONTA_A),
        filho(TIPO_TRANSFERENCIA, CONTA_C, "300.00", destino=CONTA_A),
    ]
    erros = validar_composicao(
        TIPO_PAGAMENTO_FATURA, CONTA_A, filhos, valor_pai="1000.00"
    )
    assert erros == []


def test_pai_pagamento_fatura_rejeita_despesa_como_filho():
    filhos = [filho(TIPO_DESPESA, CONTA_A, "700.00")]
    erros = validar_composicao(
        TIPO_PAGAMENTO_FATURA, CONTA_A, filhos, valor_pai="700.00"
    )
    assert any("não é permitido" in e.lower() for e in erros)


def test_tipos_filho_permitidos():
    assert tipos_filho_permitidos(TIPO_RECEITA) == [TIPO_RECEITA, TIPO_TRANSFERENCIA]
    # Transferência (saída) também aceita despesa como filho
    assert tipos_filho_permitidos(TIPO_TRANSFERENCIA) == [TIPO_DESPESA, TIPO_TRANSFERENCIA]
    assert tipos_filho_permitidos(TIPO_DESPESA) == [TIPO_DESPESA, TIPO_TRANSFERENCIA]
    # Pagamento de fatura: só transferências (origem variável -> cartão)
    assert tipos_filho_permitidos(TIPO_PAGAMENTO_FATURA) == [TIPO_TRANSFERENCIA]
    assert suporta_agrupamento(TIPO_DESPESA) is True
    assert suporta_agrupamento(99) is False
    assert suporta_agrupamento(None) is False


# ─────────────────────────────────────────────
# Direção das transferências
# ─────────────────────────────────────────────
def test_pai_debito_transferencia_deve_sair_da_conta_do_pai():
    filhos = [filho(TIPO_TRANSFERENCIA, CONTA_B, "1000.00", destino=CONTA_C)]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("deve sair da conta do lançamento principal" in e for e in erros)


def test_pai_credito_transferencia_deve_chegar_na_conta_do_pai():
    filhos = [filho(TIPO_TRANSFERENCIA, CONTA_B, "1000.00", destino=CONTA_C)]
    erros = validar_composicao(TIPO_RECEITA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("deve chegar na conta do lançamento principal" in e for e in erros)

    filhos_ok = [filho(TIPO_TRANSFERENCIA, CONTA_B, "1000.00", destino=CONTA_A)]
    assert validar_composicao(TIPO_RECEITA, CONTA_A, filhos_ok, valor_pai="1000.00") == []


def test_transferencia_sem_destino_erro():
    filhos = [filho(TIPO_TRANSFERENCIA, CONTA_A, "1000.00")]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("conta de destino" in e for e in erros)


def test_transferencia_origem_igual_destino_erro():
    filhos = [filho(TIPO_TRANSFERENCIA, CONTA_A, "1000.00", destino=CONTA_A)]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("diferente da origem" in e for e in erros)


# ─────────────────────────────────────────────
# Estruturas básicas
# ─────────────────────────────────────────────
def test_sem_filhos_erro():
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, [], valor_pai="1000.00")
    assert any("ao menos um lançamento detalhado" in e.lower() for e in erros)


def test_sem_conta_do_pai_erro():
    filhos = [filho(TIPO_DESPESA, CONTA_A, "1000.00")]
    erros = validar_composicao(TIPO_DESPESA, None, filhos, valor_pai="1000.00")
    assert any("conta do lançamento principal" in e for e in erros)


def test_tipo_pai_nao_suportado():
    erros = validar_composicao(99, CONTA_A, [filho(TIPO_DESPESA, CONTA_A, "10")])
    assert erros and "não suporta agrupamento" in erros[0]


def test_valor_filho_zero_erro():
    filhos = [filho(TIPO_DESPESA, CONTA_A, "0")]
    erros = validar_composicao(TIPO_DESPESA, CONTA_A, filhos, valor_pai="1000.00")
    assert any("maior que zero" in e for e in erros)


def test_valor_pai_assinado():
    assert valor_pai_assinado(TIPO_RECEITA, Decimal("100")) == Decimal("100")
    assert valor_pai_assinado(TIPO_DESPESA, Decimal("100")) == Decimal("-100")
    assert valor_pai_assinado(TIPO_TRANSFERENCIA, Decimal("100")) == Decimal("-100")
    # Pagamento de fatura: pai é a entrada no cartão/fatura (positivo)
    assert valor_pai_assinado(TIPO_PAGAMENTO_FATURA, Decimal("100")) == Decimal("100")


def test_filho_de_dict():
    f = FilhoDetalhe.de_dict(
        {
            "tipo": "4",
            "conta": "10",
            "valor": "250,50",
            "conta_destino": "20",
            "categoria": "",
        }
    )
    assert f.tipo == 4
    assert f.conta == 10
    assert f.valor == Decimal("250.50")
    assert f.conta_destino == 20
    assert f.categoria is None
