"""Banco de dados do portal (SAP HANA em SPSPortalMateriais via .env, com fallback para SQLite/PostgreSQL via PORTAL_DB_URL)."""
from __future__ import annotations

import datetime as dt
import json
import os
import zlib
from urllib.parse import quote_plus

from sqlalchemy import (Boolean, Column, Date, DateTime, Float, ForeignKey, Integer, LargeBinary, String, Table,
                        Text, UniqueConstraint, create_engine, event)
from sqlalchemy.orm import declarative_base, relationship, sessionmaker
from sqlalchemy.sql import quoted_name

# Carrega o .env da raiz do PORTAL_UI5 antes de montar o engine
_RAIZ_ENV = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".env"))
if os.path.isfile(_RAIZ_ENV):
    try:
        from dotenv import load_dotenv
        load_dotenv(_RAIZ_ENV, override=False)
    except Exception:                        # noqa: BLE001
        pass

DATA_DIR = os.environ.get("PORTAL_DATA", os.path.join(os.path.dirname(__file__), "..", "dados"))
os.makedirs(DATA_DIR, exist_ok=True)
PORTAL_HANA_SCHEMA = os.environ.get("PORTAL_HANA_SCHEMA", "SPSPortalMateriais").strip()


def _montar_db_url() -> str:
    if os.environ.get("PORTAL_DB_URL"):
        return os.environ["PORTAL_DB_URL"]
    ip = (os.environ.get("DB_IP") or "").strip()
    usr = (os.environ.get("DB_USER") or "").strip()
    pwd = os.environ.get("DB_PASS") or ""
    port = (os.environ.get("DB_PORT") or "30015").strip()
    if ip and usr and PORTAL_HANA_SCHEMA:
        return f"hana://{quote_plus(usr)}:{quote_plus(pwd)}@{ip}:{port}"
    return "sqlite:///" + os.path.abspath(os.path.join(DATA_DIR, "portal.db"))


DB_URL = _montar_db_url()
USANDO_HANA = DB_URL.startswith("hana://")

# WEB52: pool dimensionado para múltiplos usuários simultâneos + pré-verificação de conexão (pool_pre_ping) para sessões HANA
engine = create_engine(
    DB_URL,
    connect_args={"check_same_thread": False, "timeout": 60} if DB_URL.startswith("sqlite") else {},
    pool_size=15 if USANDO_HANA else 20,
    max_overflow=30 if USANDO_HANA else 40,
    pool_timeout=120,
    pool_pre_ping=True,
    pool_recycle=1800 if USANDO_HANA else -1,
)
if DB_URL.startswith("sqlite"):
    @event.listens_for(engine, "connect")
    def _pragmas(conn, _):
        cur = conn.cursor()
        cur.execute("PRAGMA journal_mode=WAL")
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()
elif USANDO_HANA:
    @event.listens_for(engine, "connect")
    def _set_hana_schema(conn, _):
        cur = conn.cursor()
        cur.execute(f'SET SCHEMA "{PORTAL_HANA_SCHEMA}"')
        cur.close()

SessionLocal = sessionmaker(bind=engine, autoflush=False, expire_on_commit=False)
Base = declarative_base()

agora = lambda: dt.datetime.now()

usuario_cliente = Table(
    "usuario_cliente", Base.metadata,
    Column("usuario_id", ForeignKey("usuarios.id", ondelete="CASCADE"), primary_key=True),
    Column("cliente_id", ForeignKey("clientes.id", ondelete="CASCADE"), primary_key=True),
)


class Cliente(Base):
    __tablename__ = "clientes"
    id = Column(Integer, primary_key=True)
    nome = Column(String(120), unique=True, nullable=False)
    lt_producao_padrao = Column(Integer, default=30, nullable=False)
    grupo_economico = Column(String(20))        # código do grupo econômico no SAP (liga a carga SAP ao cliente)
    ativo = Column(Boolean, default=True, nullable=False)
    criado_em = Column(DateTime, default=agora)


class Usuario(Base):
    __tablename__ = "usuarios"
    id = Column(Integer, primary_key=True)
    nome = Column(String(120), nullable=False)
    login = Column(String(60), unique=True, nullable=False)
    senha_hash = Column(String(300), nullable=False)
    perfil = Column(String(20), nullable=False, default="PLANEJADOR")   # ADMIN / PLANEJADOR / PCP / GESTOR / COMPRADOR / CONSULTA / COMERCIAL
    acesso_geral = Column(Boolean, default=False, nullable=False)
    trocar_senha = Column(Boolean, default=True, nullable=False)
    email = Column(String(200))
    recebe_email = Column(Boolean, default=True)
    codigo_sap = Column(String(20))        # código do comprador/planejador no SAP (campo "Comprador" do parceiro de negócio)
    sessao_versao = Column(Integer, default=0)   # sobe no "Sair", na troca e no reset de senha: derruba os cookies antigos
    ativo = Column(Boolean, default=True, nullable=False)
    criado_em = Column(DateTime, default=agora)
    clientes = relationship("Cliente", secondary=usuario_cliente, lazy="selectin")


