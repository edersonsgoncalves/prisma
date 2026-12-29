"""
models.py — Mapeamento SQLAlchemy das tabelas MySQL do Pri$ma.
Refatorado para o novo schema (Pri$ma_Prod) com padronização snake_case e Foreign Keys.
"""

from datetime import date, datetime
from decimal import Decimal
from typing import Optional, List

from sqlalchemy import (
    BigInteger,
    Date,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    SmallInteger,
    String,
    Text,
    JSON,
    UniqueConstraint,
)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.database import Base


# ──────────────────────────────────────────────
# TIPOS DE OPERAÇÃO  (tipo_operacao_id: 1=Receita, 2=Investimento, 3=Despesa, 4=Transferência)
# ──────────────────────────────────────────────
class TipoOperacao(Base):
    __tablename__ = "tipos_operacoes"

    tipo_operacao_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    tipo_operacao_nome: Mapped[str] = mapped_column(String(50))

    operacoes: Mapped[List["Operacao"]] = relationship(back_populates="tipo")


# ──────────────────────────────────────────────
# CATEGORIAS
# ──────────────────────────────────────────────
class Categoria(Base):
    __tablename__ = "categorias"

    categorias_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    categorias_nome: Mapped[str] = mapped_column(String(100))
    categorias_classe: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    categorias_pai_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("categorias.categorias_id"), nullable=True
    )

    # Relacionamentos de hierarquia
    pai: Mapped[Optional["Categoria"]] = relationship(
        "Categoria", remote_side=[categorias_id], back_populates="subcategorias_lista"
    )
    subcategorias_lista: Mapped[List["Categoria"]] = relationship(
        "Categoria", back_populates="pai"
    )

    # Relacionamento de visualização para operações
    operacoes: Mapped[List["Operacao"]] = relationship(
        "Operacao",
        primaryjoin="Operacao.operacoes_categoria == Categoria.categorias_id",
        foreign_keys="Operacao.operacoes_categoria",
        viewonly=True,
    )


# ──────────────────────────────────────────────
# CONTAS BANCÁRIAS  (tipo_conta: 1=CC, 2=Poupança, 3=Carteira, 4=Cartão)
# ──────────────────────────────────────────────
class ContaBancaria(Base):
    __tablename__ = "contas_bancarias"

    conta_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    nome_conta: Mapped[str] = mapped_column(String(100))
    tipo_conta: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    conta_moeda: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("contas_moedas.idcontas_moedas"), nullable=True
    )
    moeda_rel: Mapped[Optional["ContasMoeda"]] = relationship()
    contas_limite: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(15, 2), nullable=True
    )
    contas_cartao_fechamento: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    contas_prev_debito: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    contas_desconsiderar_saldo: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True
    )
    contas_codigo_banco: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    contas_agencia: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    contas_numero: Mapped[Optional[str]] = mapped_column(String(60), nullable=True)

    operacoes: Mapped[List["Operacao"]] = relationship(back_populates="conta")
    faturas: Mapped[List["FaturaCartao"]] = relationship(back_populates="cartao")
    adicionais: Mapped[List["CartaoAdicional"]] = relationship(
        back_populates="conta_mestre", foreign_keys="[CartaoAdicional.conta_id]"
    )


# ──────────────────────────────────────────────
# FATURAS DE CARTÃO
# ──────────────────────────────────────────────
class FaturaCartao(Base):
    __tablename__ = "faturas_cartoes"

    fatura_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conta_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("contas_bancarias.conta_id"), nullable=True
    )
    data_vencimento: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    data_fechamento: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    fechado: Mapped[Optional[int]] = mapped_column(
        SmallInteger, nullable=True, default=0
    )
    valor_total: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(15, 2), nullable=True
    )
    mes_referencia: Mapped[Optional[date]] = mapped_column(Date, nullable=True)

    cartao: Mapped[Optional[ContaBancaria]] = relationship(back_populates="faturas")
    operacoes: Mapped[List["Operacao"]] = relationship(back_populates="fatura")