class Importacao(Base):
    """Fotografia de uma carteira importada (entradas + resumo do resultado)."""
    __tablename__ = "importacoes"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id"), nullable=False, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"), nullable=False)
    criado_em = Column(DateTime, default=agora)
    data_base = Column(Date, nullable=False)          # "hoje" do cálculo
    arquivo_nome = Column(String(255))
    arquivo = Column(LargeBinary)                     # Excel original (compactado)
    entradas = Column(LargeBinary, nullable=False)    # JSON compactado: geral + pdv
    resultado = Column(LargeBinary)                   # JSON compactado: resultado no momento da importação
    n_geral = Column(Integer)
    n_pdv = Column(Integer)
    n_pas = Column(Integer)
    n_insumos = Column(Integer)
    avisos = Column(Text)
    observacao = Column(Text)
    usuario = relationship("Usuario", lazy="joined")

    def set_entradas(self, obj):
        self.entradas = zlib.compress(json.dumps(obj, ensure_ascii=False).encode())

    def get_entradas(self):
        return json.loads(zlib.decompress(self.entradas))

    def set_resultado(self, obj):
        self.resultado = zlib.compress(json.dumps(obj, ensure_ascii=False, default=str).encode())

    def get_resultado(self):
        return json.loads(zlib.decompress(self.resultado)) if self.resultado else None


class LeadTime(Base):
    __tablename__ = "lead_times"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    codigo = Column(String(40), nullable=False)
    dias = Column(Float, nullable=False)
    __table_args__ = (UniqueConstraint("cliente_id", "codigo"),)


class Ignorar(Base):
    __tablename__ = "ignorar"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    codigo = Column(String(40), nullable=False)
    descricao = Column(String(255))
    __table_args__ = (UniqueConstraint("cliente_id", "codigo"),)


class DecisaoPA(Base):
    """Decisões do planejador. Identidade: cliente + PA + pedido do cliente + entrega do PDV."""
    __tablename__ = "decisoes_pa"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    pa = Column(String(40), nullable=False)
    pedido = Column(String(60), nullable=False, default="")
    entrega_pdv = Column(Date)                       # nula = PA sem data no PDV
    ocorrencia = Column(Integer, nullable=False, default=1)   # desempate se tudo igual
    data_manual = Column(Date)
    prioridade = Column(Float)
    prioridade_geral = Column(Float)                 # PCP/Gestor: passa na frente de outros clientes na MP da Lipson (com motivo)
    situacao = Column(String(20), default="A PRODUZIR")
    lt_producao = Column(Integer)
    observacao = Column(Text, default="")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)
    __table_args__ = (UniqueConstraint("cliente_id", "pa", "pedido", "entrega_pdv", "ocorrencia"),)


class AjustePC(Base):
    """Antecipar / alterar / cancelar (qtd 0) / incluir pedido de compra. Sobrevive à reimportação."""
    __tablename__ = "ajustes_pc"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    codigo = Column(String(40), nullable=False)
    numero = Column(String(40), nullable=False, default="")    # vazio = inclusão MANUAL
    quantidade = Column(Float)
    data = Column(Date)
    observacao = Column(Text, default="")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)


class AjusteInsumo(Base):
    """Ajuste manual do planejador por insumo, por cima do que veio da planilha:
    lead time diferente e/ou marcar/desmarcar como 'ignorar' (não controlado)."""
    __tablename__ = "ajustes_insumo"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    codigo = Column(String(40), nullable=False)
    lead_time = Column(Float)          # nulo = usa o da planilha
    ignorar = Column(Boolean)          # nulo = usa o da planilha; True = ignora; False = controla mesmo estando no IGNORAR
    codigo_cliente = Column(String(60))  # nulo = usa o da planilha; "" = sem código; texto = código do insumo no cliente
    observacao = Column(Text, default="")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)
    __table_args__ = (UniqueConstraint("cliente_id", "codigo"),)


class Simulacao(Base):
    """Modo simulação: rascunho de mudanças (decisões, ajustes de PC, lead time/ignorar) de UM usuário em UM cliente.
    Nada disso entra no cálculo oficial até o usuário clicar em "Gravar"."""
    __tablename__ = "simulacoes"
    id = Column(Integer, primary_key=True)
    usuario_id = Column(ForeignKey("usuarios.id", ondelete="CASCADE"), nullable=False)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False)
    ops = Column(Text, nullable=False, default="[]")      # lista JSON de operações, na ordem em que foram feitas
    iniciada_em = Column(DateTime, default=agora)
    __table_args__ = (UniqueConstraint("usuario_id", "cliente_id"),)


class Programacao(Base):
    """Programação do PCP: data do PA finalizado. Identidade igual à da decisão (cliente + PA + pedido + entrega + ocorrência).
    Só pode ser gravada para PA com material completo (em casa) ou, por exceção, em data depois da chegada do material."""
    __tablename__ = "programacoes"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    pa = Column(String(40), nullable=False)
    pedido = Column(String(120), nullable=False, default="")
    entrega_pdv = Column(Date)
    ocorrencia = Column(Integer, nullable=False, default=1)
    data_programada = Column(Date, nullable=False)
    data_inicio = Column(Date)                                   # início da produção (vai para a OP no SAP junto com o término)
    excecao = Column(Boolean, default=False, nullable=False)     # programado contando com a chegada de pedido de compra
    observacao = Column(Text, default="")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)
    __table_args__ = (UniqueConstraint("cliente_id", "pa", "pedido", "entrega_pdv", "ocorrencia"),)


class ProgramacaoHistorico(Base):
    """Cada programação / reprogramação / remoção feita pelo PCP (fica mesmo se a programação for removida)."""
    __tablename__ = "programacoes_historico"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(ForeignKey("clientes.id", ondelete="CASCADE"), nullable=False, index=True)
    pa = Column(String(40), nullable=False)
    pedido = Column(String(120), nullable=False, default="")
    entrega_pdv = Column(Date)
    ocorrencia = Column(Integer, nullable=False, default=1)
    acao = Column(String(20), nullable=False)            # PROGRAMADO / REPROGRAMADO / REMOVIDO
    data_anterior = Column(Date)
    data_nova = Column(Date)
    motivo = Column(String(80), default="")
    observacao = Column(Text, default="")
    usuario_id = Column(ForeignKey("usuarios.id"))
    quando = Column(DateTime, default=agora, index=True)
    ops = Column(String(200), default="")                # OPs do SAP ligadas à linha
    sap = Column(String(300), default="")                # resultado da gravação na OP do SAP


class GravacaoSAP(Base):
    """Cada alteração que o portal gravou (ou tentou gravar) no SAP: data de linha de pedido de compra (PC),
    de linha de pedido de venda (PV) ou início/término de ordem de produção (OP)."""
    __tablename__ = "gravacoes_sap"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    objeto = Column(String(4), nullable=False)          # PC / PV / OP
    numero = Column(String(40), nullable=False)          # nº do documento no SAP (DocNum)
    linha = Column(String(10), default="")               # LineNum (PC/PV)
    item = Column(String(60), default="")
    campo = Column(String(40), default="")               # ShipDate / StartDate+DueDate
    antes = Column(String(60), default="")
    depois = Column(String(60), default="")
    motivo = Column(String(80), default="")
    observacao = Column(Text, default="")
    ok = Column(Boolean, default=False, nullable=False)
    mensagem = Column(Text, default="")


class Meta(Base):
    """Meta de faturamento: mes = 'AAAA-MM' (meta do mês) ou 'PADRAO' (vale para os meses sem meta própria)."""
    __tablename__ = "metas"
    id = Column(Integer, primary_key=True)
    mes = Column(String(10), unique=True, nullable=False)
    valor = Column(Float, nullable=False)
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)


class TipoPalavra(Base):
    """Classificação do tipo de produto por palavra-chave na descrição (a 1ª que aparecer, pela prioridade).
    Só é usada quando o cadastro do item no SAP não traz o tipo."""
    __tablename__ = "tipos_palavras"
    id = Column(Integer, primary_key=True)
    prioridade = Column(Integer, nullable=False)
    palavra = Column(String(80), nullable=False)
    tipo = Column(String(60), nullable=False)


class Config(Base):
    """Configurações do portal (chave -> JSON): limite de compra em excesso, faixas dos indicadores, e-mail, conexão SAP."""
    __tablename__ = "config"
    chave = Column(String(60), primary_key=True)
    valor = Column(Text, nullable=False, default="{}")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)


class Pendencia(Base):
    """Pendência com responsável e prazo (cobrar cliente, confirmar data com fornecedor, decidir prioridade...)."""
    __tablename__ = "pendencias"
    id = Column(Integer, primary_key=True)
    titulo = Column(String(200), nullable=False)
    descricao = Column(Text, default="")
    cliente = Column(String(120), default="")            # nome do cliente (ou vazio = geral)
    referencia = Column(String(200), default="")         # pedido / insumo / PC a que se refere
    perfil_responsavel = Column(String(20), default="")  # PCP / COMPRADOR / PLANEJADOR / GESTOR
    responsavel_id = Column(ForeignKey("usuarios.id"))
    prazo = Column(Date)
    status = Column(String(20), default="ABERTA", nullable=False)   # ABERTA / CONCLUÍDA / CANCELADA
    solucao = Column(Text, default="")
    criado_por = Column(ForeignKey("usuarios.id"))
    criado_em = Column(DateTime, default=agora)
    concluido_em = Column(DateTime)


class EstoqueSeguranca(Base):
    """Estoque de segurança por insumo (código do item). Sem linha aqui = usa o estoque mínimo do cadastro do SAP."""
    __tablename__ = "estoque_seguranca"
    codigo = Column(String(40), primary_key=True)
    quantidade = Column(Float, nullable=False)
    observacao = Column(Text, default="")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora, onupdate=agora)


class AvisoLido(Base):
    """Avisos da central que o usuário já marcou como lidos (a chave identifica o aviso)."""
    __tablename__ = "avisos_lidos"
    usuario_id = Column(ForeignKey("usuarios.id", ondelete="CASCADE"), primary_key=True)
    chave = Column(String(200), primary_key=True)
    quando = Column(DateTime, default=agora)