# ──────────────────────────────────────────────
# CARTÕES ADICIONAIS (Portadores)
# ──────────────────────────────────────────────
class CartaoAdicional(Base):
    __tablename__ = "cartoes_adicionais"

    adicional_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    conta_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("contas_bancarias.conta_id")
    )
    adicional_nome: Mapped[str] = mapped_column(String(100))
    cartao_final: Mapped[str] = mapped_column(String(10))
    apelido: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    conta_vinculada: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("contas_bancarias.conta_id"), nullable=True
    )
    titular: Mapped[int] = mapped_column(SmallInteger, default=0)
    ativo: Mapped[int] = mapped_column(SmallInteger, default=1)

    # Relacionamentos
    conta_mestre: Mapped["ContaBancaria"] = relationship(
        "ContaBancaria", foreign_keys=[conta_id]
    )
    conta_destino: Mapped[Optional["ContaBancaria"]] = relationship(
        "ContaBancaria", foreign_keys=[conta_vinculada]
    )


# ──────────────────────────────────────────────
# RECORRÊNCIAS
# ──────────────────────────────────────────────
class Recorrencia(Base):
    __tablename__ = "recorrencias"

    recorrencia_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    frequencia: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    dias_uteis: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    operacoes: Mapped[List["Operacao"]] = relationship(back_populates="recorrencia_obj")


# ──────────────────────────────────────────────
# PROJETOS
# ──────────────────────────────────────────────
class Projeto(Base):
    __tablename__ = "projetos"

    projeto_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    projetos_nome: Mapped[str] = mapped_column(String(150))
    projetos_inicio: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    projetos_fim: Mapped[Optional[date]] = mapped_column(Date, nullable=True)
    projetos_cor: Mapped[Optional[str]] = mapped_column(String(7), nullable=True)

    operacoes: Mapped[List["Operacao"]] = relationship(back_populates="projeto")


# ──────────────────────────────────────────────
# OPERAÇÕES (tabela principal)
# ──────────────────────────────────────────────
class Operacao(Base):
    __tablename__ = "operacoes"

    operacoes_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    operacoes_data_lancamento: Mapped[Optional[date]] = mapped_column(
        Date, nullable=True
    )
    operacoes_descricao: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True
    )
    operacoes_conta: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("contas_bancarias.conta_id"), nullable=True
    )
    operacoes_valor: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(15, 2), nullable=True
    )
    operacoes_tipo: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("tipos_operacoes.tipo_operacao_id"), nullable=True
    )
    operacoes_transf_rel: Mapped[Optional[int]] = mapped_column(
        BigInteger, nullable=True
    )
    operacoes_categoria: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("categorias.categorias_id"), nullable=True
    )
    operacoes_parcela: Mapped[Optional[str]] = mapped_column(String(20), nullable=True)
    operacoes_fatura: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("faturas_cartoes.fatura_id"), nullable=True
    )
    operacoes_recorrencia: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("recorrencias.recorrencia_id"), nullable=True
    )
    operacoes_fitid: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)

    operacoes_data_efetivado: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )
    operacoes_efetivado: Mapped[Optional[int]] = mapped_column(
        SmallInteger, nullable=True
    )
    operacoes_validacao: Mapped[Optional[int]] = mapped_column(
        SmallInteger, nullable=True
    )
    operacoes_projeto: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("projetos.projeto_id"), nullable=True
    )
    operacoes_grupo_id: Mapped[Optional[str]] = mapped_column(String(50), nullable=True)
    operacoes_adicional_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("cartoes_adicionais.adicional_id"), nullable=True
    )
    # Lançamento agrupado (pai + detalhes):
    # - operacoes_pai_id: preenchido no filho, aponta para o lançamento pai
    # - operacoes_agrupado=1: marca o pai (valor derivado da soma dos filhos)
    # - operacoes_sem_saldo=1: perna de filho coberta pela conta do pai (não soma em saldos)
    operacoes_pai_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    operacoes_agrupado: Mapped[Optional[int]] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    operacoes_sem_saldo: Mapped[Optional[int]] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )

    # API de agentes (aditivo)
    operacoes_source: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    operacoes_agent_key_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    operacoes_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1, server_default="1")
    operacoes_updated_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    # Relacionamentos
    conta: Mapped[Optional[ContaBancaria]] = relationship(back_populates="operacoes")
    tipo: Mapped[Optional[TipoOperacao]] = relationship(back_populates="operacoes")
    fatura: Mapped[Optional[FaturaCartao]] = relationship(back_populates="operacoes")
    recorrencia_obj: Mapped[Optional[Recorrencia]] = relationship(
        back_populates="operacoes"
    )
    projeto: Mapped[Optional[Projeto]] = relationship(back_populates="operacoes")
    adicional: Mapped[Optional[CartaoAdicional]] = relationship()
    categoria_obj: Mapped[Optional[Categoria]] = relationship(
        "Categoria",
        primaryjoin="Operacao.operacoes_categoria == Categoria.categorias_id",
        foreign_keys=[operacoes_categoria],
    )
    transf_rel_obj: Mapped[Optional["Operacao"]] = relationship(
        "Operacao",
        primaryjoin="Operacao.operacoes_transf_rel == Operacao.operacoes_id",
        foreign_keys=[operacoes_transf_rel],
        remote_side=[operacoes_id],
        viewonly=True,
    )
    filhos: Mapped[List["Operacao"]] = relationship(
        "Operacao",
        primaryjoin="Operacao.operacoes_pai_id == Operacao.operacoes_id",
        foreign_keys=[operacoes_pai_id],
        viewonly=True,
    )
    pai: Mapped[Optional["Operacao"]] = relationship(
        "Operacao",
        primaryjoin="Operacao.operacoes_pai_id == Operacao.operacoes_id",
        foreign_keys=[operacoes_pai_id],
        remote_side=[operacoes_id],
        viewonly=True,
    )