class SincronizacaoSAP(Base):
    """Histórico das buscas automáticas no SAP (Service Layer / HANA)."""
    __tablename__ = "sincronizacoes_sap"
    id = Column(Integer, primary_key=True)
    inicio = Column(DateTime, default=agora, index=True)
    fim = Column(DateTime)
    origem = Column(String(20), default="AGENDADA")       # AGENDADA / MANUAL / TESTE
    status = Column(String(20), default="RODANDO")        # RODANDO / OK / ERRO
    mensagem = Column(Text, default="")
    linhas = Column(Text, default="")                     # JSON: linhas lidas por aba
    importacao_id = Column(Integer)
    usuario_id = Column(ForeignKey("usuarios.id"))


class ImpactoHistorico(Base):
    """Histórico do impacto de cada mudança gravada (prioridade, data manual, situação, prazo, programação do PCP, ajuste
    de pedido de compra, simulação gravada): quem, quando, o quê, motivo e as linhas — de qualquer cliente — que pioraram
    ou melhoraram (antes → depois)."""
    __tablename__ = "impactos_historico"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    acao = Column(String(30), nullable=False)          # PRIORIDADE / DATA MANUAL / SITUAÇÃO / PRAZO / PROGRAMADO / REPROGRAMADO / REMOVIDO / PEDIDO DE COMPRA / SIMULAÇÃO
    cliente_id = Column(ForeignKey("clientes.id", ondelete="SET NULL"), index=True)
    cliente = Column(String(120), default="")          # cliente da linha alterada
    pa = Column(String(40), default="")
    pedido = Column(String(120), default="")
    descricao = Column(Text, default="")               # o que mudou, em texto claro
    motivo = Column(String(80), default="")
    observacao = Column(Text, default="")
    n_pioraram = Column(Integer, default=0)
    n_melhoraram = Column(Integer, default=0)
    clientes_afetados = Column(Text, default="")       # clientes com linha que piorou (separados por "; ")
    afeta_outro_cliente = Column(Boolean, default=False)
    dados = Column(Text, default="{}")                 # JSON: alvo (antes/depois), pioraram, melhoraram


class MaterialEstado(Base):
    """Foto atual do material de cada linha de pedido (R4). chave = cliente|pa|pedido|entrega|ocorrência."""
    __tablename__ = "material_estado"
    chave = Column(String(300), primary_key=True)
    cliente = Column(String(120), default="")
    pa = Column(String(40), nullable=False)
    pedido = Column(String(60), default="")
    entrega_pdv = Column(Date)
    ocorrencia = Column(Integer, default=1)
    situacao = Column(String(20), nullable=False)        # EM CASA / COMPLETO COM PC / INCOMPLETO / PRODUZIDO
    completo_em = Column(Date)                           # data em que o material fica completo (PC); hoje quando em casa
    completo_desde = Column(DateTime)                    # desde quando está EM CASA (vazio quando não está)
    insumos = Column(Text, default="{}")                 # {insumo: falta} da última foto (para achar a causa)
    atualizado = Column(DateTime, default=agora)


class TarefaEstado(Base):
    """Minhas tarefas: estado de uma tarefa automática (a chave é a do aviso — muda quando a situação muda).
    Compartilhado pelo perfil: quando um comprador marca feita, sai para os outros compradores também."""
    __tablename__ = "tarefas_estado"
    chave = Column(String(200), primary_key=True)
    tipo = Column(String(30), default="")
    titulo = Column(String(300), default="")
    detalhe = Column(Text, default="")
    tela = Column(String(120), default="")
    cliente = Column(String(200), default="")
    primeira_vez = Column(DateTime, default=agora)
    status = Column(String(20), default="ABERTA")       # ABERTA / FEITA / ADIADA
    adiar_ate = Column(Date)
    responsavel_id = Column(ForeignKey("usuarios.id"))   # passada para uma pessoa
    feita_carga = Column(Integer)                        # id da carga SAP quando foi marcada feita (volta numa carga nova)
    observacao = Column(Text, default="")
    atualizado_por = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime)


class TarefaEvento(Base):
    """Histórico das tarefas (automáticas e manuais): feita, adiada, passada, voltou, reaberta — quem, quando, observação."""
    __tablename__ = "tarefas_eventos"
    id = Column(Integer, primary_key=True)
    chave = Column(String(200), index=True, nullable=False)   # chave da tarefa automática ou "PEND|<id>" da manual
    titulo = Column(String(300), default="")
    acao = Column(String(20), nullable=False)
    usuario_id = Column(ForeignKey("usuarios.id"))
    para_id = Column(ForeignKey("usuarios.id"))
    ate = Column(Date)
    observacao = Column(Text, default="")
    quando = Column(DateTime, default=agora, index=True)


class MaterialEvento(Base):
    """Histórico do material (R4): ficou completo, perdeu o material, mudou a previsão — quando, por quê e quem."""
    __tablename__ = "material_eventos"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    chave = Column(String(300), index=True, nullable=False)
    cliente = Column(String(120), default="")
    pa = Column(String(40), nullable=False)
    pedido = Column(String(60), default="")
    entrega_pdv = Column(Date)
    ocorrencia = Column(Integer, default=1)
    evento = Column(String(40), nullable=False)
    situacao_de = Column(String(20), default="")
    situacao_para = Column(String(20), nullable=False)
    completo_em_de = Column(Date)
    completo_em_para = Column(Date)
    causa = Column(Text, default="")
    origem = Column(String(40), default="")              # CARGA SAP / PRIORIDADE / PROGRAMADO / PEDIDO DE COMPRA / SIMULAÇÃO…
    usuario_id = Column(ForeignKey("usuarios.id"))
    categoria = Column(String(60), default="")           # WEB47: a causa principal (PRIORIDADE DE OUTRO CLIENTE, LOTE VENCIDO…)
    dados = Column(Text, default="")                     # WEB47: JSON — categorias, quem passou na frente, insumos, lotes, causa sem dados de outro cliente


class Cenario(Base):
    """Cenário de pedidos novos ("Posso atender?" — 03/12/2026): os pedidos de venda que o planejador quer lançar (PO do
    cliente dividida entre os CNPJs do grupo, filial da Lipson, PA, data) e as mudanças de prioridade, com o resultado.
    Gravar guarda uma FOTO imutável (CenarioFoto); recalcular depois guarda outra — o histórico dos impactos."""
    __tablename__ = "cenarios"
    id = Column(Integer, primary_key=True)
    nome = Column(String(200), nullable=False)
    usuario_id = Column(ForeignKey("usuarios.id"))
    criado_em = Column(DateTime, default=agora, index=True)
    atualizado_em = Column(DateTime, default=agora)
    situacao = Column(String(30), default="GRAVADO")    # GRAVADO / AGUARDANDO CUSTOS / PRONTO PARA O SAP / LANÇADO NO SAP / DESCARTADO
    dados = Column(Text, default="{}")                  # JSON: {pedidos: [...], prioridades: [...]}
    carga_id = Column(Integer)                          # carga SAP usada no último cálculo
    observacao = Column(Text, default="")


class CenarioFoto(Base):
    """Foto imutável do resultado de um cenário (quando foi gravado ou recalculado): datas, preços, faltas e impactos."""
    __tablename__ = "cenarios_fotos"
    id = Column(Integer, primary_key=True)
    cenario_id = Column(ForeignKey("cenarios.id", ondelete="CASCADE"), index=True, nullable=False)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    motivo = Column(String(40), default="GRAVADO")      # GRAVADO / RECALCULADO / NOVA CARGA
    carga_id = Column(Integer)
    resumo = Column(Text, default="")                   # frase curta para o histórico
    resultado = Column(Text, default="{}")              # JSON completo do cálculo naquele momento


class PrecoCustos(Base):
    """Preço do PA por estado (UF) informado por Custos quando não há nota faturada (mesmo CNPJ ou mesmo estado no grupo).
    Cada mudança é uma linha nova (histórico); vale a mais recente de (PA, UF, grupo)."""
    __tablename__ = "precos_custos"
    id = Column(Integer, primary_key=True)
    pa = Column(String(40), nullable=False, index=True)
    uf = Column(String(2), nullable=False)
    grupo = Column(String(20), default="")              # grupo econômico do cliente ("" = vale para qualquer cliente)
    preco = Column(Float, nullable=False)
    observacao = Column(Text, default="")
    usuario_id = Column(ForeignKey("usuarios.id"))
    quando = Column(DateTime, default=agora, index=True)


class PoCliente(Base):
    """PO do cliente (volume total e lote mínimo) — PROVISÓRIO até a descoberta da TI dizer em que campo do SAP ficam o
    volume pendente da PO e o lote mínimo. O planejador informa; o portal compara com os pedidos de venda lançados."""
    __tablename__ = "pos_cliente"
    id = Column(Integer, primary_key=True)
    grupo = Column(String(20), nullable=False, index=True)
    po = Column(String(80), nullable=False)
    pa = Column(String(40), default="")
    volume = Column(Float)
    lote_minimo = Column(Float)
    observacao = Column(Text, default="")
    usuario_id = Column(ForeignKey("usuarios.id"))
    atualizado_em = Column(DateTime, default=agora)


class CompraDecisao(Base):
    """Decisão do comprador sobre uma sugestão de compra (COMPRAR / ANTECIPAR): o que o portal sugeriu, o que ele decidiu,
    o motivo (obrigatório quando diferente da sugestão) e a PROVA DA DEMANDA (pedidos de venda e PAs que geraram a
    necessidade naquele momento). Histórico: cada decisão é uma linha nova."""
    __tablename__ = "compras_decisoes"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    chave = Column(String(200), index=True, nullable=False)
    carga_id = Column(Integer)
    tipo = Column(String(30), default="")
    item = Column(String(60), default="")
    conta = Column(String(80), default="")
    sugerido = Column(Float)
    decidido = Column(Float)
    decisao = Column(String(30), nullable=False)        # COMPRAR COMO SUGERIDO / COMPRAR OUTRA QUANTIDADE / NÃO COMPRAR / JÁ COMPRADO
    motivo = Column(String(120), default="")
    observacao = Column(Text, default="")
    fornecedor = Column(String(200), default="")
    pc = Column(String(40), default="")                 # nº do PC no SAP, quando já existir
    demanda = Column(Text, default="[]")                # JSON: linhas (cliente, pedido, PA, data, quantidade) que justificam