# ──────────────────────────────────────────────
# USUÁRIOS
# ──────────────────────────────────────────────
class Usuario(Base):
    __tablename__ = "usuarios"

    usuario_id: Mapped[int] = mapped_column(Integer, primary_key=True)
    usuario_login: Mapped[str] = mapped_column(String(100), unique=True)
    usuario_senha: Mapped[str] = mapped_column(String(255))  # bcrypt hash
    usuario_nome: Mapped[Optional[str]] = mapped_column(String(150), nullable=True)
    usuario_ativo: Mapped[int] = mapped_column(SmallInteger, default=1)


# ──────────────────────────────────────────────
# LOGS DE OPERAÇÃO E NOTIFICAÇÕES
# ──────────────────────────────────────────────
class LogOperacao(Base):
    __tablename__ = "logs_operacoes"

    log_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    log_timestamp: Mapped[datetime] = mapped_column(DateTime, default=datetime.now)
    log_usuario_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("usuarios.usuario_id"), nullable=True
    )
    log_acao: Mapped[str] = mapped_column(String(50))  # INSERT, UPDATE, DELETE, SYSTEM
    log_entidade: Mapped[str] = mapped_column(
        String(50)
    )  # OPERACAO, FATURA, CATEGORIA, etc
    log_entidade_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    log_detalhes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    log_lido: Mapped[int] = mapped_column(SmallInteger, default=0)


# ──────────────────────────────────────────────
# MOEDAS DE CONTAS
# ──────────────────────────────────────────────
class ContasMoeda(Base):
    __tablename__ = "contas_moedas"

    idcontas_moedas: Mapped[int] = mapped_column(Integer, primary_key=True)
    contas_moedas_nome: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)
    contas_moedas_abrev: Mapped[Optional[str]] = mapped_column(
        String(45), nullable=True
    )
    contas_moedas_simbolo: Mapped[Optional[str]] = mapped_column(
        String(4), nullable=True
    )
    contas_moedas_bandeira: Mapped[Optional[str]] = mapped_column(
        String(45), nullable=True
    )
    contas_moedas_cotacao: Mapped[Optional[Decimal]] = mapped_column(
        Numeric(10, 2), nullable=True
    )
    contas_moeda_cotacao_data: Mapped[Optional[datetime]] = mapped_column(
        DateTime, nullable=True
    )


# ──────────────────────────────────────────────
# CONFIGURAÇÕES (chave/valor simples)
# ──────────────────────────────────────────────
class AppSetting(Base):
    __tablename__ = "app_settings"

    setting_key: Mapped[str] = mapped_column(String(100), primary_key=True)
    setting_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


# ──────────────────────────────────────────────
# TOKENS DE REDEFINIÇÃO DE SENHA (uso único)
# ──────────────────────────────────────────────
class PasswordResetToken(Base):
    __tablename__ = "password_reset_tokens"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    user_id: Mapped[int] = mapped_column(Integer, ForeignKey("usuarios.usuario_id"))
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    expires_at: Mapped[datetime] = mapped_column(DateTime)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=datetime.utcnow)
    created_by: Mapped[Optional[int]] = mapped_column(Integer, ForeignKey("usuarios.usuario_id"), nullable=True)


# ──────────────────────────────────────────────
# TIPOS DE CONTAS
# ──────────────────────────────────────────────
class TipoConta(Base):
    __tablename__ = "tipos_contas"

    idtipos_contas: Mapped[int] = mapped_column(Integer, primary_key=True)
    tipos_contas: Mapped[Optional[str]] = mapped_column(String(45), nullable=True)


# ──────────────────────────────────────────────
# INGESTÃO DE NOTIFICAÇÕES (dispositivos / fila)
# ──────────────────────────────────────────────
class IngestDevice(Base):
    __tablename__ = "ingest_devices"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("usuarios.usuario_id"), nullable=False
    )
    name: Mapped[str] = mapped_column(String(80), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    revoked: Mapped[int] = mapped_column(SmallInteger, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    owner: Mapped["Usuario"] = relationship("Usuario")
    pending_transactions: Mapped[List["PendingTransaction"]] = relationship(
        back_populates="device"
    )


class IngestPairingCode(Base):
    __tablename__ = "ingest_pairing_codes"
    __table_args__ = (
        Index("ix_pairing_owner_expires", "owner_id", "expires_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("usuarios.usuario_id"), nullable=False
    )
    code_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    device_name: Mapped[str] = mapped_column(String(80), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)
    expires_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    device_id: Mapped[Optional[int]] = mapped_column(
        Integer, ForeignKey("ingest_devices.id"), nullable=True
    )

    owner: Mapped["Usuario"] = relationship("Usuario")
    device: Mapped[Optional["IngestDevice"]] = relationship("IngestDevice")


class PendingTransaction(Base):
    __tablename__ = "pending_transactions"
    __table_args__ = (
        UniqueConstraint("device_id", "dedup_hash", name="uq_pending_device_dedup"),
        Index("ix_pending_owner_status_occurred", "owner_id", "status", "occurred_at"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    owner_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("usuarios.usuario_id"), nullable=False
    )
    device_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("ingest_devices.id"), nullable=False
    )
    dedup_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    source_package: Mapped[str] = mapped_column(String(100), nullable=False)
    kind: Mapped[str] = mapped_column(String(10), nullable=False)  # debit | credit | unknown
    amount: Mapped[Decimal] = mapped_column(Numeric(14, 2), nullable=False)
    merchant: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    occurred_at: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    status: Mapped[str] = mapped_column(String(12), nullable=False, default="pending")
    currency: Mapped[str] = mapped_column(String(3), nullable=False, default="BRL")
    confirmed_transaction_id: Mapped[Optional[int]] = mapped_column(
        BigInteger, ForeignKey("operacoes.operacoes_id", ondelete="SET NULL"), nullable=True
    )
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.now)

    owner: Mapped["Usuario"] = relationship("Usuario")
    device: Mapped["IngestDevice"] = relationship(back_populates="pending_transactions")
    confirmed_transaction: Mapped[Optional["Operacao"]] = relationship("Operacao")


# ──────────────────────────────────────────────
# API DE AGENTES (Muse) - chaves, idempotência e auditoria
# ──────────────────────────────────────────────
class AgentApiKey(Base):
    __tablename__ = "agent_api_keys"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    usuario_id: Mapped[int] = mapped_column(Integer, ForeignKey("usuarios.usuario_id"), nullable=False)
    nome: Mapped[str] = mapped_column(String(100), nullable=False)
    key_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    key_prefix: Mapped[str] = mapped_column(String(12), nullable=False)
    scopes_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
    last_used_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)
    revoked_at: Mapped[Optional[datetime]] = mapped_column(DateTime, nullable=True)

    usuario: Mapped["Usuario"] = relationship("Usuario")


class AgentApiIdempotency(Base):
    __tablename__ = "agent_api_idempotency"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agent_api_keys.id"), nullable=False)
    idempotency_key: Mapped[str] = mapped_column(String(128), nullable=False)
    endpoint: Mapped[str] = mapped_column(String(120), nullable=False)
    record_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    record_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    request_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    response_status: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    response_json: Mapped[dict] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)


class AgentApiAudit(Base):
    __tablename__ = "agent_api_audit"

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    key_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    usuario_id: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    endpoint: Mapped[str] = mapped_column(String(120), nullable=False)
    method: Mapped[str] = mapped_column(String(10), nullable=False)
    record_type: Mapped[Optional[str]] = mapped_column(String(40), nullable=True)
    record_id: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    status_code: Mapped[int] = mapped_column(SmallInteger, nullable=False)
    before_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    after_json: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, nullable=False, default=datetime.utcnow)