class CompraCarrinho(Base):
    """PORTAL DE COMPRAS — item no carrinho de um usuário (um por insumo × estoque). dados = JSON com quantidade, entregas,
    fornecedor, preço, motivo/observação e a foto da demanda (pedidos que justificam) do momento em que entrou."""
    __tablename__ = "compras_carrinho"
    id = Column(Integer, primary_key=True)
    usuario_id = Column(ForeignKey("usuarios.id"), index=True, nullable=False)
    conta = Column(String(80), nullable=False)
    dados = Column(Text, default="{}")
    criado_em = Column(DateTime, default=agora)
    atualizado_em = Column(DateTime, default=agora)
    __table_args__ = (UniqueConstraint("usuario_id", "conta", name="uq_carrinho_usuario_conta"),)


class PCFoto(Base):
    """WEB45 — o PORQUÊ de cada pedido de compra: a foto tirada na 1ª carga em que o portal viu o PC (aberto no SAP):
    a falta do insumo naquele dia e os pedidos de venda que ele passou a cobrir. PC feito pelo portal liga ao pedido do
    portal (que tem a foto completa da compra). Nunca é apagada."""
    __tablename__ = "pc_fotos"
    id = Column(Integer, primary_key=True)
    numero = Column(String(30), index=True, nullable=False)
    conta = Column(String(80), index=True, nullable=False)
    carga_id = Column(Integer)
    data_base = Column(Date)
    quando = Column(DateTime, default=agora)
    origem = Column(String(20), default="SAP")          # SAP (lançado direto no SAP) / PORTAL
    portal_pedido_id = Column(Integer)
    quantidade = Column(Float, default=0.0)
    fornecedor = Column(String(200), default="")
    entrega = Column(Date)
    dados = Column(Text, default="{}")                  # JSON: falta, estoque, outros PCs, cobertura (pedidos de venda)


class PCEvento(Base):
    """WEB47 — a vida de cada pedido de compra, carga a carga: entrou, a data de entrega mudou, a quantidade mudou, saiu
    (recebido, cancelado ou fechado no SAP) e os ajustes feitos no portal. Nunca é apagado."""
    __tablename__ = "pc_eventos"
    id = Column(Integer, primary_key=True)
    numero = Column(String(30), index=True, nullable=False)
    conta = Column(String(80), index=True, nullable=False)
    carga_id = Column(Integer)
    data_base = Column(Date)
    quando = Column(DateTime, default=agora)
    evento = Column(String(40), nullable=False)          # ENTROU / DATA MUDOU / QUANTIDADE MUDOU / SAIU / AJUSTE NO PORTAL
    de = Column(String(60), default="")
    para = Column(String(60), default="")
    detalhe = Column(Text, default="")
    usuario_id = Column(Integer)


class Contrato(Base):
    """WEB52: contrato com fornecedor (o Acordo global do SAP não é usado na Lipson). Exclusivo = só pode comprar dele na
    validade; o volume de cada item é acompanhado no relatório do contrato. O PDF do contrato fica anexado."""
    __tablename__ = "contratos"
    id = Column(Integer, primary_key=True)
    numero = Column(String(60), nullable=False)
    cod_fornecedor = Column(String(30), nullable=False)
    nome_fornecedor = Column(String(200))
    dono = Column(String(120), nullable=False, default="LIPSON")     # LIPSON ou nome do cliente
    inicio = Column(Date, nullable=False)
    fim = Column(Date, nullable=False)
    exclusivo = Column(Boolean, default=True, nullable=False)
    observacao = Column(Text)
    ativo = Column(Boolean, default=True, nullable=False)
    anexo_nome = Column(String(200))
    anexo = Column(LargeBinary)
    criado_por = Column(ForeignKey("usuarios.id"))
    criado_em = Column(DateTime, default=agora)
    itens = relationship("ContratoItem", cascade="all, delete-orphan", lazy="selectin", order_by="ContratoItem.item")


class ContratoItem(Base):
    __tablename__ = "contrato_itens"
    id = Column(Integer, primary_key=True)
    contrato_id = Column(ForeignKey("contratos.id", ondelete="CASCADE"), nullable=False, index=True)
    item = Column(String(50), nullable=False)
    volume = Column(Float, nullable=False)              # na unidade de estoque
    preco = Column(Float)
    moeda = Column(String(5))


class FamiliaEquivalencia(Base):
    """WEB52: valor do cadastro do item no SAP (Descrição A, Descrição C, SubGrupo) -> valor padronizado da família.
    O Administrador aprova (tela Famílias de produto); o histórico fica na auditoria."""
    __tablename__ = "familia_equivalencias"
    id = Column(Integer, primary_key=True)
    campo = Column(String(20), nullable=False)          # a / c / subgrupo
    valor_sap = Column(String(120), nullable=False)
    padrao = Column(String(120), nullable=False)
    usuario_id = Column(ForeignKey("usuarios.id"))
    criado_em = Column(DateTime, default=agora)


class PVEvento(Base):
    """WEB50 — a vida de cada linha de pedido de venda, carga a carga (chave do SAP = DocEntry + linha do PV): entrou, a data
    de entrega mudou, a quantidade mudou, saiu (faturado ou cancelado) e a programação do PCP mantida quando a entrega mudou.
    Nunca é apagado."""
    __tablename__ = "pv_eventos"
    id = Column(Integer, primary_key=True)
    cliente_id = Column(Integer, index=True)
    cliente = Column(String(120), default="")
    pa = Column(String(40), index=True, default="")
    pedido = Column(String(120), index=True, default="")     # pedido do cliente (como aparece no portal)
    ped_lipson = Column(String(30), index=True, default="")  # número do pedido de venda no SAP
    linha = Column(String(10), default="")                   # linha do pedido de venda no SAP
    carga_id = Column(Integer)
    data_base = Column(Date)
    quando = Column(DateTime, default=agora, index=True)
    evento = Column(String(40), nullable=False)              # ENTROU / DATA MUDOU / QUANTIDADE MUDOU / SAIU / FATURADO / PROGRAMAÇÃO MANTIDA
    de = Column(String(60), default="")
    para = Column(String(60), default="")
    detalhe = Column(Text, default="")


class PedidoCompraPortal(Base):
    """PORTAL DE COMPRAS — pedido de compra montado no portal (um por fornecedor × fábrica). situacao: RASCUNHO (gravação no
    SAP desligada), GRAVADO NO SAP, ERRO NO SAP, CANCELADO. dados = JSON com as linhas, a demanda de cada linha (por que
    comprou), as checagens e a resposta do SAP (itens recusados). Nunca é apagado (histórico)."""
    __tablename__ = "compras_pedidos_portal"
    id = Column(Integer, primary_key=True)
    criado_em = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    cod_fornecedor = Column(String(30), default="")
    fornecedor = Column(String(200), default="")
    filial = Column(String(2), default="")
    situacao = Column(String(30), default="RASCUNHO", index=True)
    numero_sap = Column(String(30), default="")
    doc_entry = Column(String(30), default="")
    total = Column(Float, default=0.0)
    mensagem = Column(Text, default="")
    dados = Column(Text, default="{}")
    carga_id = Column(Integer)


class EnvioPedidoCompra(Base):
    """Registro de envio do PC ao fornecedor por e-mail: quem enviou, para quem, dia e hora, e se deu certo."""
    __tablename__ = "compras_envios"
    id = Column(Integer, primary_key=True)
    pedido_id = Column(ForeignKey("compras_pedidos_portal.id"), index=True, nullable=False)
    usuario_id = Column(ForeignKey("usuarios.id"))
    quando = Column(DateTime, default=agora, index=True)
    para = Column(Text, default="")
    copia = Column(Text, default="")
    assunto = Column(String(300), default="")
    ok = Column(Boolean, default=False)
    mensagem = Column(Text, default="")


class CompraEvento(Base):
    """WEB44 — HISTÓRICO IMUTÁVEL de toda ação de compra (regra do Guilherme: nunca perder). Cada evento grava a FOTO
    completa do momento: demanda (pedidos/clientes/PAs), estoque, PCs abertos, sugestão, todas as negociações do RFA com
    câmbio e conversão, a negociação escolhida, o cenário, a quantidade, o motivo e quem fez. Só INSERT: gatilhos no banco
    recusam UPDATE e DELETE (ver criar_tabelas)."""
    __tablename__ = "compras_eventos"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    usuario_nome = Column(String(120), default="")
    acao = Column(String(40), nullable=False, index=True)    # CARRINHO_INCLUIR / CARRINHO_ALTERAR / CARRINHO_TIRAR / PC_GERADO / ...
    conta = Column(String(80), default="", index=True)
    item = Column(String(60), default="", index=True)
    dono = Column(String(120), default="", index=True)
    pedido_id = Column(Integer)
    carga_id = Column(Integer)
    quantidade = Column(Float)
    sugerido = Column(Float)
    moeda = Column(String(10), default="")
    valor = Column(Float)
    valor_brl = Column(Float)
    fornecedor = Column(String(200), default="")
    motivo = Column(String(120), default="")
    resumo = Column(Text, default="")
    foto = Column(Text, default="{}")                        # JSON: o contexto inteiro do momento


class RFAAlteracao(Base):
    """WEB44 — histórico IMUTÁVEL de alteração de linha do RFA feita pelo portal (de → para, quem, quando, resultado no
    SAP). Só INSERT (gatilhos recusam UPDATE e DELETE)."""
    __tablename__ = "rfa_alteracoes"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    usuario_nome = Column(String(120), default="")
    tabela = Column(String(20), default="")                  # LIPSON (@ASPS_PLS) / CLIENTE (@ASPS_PLC)
    code = Column(String(60), default="", index=True)
    linha = Column(String(20), default="")
    item = Column(String(60), default="", index=True)
    dono = Column(String(120), default="")
    campo = Column(String(40), default="")
    de = Column(String(200), default="")
    para = Column(String(200), default="")
    motivo = Column(String(300), default="")
    situacao = Column(String(30), default="")                # GRAVADO NO SAP / ERRO NO SAP / SÓ NO PORTAL (gravação desligada)
    mensagem = Column(Text, default="")


TABELAS_IMUTAVEIS = ("compras_eventos", "rfa_alteracoes")


class Auditoria(Base):
    __tablename__ = "auditoria"
    id = Column(Integer, primary_key=True)
    quando = Column(DateTime, default=agora, index=True)
    usuario_id = Column(ForeignKey("usuarios.id"))
    cliente_id = Column(ForeignKey("clientes.id"))
    acao = Column(String(60), nullable=False)
    detalhe = Column(Text)


def _aplicar_aspas_hana():
    """No SAP HANA, identificadores minúsculos criados entre aspas ("clientes", "id"...) precisam ser sempre citados."""
    for tbl in Base.metadata.tables.values():
        tbl.name = quoted_name(str(tbl.name), quote=True)
        for col in tbl.columns:
            col.name = quoted_name(str(col.name), quote=True)


if USANDO_HANA:
    _aplicar_aspas_hana()


def criar_tabelas():
    if USANDO_HANA:
        # As tabelas e triggers do SAP HANA já foram criadas pelo DDL_PORTAL_HANA.sql no schema SPSPortalMateriais
        return
    Base.metadata.create_all(engine)
    _migrar()
    _imutaveis()


def _imutaveis():
    """Gatilhos que recusam UPDATE e DELETE nas tabelas de histórico de compra (SQLite e PostgreSQL)."""
    from sqlalchemy import text
    with engine.begin() as con:
        for t in TABELAS_IMUTAVEIS:
            if engine.dialect.name == "sqlite":
                for op in ("UPDATE", "DELETE"):
                    con.execute(text(f"CREATE TRIGGER IF NOT EXISTS trg_{t}_sem_{op.lower()} BEFORE {op} ON {t} "
                                     f"BEGIN SELECT RAISE(ABORT, 'histórico de compra não pode ser alterado nem apagado'); END"))
                # INSERT OR REPLACE apaga a linha antiga sem disparar o gatilho de DELETE: recusa inserir com um id que já existe
                con.execute(text(f"CREATE TRIGGER IF NOT EXISTS trg_{t}_sem_replace BEFORE INSERT ON {t} WHEN EXISTS (SELECT 1 FROM {t} WHERE id = NEW.id) "
                                 f"BEGIN SELECT RAISE(ABORT, 'histórico de compra não pode ser alterado nem apagado'); END"))
            elif engine.dialect.name == "postgresql":
                con.execute(text("CREATE OR REPLACE FUNCTION portal_historico_imutavel() RETURNS trigger AS $$ BEGIN "
                                 "RAISE EXCEPTION 'histórico de compra não pode ser alterado nem apagado'; END; $$ LANGUAGE plpgsql"))
                con.execute(text(f"DROP TRIGGER IF EXISTS trg_{t}_imutavel ON {t}"))
                con.execute(text(f"CREATE TRIGGER trg_{t}_imutavel BEFORE UPDATE OR DELETE ON {t} "
                                 f"FOR EACH ROW EXECUTE FUNCTION portal_historico_imutavel()"))


def _migrar():
    """Colunas novas em tabelas que já existem (bancos criados por versões anteriores do portal)."""
    from sqlalchemy import inspect, text
    novas = {"ajustes_insumo": [("codigo_cliente", "VARCHAR(60)")], "clientes": [("grupo_economico", "VARCHAR(20)")],
             "usuarios": [("email", "VARCHAR(200)"), ("recebe_email", "BOOLEAN"), ("codigo_sap", "VARCHAR(20)"), ("sessao_versao", "INTEGER")],
             "programacoes": [("data_inicio", "DATE")], "decisoes_pa": [("prioridade_geral", "FLOAT")],
             "programacoes_historico": [("ops", "VARCHAR(200)"), ("sap", "VARCHAR(300)")],
             "material_eventos": [("categoria", "VARCHAR(60)"), ("dados", "TEXT")]}
    insp = inspect(engine)
    with engine.begin() as con:
        for tabela, cols in novas.items():
            if tabela not in insp.get_table_names():
                continue
            existentes = {c["name"] for c in insp.get_columns(tabela)}
            for nome, tipo in cols:
                if nome not in existentes:
                    con.execute(text(f"ALTER TABLE {tabela} ADD COLUMN {nome} {tipo}"))


def ler_config(s, chave: str, padrao=None):
    import json as _j
    c = s.get(Config, chave)
    if c is None:
        return padrao
    try:
        return _j.loads(c.valor)
    except ValueError:
        return padrao


def gravar_config(s, chave: str, valor, usuario_id=None):
    import json as _j
    c = s.get(Config, chave)
    if c is None:
        c = Config(chave=chave)
        s.add(c)
    c.valor = _j.dumps(valor, ensure_ascii=False, default=str)
    c.atualizado_por = usuario_id
