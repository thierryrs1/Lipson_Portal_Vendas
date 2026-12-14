"""Motor de cálculo da carteira — réplica fiel da GESTAO_PEDIDOS v9/v10.

Datas são tratadas como número serial do Excel (int) para reproduzir exatamente
as comparações da planilha. Use serial_to_date / date_to_serial nas bordas.

Fonte de cada regra: abas ocultas CARTEIRA, CALC, CHAVES, PC_BASE da v9.
"""
from __future__ import annotations

import dataclasses

import datetime as _dt
from dataclasses import dataclass, field
from typing import Optional

SEM_DATA = 2958465      # "sem data" (9999-12-31 no Excel)
SEM_PREVISAO = 2958464  # "sem previsão" (falta comprar e não há lead time)
FORA_DA_CONTA = ("PRODUZIDO", "PRODUZINDO", "REPROVADO")
_EPOCH = _dt.date(1899, 12, 30)


def date_to_serial(d) -> int:
    if d is None or d == "":
        return 0
    if isinstance(d, _dt.datetime):
        d = d.date()
    return (d - _EPOCH).days


def serial_to_date(n: int) -> Optional[_dt.date]:
    if not n or n >= SEM_PREVISAO:
        return None
    return _EPOCH + _dt.timedelta(days=int(n))


# ---------------------------------------------------------------- entradas
TOL = 1e-6          # tolerância: 6 casas decimais (Guilherme, 04/12/2026) — abaixo disso é resíduo de arredondamento, não falta


@dataclass
class LinhaGeral:            # 1 linha da GERAL (DADOS)
    pa: str
    pa_desc: str
    pa_qtde: float
    ordem_pa: int
    grupo: str
    codigo: str
    descricao: str
    um: str
    deposito: str
    necessidade: float
    estoque: float
    empenho: float
    disponivel: float
    saldo_falta: float
    compras: float
    detalhes_compras: str
    usado_em: str


@dataclass
class LinhaPDV:
    pedido: object
    pa: str
    descricao: str
    quantidade: float
    entrega: int             # serial (0 = em branco)


@dataclass
class DecisaoPA:             # colunas laranja do PAINEL
    data_manual: Optional[int] = None
    prioridade: Optional[float] = None
    prioridade_geral: Optional[float] = None      # PCP/Gestor: passa na frente de outros clientes (com motivo)
    situacao: str = "A PRODUZIR"
    lt_producao: Optional[int] = None
    observacao: str = ""


@dataclass
class AjustePC:              # lado direito de PEDIDOS DE COMPRA
    codigo: str
    numero: str = ""         # vazio = inclusão "MANUAL"
    quantidade: Optional[float] = None
    data: Optional[int] = None
    observacao: str = ""


@dataclass
class Entrada:
    geral: list[LinhaGeral]
    pdv: list[LinhaPDV]
    hoje: int
    lt_producao_padrao: int = 30
    lead_time: dict[str, float] = field(default_factory=dict)   # código -> dias
    ignorar: set[str] = field(default_factory=set)
    # decisões por "ordem PA" (chave interna da carteira); o portal traduz a
    # identidade PA + pedido + entrega para esta chave antes de chamar o motor
    decisoes: dict[int, DecisaoPA] = field(default_factory=dict)
    ajustes_pc: list[AjustePC] = field(default_factory=list)
    codigo_cliente: dict[str, str] = field(default_factory=dict)  # código Lipson -> código do insumo no cliente
    lt_por_ordem: dict[int, int] = field(default_factory=dict)    # carga SAP: prazo do cliente da linha (sem decisão manual)
    cliente_por_ordem: dict[int, str] = field(default_factory=dict)  # carga SAP: prioridade só reordena dentro do cliente
    programado: dict[int, tuple] = field(default_factory=dict)    # PCP: ordem -> (data programada serial, exceção?)
    protegido: dict[int, tuple] = field(default_factory=dict)     # R8: ordem -> (desde, completo em serial) — linha já completa protege a MP
    protegido_todos: set = field(default_factory=set)              # R8: todas as linhas já completas (ativas ou não)
    criado: dict[int, int] = field(default_factory=dict)           # R8: ordem -> data (serial) em que o pedido de venda entrou
    # R8 (04/12/2026, Guilherme): a proteção vale SÓ nos insumos da LIPSON, compartilhados entre os clientes. None = sem a
    # informação do dono (planilha/carga antiga) → protege em todos, como antes.
    insumos_lipson: set | None = None
    # 04/12/2026 (Guilherme): na carga SAP a previsão calculada (dias corridos) que cair em sábado ou domingo vai para a
    # segunda-feira (igual ao SPS_VALID_DIA_UTIL do motor da SPS). A planilha não faz isso (False = igual à planilha).
    dia_util: bool = False


# ---------------------------------------------------------------- saídas
@dataclass
class PC:
    codigo: str
    numero: str
    qtd: float
    data: int
    qtd_orig: float
    data_orig: int
    origem: str              # SAP / SAP - ALTERADO / MANUAL


@dataclass
class PALinha:               # CARTEIRA + PAINEL
    ordem: int               # Ordem PA
    pa: str
    descricao: str
    qtde: float
    ocorrencia: int          # F
    entrega_pdv: Optional[int]
    pedido_cliente: object
    decisao: DecisaoPA
    entrega: Optional[int]   # J — entrega considerada
    lt: int                  # K
    data_insumos: Optional[int]  # L
    fora: bool               # O
    rank_sem_prio: int = 0   # R
    rank_com_prio: int = 0   # S (ordem de atendimento)
    rank_painel: int = 0     # U (posição no painel)
    # resultados
    insumos_em_falta: int = 0
    completos_em: object = None   # serial | "COMPLETOS" | "SEM PREVISÃO" | None
    previsao: Optional[int] = None
    atraso: Optional[int] = None
    situacao: str = ""
    o_que_falta: str = ""
    mensagem: str = ""


@dataclass
class CalcLinha:             # CALC (1 por linha da GERAL)
    idx: int
    pa_linha: PALinha
    g: LinhaGeral
    ignorado: bool
    nec: float               # F
    disp: float              # G
    data_nec: int            # H
    k: float = 0.0           # disponível + PCs até a data
    l: float = 0.0           # necessidade acumulada (com prioridade)
    m: float = 0.0           # saldo após
    n: float = 0.0           # falta
    o: int = 0               # data em que PC cobre
    ad: float = 0.0          # total de PCs
    ae: float = 0.0          # comprar
    af: int = 0              # insumo chega em
    # sem prioridade
    p: float = 0.0
    q: float = 0.0
    r: float = 0.0
    s: int = 0
    ag: float = 0.0
    ah: int = 0
    lead_time: Optional[float] = None
    status: str = ""
    w: Optional[float] = None
    x: int = 0
    msg_falta: str = ""      # U
    msg_v: str = ""          # V
    msg_ak: str = ""         # AK
    rank_ins: int = 0        # posição na fila DESTE insumo (carga SAP: regra R1 — ver calcular)
    l_r1: Optional[float] = None   # consumo acumulado pela regra R1 (carga SAP); None = usar a fila rank_ins
    l_dat: Optional[float] = None  # o mesmo acumulado só pela data (sem a troca da prioridade do cliente) — WEB45
    ord_dat: Optional[int] = None  # WEB51: posição na fila só pela data (R1)
    r1_troca: Optional[tuple] = None   # WEB51: (cliente, posição na prioridade) quando o cliente trocou a ordem dos PAs dele
    r1x: Optional[dict] = None     # WEB51: resultado do extrato do cliente que trocou (falta, comprar, chegada do PC, em casa)
    pos_motivo: str = ""     # por que está nesta posição (programado PCP / prioridade geral / prioridade do cliente / data)
    lib: int = 0             # PCP: data em que o material deste insumo está em casa (hoje = estoque; data do PC; SEM_DATA = falta comprar)
    pc_atrasado: bool = False  # PCP: o PC que completa já devia ter chegado (data < hoje) — não conta como "em casa"


# ---------------------------------------------------------------- utilidades
def parse_detalhes(txt: str) -> list[tuple[float, str, int]]:
    """'36.000-55363-02/11/2026, 12820.000-54968-15/10/2026' -> [(36.0,'55363',serial)].
    Ponto é DECIMAL (regra da procedure)."""
    out = []
    if not txt:
        return out
    for peca in str(txt).replace(", ", "|").split("|"):
        peca = peca.strip()
        if not peca:
            continue
        p1 = peca.find("-")
        p2 = peca.find("-", p1 + 1)
        qtxt, num, dtxt = peca[:p1], peca[p1 + 1:p2], peca[p2 + 1:p2 + 11]
        if "." in qtxt:
            ip, dp = qtxt.split(".", 1)
            qtd = float(ip or 0) + (float(dp) / 10 ** len(dp) if dp else 0)
        else:
            qtd = float(qtxt)
        d = _dt.date(int(dtxt[6:10]), int(dtxt[3:5]), int(dtxt[0:2]))
        out.append((qtd, num, date_to_serial(d)))
    return out


def fixed4(v: float) -> str:
    """FIXED(v;4) no Excel pt-BR: 5.150,0000"""
    s = f"{v:,.4f}"
    return s.replace(",", "X").replace(".", ",").replace("X", ".")


def fixed0(v: float) -> str:
    s = f"{v:,.0f}"
    return s.replace(",", ".")


def ddmm(n: int) -> str:
    d = serial_to_date(n) or (_EPOCH + _dt.timedelta(days=int(n)))
    return d.strftime("%d/%m")


def ddmmaaaa(n: int) -> str:
    d = _EPOCH + _dt.timedelta(days=int(n))
    return d.strftime("%d/%m/") + str(d.year)


# ---------------------------------------------------------------- motor
class Resultado:
    def __init__(self):
        self.carteira: list[PALinha] = []
        self.calc: list[CalcLinha] = []
        self.pcs: dict[str, list[PC]] = {}
        self.insumos: dict[str, dict] = {}
        self.hoje: int = 0
        self.protegidas: set = set()     # R8: linhas que usaram a vez protegida (já estavam completas e iam perder)


def _desde_ser(v):
    """Data (serial) em que a linha protegida ficou completa — prot[o] = ("dd/mm/aaaa", completo em)."""
    t = v[0] if isinstance(v, tuple) else v
    try:
        d, m, a = str(t).split("/")
        return date_to_serial(_dt.date(int(a), int(m), int(d)))
    except (ValueError, TypeError):
        return None


def _util(ent, serial: int) -> int:
    """Data calculada que cai em sábado ou domingo vai para a segunda-feira (só na carga SAP — ent.dia_util)."""
    if not getattr(ent, "dia_util", False):
        return serial
    wd = serial_to_date(serial).weekday()
    return serial + (2 if wd == 5 else 1 if wd == 6 else 0)


def _novo_para(ent, o_novo, o_prot, prot) -> bool:
    """R8 (03/12/2026): o pedido o_novo entrou DEPOIS que a linha o_prot ficou completa? Só contra esse a proteção vale.
    Sem a data de um dos dois, vale a regra anterior (protege)."""
    cr = getattr(ent, "criado", None) or {}
    c, d = cr.get(o_novo), _desde_ser(prot.get(o_prot)) if o_prot in prot else None
    return c is None or d is None or c > d


def _fila_do_insumo(linhas: list, ent) -> None:
    """Fila de UM insumo (c.rank_ins) e o porquê da posição (c.pos_motivo).

    Planilha (um cliente): a fila é a ordem de atendimento (rank_com_prio) — prioridade e depois a data.
    Carga SAP (vários clientes) — REGRA R1 (decisão de 02/12/2026):
      1. programado pelo PCP com material em casa; 2. programado contando com pedido de compra (pela data programada);
      3. prioridade GERAL (PCP/Gestor, com motivo) — a única que passa na frente de outro cliente;
      4. os demais pela DATA DE NECESSIDADE, de todos os clientes que usam o insumo. A prioridade do planejador só troca
         a ordem entre os PAs do MESMO cliente dentro das datas (da "vez") desse cliente NESTE insumo — nunca passa na
         frente de outro cliente. No insumo do estoque do cliente só ele usa, então vale a prioridade dele sem limite."""
    _dd = ddmm
    pls = {}
    for c in linhas:
        pls.setdefault(c.pa_linha.ordem, c.pa_linha)
    if not ent.cliente_por_ordem:
        for c in linhas:
            pl = c.pa_linha
            c.rank_ins = pl.rank_com_prio
            pr = pl.decisao.prioridade
            c.pos_motivo = "fora da conta" if pl.fora else (f"prioridade {pr:g}" if pr not in (None, "") else "data de necessidade")
        return
    dat = lambda pl: 99999 if pl.data_insumos is None else pl.data_insumos     # noqa: E731
    chave, motivo, grupos = {}, {}, {}
    for o, pl in pls.items():
        prog = ent.programado.get(o)
        pg = getattr(pl.decisao, "prioridade_geral", None)
        if pl.fora:
            chave[o], motivo[o] = (2, 0, dat(pl), o), "fora da conta"
        elif prog is not None:
            chave[o] = (0, 0 if not prog[1] else 1, prog[0], o)
            motivo[o] = f"programado pelo PCP ({_dd(prog[0])})" + (" contando com pedido de compra" if prog[1] else "")
        elif pg not in (None, ""):
            chave[o], motivo[o] = (0, 2, pg, dat(pl), o), f"prioridade geral {pg:g} (PCP/Gestor)"
        else:
            grupos.setdefault(ent.cliente_por_ordem.get(o, ""), []).append(pl)
    # R8 (02/12/2026): linha que JÁ ESTAVA com o material completo (em casa ou com PC) protege a MP — vai antes das que
    # ainda não estavam, mesmo que um pedido novo de outro cliente precise antes. Só programação do PCP e prioridade geral
    # passam na frente dela. A vez protegida é do cliente: a prioridade do planejador troca os PAs dele dentro das vezes dele.
    prot = getattr(ent, "protegido", None) or {}                    # protegidas ATIVAS (iam perder para quem não estava completo)
    todos_prot = getattr(ent, "protegido_todos", None) or set(prot)
    il = getattr(ent, "insumos_lipson", None)
    if il is not None and linhas and linhas[0].g.codigo not in il:
        prot = {}                                                    # R8 (04/12): insumo do cliente — sem proteção
    d_ativa = max((dat(pl) for pl in pls.values() if pl.ordem in prot), default=None)
    # quem não estava completo e precisa antes de uma protegida ativa espera ela (vai logo depois dela) — SÓ se entrou
    # depois que ela ficou completa (pedido novo). Pedido que já existia segue pela data. As protegidas continuam entre si
    # pela data (uma protegida não passa na frente de outra).
    _espera: dict = {}

    def bk(pl):
        if pl.ordem in todos_prot or d_ativa is None or dat(pl) >= d_ativa:
            return (1, 0, dat(pl))
        if pl.ordem not in _espera:
            # R8 (04/12): a proteção é entre clientes (insumo compartilhado) — linha do MESMO cliente não espera
            ds = [dat(q) for q in pls.values() if q.ordem in prot and dat(q) > dat(pl) and _novo_para(ent, pl.ordem, q.ordem, prot)
                  and ent.cliente_por_ordem.get(q.ordem) != ent.cliente_por_ordem.get(pl.ordem)]
            _espera[pl.ordem] = max(ds) if ds else None
        w = _espera[pl.ordem]
        return (1, 0, w + 0.5) if w is not None else (1, 0, dat(pl))
    for cli, lst in grupos.items():
        vezes = sorted(bk(pl) for pl in lst)
        fila = sorted(lst, key=lambda pl: (1000 if pl.decisao.prioridade in (None, "") else pl.decisao.prioridade, bk(pl), pl.ordem))
        for v, pl in zip(vezes, fila):
            d = v[2]
            chave[pl.ordem] = v + (dat(pl), pl.ordem)
            pr = pl.decisao.prioridade
            esperou = v[2] != dat(pl) and isinstance(v[2], float) and v[2] % 1 == 0.5
            if pr in (None, ""):
                if v == bk(pl):
                    if pl.ordem in prot:
                        _desde = prot[pl.ordem][0] if isinstance(prot.get(pl.ordem), tuple) else prot.get(pl.ordem)
                        motivo[pl.ordem] = (f"protegido — já estava com o material completo{(' desde ' + _desde) if _desde else ''}; "
                                            "pedido que entrou depois não passa na frente")
                    elif esperou:
                        motivo[pl.ordem] = "esperou um pedido de outro cliente que já estava com o material completo (protegido)"
                    else:
                        motivo[pl.ordem] = "data de necessidade" + (f" ({_dd(dat(pl))})" if dat(pl) < 99999 else "")
                else:
                    motivo[pl.ordem] = "cedeu a vez a um PA priorizado do mesmo cliente"
            elif v < bk(pl):
                motivo[pl.ordem] = f"prioridade {pr:g} do cliente — usa a vez de {_dd(int(d))} de outro PA do próprio cliente"
            else:
                motivo[pl.ordem] = f"prioridade {pr:g} do cliente"
    ordem = sorted(chave, key=lambda o: chave[o])
    pos = {o: i + 1 for i, o in enumerate(ordem)}
    # CONSUMO ACUMULADO (o que já saiu do estoque antes de cada linha). Para os OUTROS clientes, um cliente que priorizou
    # continua consumindo como se fosse pela data (as mesmas linhas, nas mesmas datas, com as mesmas quantidades) — assim a
    # prioridade dele nunca tira material de outro cliente, mesmo quando os PAs trocados têm quantidades diferentes.
    # Dentro do cliente, o que ele tem até cada vez vai primeiro para os priorizados.
    nec = {}
    for c in linhas:
        nec[c.pa_linha.ordem] = nec.get(c.pa_linha.ordem, 0.0) + c.nec
    ch_data = dict(chave)
    for cli, lst in grupos.items():
        for pl in lst:
            ch_data[pl.ordem] = bk(pl) + (dat(pl), pl.ordem)
    acum, l_data = 0.0, {}
    for o in sorted(ch_data, key=lambda o: ch_data[o]):
        acum += nec[o]
        l_data[o] = acum
    l_fix = dict(l_data)
    for cli, lst in grupos.items():
        por_data = sorted(lst, key=lambda pl: (bk(pl), pl.ordem))
        por_prio = sorted(lst, key=lambda pl: (1000 if pl.decisao.prioridade in (None, "") else pl.decisao.prioridade, bk(pl), pl.ordem))
        if [pl.ordem for pl in por_data] == [pl.ordem for pl in por_prio]:
            continue
        cd = cp = 0.0
        for a, b in zip(por_data, por_prio):
            cd += nec[a.ordem]
            cp += nec[b.ordem]
            l_fix[b.ordem] = l_data[a.ordem] - cd + cp
    # WEB51: quem trocou a ordem dentro do cliente e a posição de cada linha só pela data (para o extrato do cliente)
    pos_dat = {o: i for i, o in enumerate(sorted(ch_data, key=lambda o: ch_data[o]))}
    troca = {}
    for cli, lst in grupos.items():
        por_data = sorted(lst, key=lambda pl: (bk(pl), pl.ordem))
        por_prio = sorted(lst, key=lambda pl: (1000 if pl.decisao.prioridade in (None, "") else pl.decisao.prioridade, bk(pl), pl.ordem))
        if [pl.ordem for pl in por_data] != [pl.ordem for pl in por_prio]:
            for i, pl in enumerate(por_prio):
                troca[pl.ordem] = (cli, i)
    for c in linhas:
        o = c.pa_linha.ordem
        c.rank_ins, c.pos_motivo, c.l_r1, c.l_dat = pos[o], motivo[o], l_fix[o], l_data[o]
        c.ord_dat, c.r1_troca = pos_dat[o], troca.get(o)


def _extrato_r1(linhas, G: float, pcs, hoje: int) -> bool:
    """WEB51 (ok do Guilherme, 09/12): extrato do insumo para o cliente que trocou a ordem dos PAs (regra R1).
    1) Todas as linhas consomem pela data (estoque primeiro, depois os PCs pela data de chegada, depois a compra) —
       é o que a regra R1 garante para os OUTROS clientes: para eles nada muda.
    2) O que o cliente que trocou recebeu nas vezes dele (as mesmas quantidades, nas mesmas datas) é repassado aos PAs
       dele na ordem da prioridade: o priorizado pega primeiro.
    Assim a falta e a compra de cada PA somam exatamente o total do insumo (antes a conta pelo acumulado misturava a vez
    de um PA com a data de outro e sumia falta, e a diferença ia para um PA que estava na frente na fila).
    Marca c.r1x = falta, comprar, chegada do último PC usado e data em que o material está em casa."""
    trocadas = [c for c in linhas if c.r1_troca is not None and not (c.ignorado or c.pa_linha.fora)]
    if not trocadas:
        return False
    COMPRA = 10 ** 9
    ESTOQUE = -10 ** 9                     # estoque em casa: vale para qualquer data
    # fila de entradas: [quantidade, data, posição no extrato (acumulado), origem]
    fila = [[G, ESTOQUE, 0.0, "estoque"]] if G > TOL else []
    pos = max(G, 0.0)
    for p in sorted(pcs, key=lambda p: (p.data, p.numero)):
        if p.qtd > TOL:
            fila.append([p.qtd, p.data, pos, str(p.numero)])
            pos += p.qtd
    fila.append([float("inf"), COMPRA, pos, "comprar"])
    pedacos: dict[int, list] = {}
    i = 0
    for c in sorted(linhas, key=lambda c: (c.ord_dat if c.ord_dat is not None else 10 ** 9, c.idx)):
        q = 0.0 if (c.ignorado or c.pa_linha.fora) else c.nec
        lst = pedacos.setdefault(c.idx, [])
        while q > TOL:
            u = min(q, fila[i][0])
            lst.append((u, fila[i][1], fila[i][2], fila[i][3]))
            fila[i][0] -= u
            fila[i][2] += u
            q -= u
            if fila[i][0] <= TOL:
                i += 1
    por_cli: dict = {}
    for c in trocadas:
        por_cli.setdefault(c.r1_troca[0], []).append(c)
    for cli, cs in por_cli.items():
        pool = []
        for c in sorted(cs, key=lambda c: (c.ord_dat, c.idx)):
            pool.extend(list(x) for x in pedacos[c.idx])
        j = 0
        for c in sorted(cs, key=lambda c: (c.r1_troca[1], c.idx)):
            q, meus = c.nec, []
            while q > TOL and j < len(pool):
                u = min(q, pool[j][0])
                meus.append((u, pool[j][1], pool[j][2], pool[j][3]))
                pool[j][0] -= u
                pool[j][2] += u
                q -= u
                if pool[j][0] <= TOL:
                    j += 1
            comprar = sum(m[0] for m in meus if m[1] >= COMPRA)
            falta = sum(m[0] for m in meus if m[1] >= COMPRA or m[1] > c.data_nec)
            atras = [m[1] for m in meus if c.data_nec < m[1] < COMPRA]
            datas_pc = [m[1] for m in meus if ESTOQUE < m[1] < COMPRA]
            if comprar > TOL:
                lib, atrasado = SEM_DATA, False
            elif datas_pc:                 # PC com data de hoje ou vencida ainda não está em casa: no mínimo amanhã
                lib, atrasado = max(hoje + 1, max(datas_pc)), max(datas_pc) < hoje
            else:
                lib, atrasado = hoje, False
            # posição no extrato do último pedaço (equivale ao acumulado das outras linhas): textos de antecipação e saldo
            l_ext = max((m[2] + m[0] for m in meus), default=0.0)
            c.r1x = dict(n=falta if falta > TOL else 0.0, ae=comprar if comprar > TOL else 0.0,
                         o=max(atras) if atras else 0, lib=lib, pc_atrasado=atrasado, l=l_ext,
                         pecas=[dict(qtd=m[0], data=m[1], origem=m[3]) for m in meus])
    return True


def _ae_fecha_total(linhas) -> None:
    """WEB45 (ok do Guilherme, 08/12): na carga SAP o consumo acumulado de cada linha segue a regra R1 (cliente que
    priorizou consome nas vezes dele, como se fosse pela data). Com a troca dentro do cliente, a compra por linha
    (min(falta, acumulado − estoque − PCs)) deixava de somar o total que falta (ex.: 176,5 de 191,9). As linhas dos
    OUTROS clientes não mudam (regra R1: a prioridade de um cliente não mexe nos outros); a diferença para o total fica
    nas linhas do cliente que trocou a ordem (as de acumulado mexido), das últimas para as primeiras, dentro da falta de
    cada uma. Sem troca (planilha ou ninguém priorizou) nada muda."""
    ok = [c for c in linhas if c.n > 0]
    if not ok:
        return
    T = ok[0].disp + ok[0].ad
    alvo = max(0.0, max(c.l for c in linhas if not (c.ignorado or c.pa_linha.fora)) - T) if linhas else 0.0
    alvo = min(alvo, sum(c.n for c in ok))
    delta = alvo - sum(c.ae for c in ok)
    if abs(delta) <= TOL:
        return
    trocadas = [c for c in ok if c.l_dat is not None and abs(c.l - c.l_dat) > TOL]
    for grupo in (trocadas, ok):          # se as do cliente que trocou não bastarem, as demais (não deve acontecer)
        for c in sorted(grupo, key=lambda c: (c.l, c.rank_ins), reverse=True):
            if abs(delta) <= TOL:
                break
            if delta > 0:
                d = min(c.n - c.ae, delta)
            else:
                d = -min(c.ae, -delta)
            if abs(d) > TOL:
                c.ae += d
                delta -= d
    for c in linhas:
        if c.ae < TOL:
            c.ae = 0.0


def _calcular_uma(ent: Entrada) -> Resultado:
    res = Resultado()
    res.hoje = ent.hoje
    geral = ent.geral

    # ---------- CARTEIRA: 1 linha por Ordem PA (1..n, na ordem)
    primeiras: dict[int, LinhaGeral] = {}
    for g in geral:
        primeiras.setdefault(g.ordem_pa, g)
    ordens = sorted(primeiras)
    cont_pa_qtd: dict[tuple, int] = {}
    for o in ordens:
        g = primeiras[o]
        chave = (g.pa, g.pa_qtde)
        cont_pa_qtd[chave] = cont_pa_qtd.get(chave, 0) + 1
        f = cont_pa_qtd[chave]
        datas = sorted(p.entrega for p in ent.pdv if p.pa == g.pa and p.quantidade == g.pa_qtde)
        entrega_pdv = datas[f - 1] if f <= len(datas) else None
        pedido = None
        if entrega_pdv is not None:
            for p in ent.pdv:
                if p.pa == g.pa and p.quantidade == g.pa_qtde and p.entrega == entrega_pdv:
                    pedido = p.pedido
                    break
        dec = ent.decisoes.get(o, DecisaoPA())
        entrega = dec.data_manual if dec.data_manual else entrega_pdv
        lt = dec.lt_producao if dec.lt_producao not in (None, "") else ent.lt_por_ordem.get(o, ent.lt_producao_padrao)
        data_ins = entrega - lt if entrega is not None else None
        sit = dec.situacao or "A PRODUZIR"
        res.carteira.append(PALinha(
            ordem=o, pa=g.pa, descricao=g.pa_desc, qtde=g.pa_qtde, ocorrencia=f,
            entrega_pdv=entrega_pdv, pedido_cliente=pedido, decisao=dec,
            entrega=entrega, lt=lt, data_insumos=data_ins, fora=sit in FORA_DA_CONTA))

    # rankings (P, Q, T da CARTEIRA)
    def k_sem(c):
        return (1 if c.fora else 0) * 10**15 + (99999 if c.data_insumos is None else c.data_insumos) * 1000 + c.ordem

    def k_com_planilha(c):
        pr = c.decisao.prioridade
        return (1 if c.fora else 0) * 10**15 + (1000 if pr in (None, "") else pr) * 10**8 + \
            (99999 if c.data_insumos is None else c.data_insumos) * 1000 + c.ordem

    # carga SAP (vários clientes): a prioridade só troca a posição DENTRO do cliente — o PA priorizado herda a vez
    # (data) mais cedo daquele cliente; entre clientes manda a data. Programados pelo PCP vão à frente de todos.
    vez = {}
    if ent.cliente_por_ordem:
        grupos: dict[str, list] = {}
        for c in res.carteira:
            if not c.fora and c.ordem not in ent.programado:
                grupos.setdefault(ent.cliente_por_ordem.get(c.ordem, ""), []).append(c)
        prot = getattr(ent, "protegido", None) or {}
        bkc = lambda c: ((0, 3) if c.ordem in prot else (0, 4), 99999 if c.data_insumos is None else c.data_insumos)   # noqa: E731
        for lst in grupos.values():
            datas = sorted(bkc(c) for c in lst)
            fila = sorted(lst, key=lambda c: (1000 if c.decisao.prioridade in (None, "") else c.decisao.prioridade, bkc(c), c.ordem))
            for d, c in zip(datas, fila):
                vez[c.ordem] = d

    def k_com(c):
        if not ent.programado and not ent.cliente_por_ordem:
            return (k_com_planilha(c),)
        prog = ent.programado.get(c.ordem)
        if prog is not None and not c.fora and not prog[1]:
            return (0, 0, prog[0], c.ordem)          # programado com material em casa: reserva o estoque (frente da fila)
        if prog is not None and not c.fora:          # exceção (conta com pedido de compra): entra na fila pela data programada
            return (0, 1, prog[0], c.ordem)
        pg = getattr(c.decisao, "prioridade_geral", None)
        if pg not in (None, "") and not c.fora and ent.cliente_por_ordem:
            return (0, 2, pg, 99999 if c.data_insumos is None else c.data_insumos, c.ordem)   # prioridade geral (PCP/Gestor)
        if ent.cliente_por_ordem:
            if c.fora or c.ordem not in vez:
                return (1, 1, 99999 if c.data_insumos is None else c.data_insumos, c.ordem)
            v = vez[c.ordem]                         # R8: vez protegida (0, 3) antes das demais (0, 4), pela data
            return (v[0][0], v[0][1], v[1], c.ordem)
        return (1 if c.fora else 0, 1, k_com_planilha(c))

    def k_pnl(c):
        return (99999 if c.entrega_pdv is None else c.entrega_pdv) * 1000 + c.ordem

    for attr, fn in (("rank_sem_prio", k_sem), ("rank_com_prio", k_com), ("rank_painel", k_pnl)):
        vals = [fn(c) for c in res.carteira]
        for c, v in zip(res.carteira, vals):
            setattr(c, attr, sum(1 for x in vals if x < v) + 1)
    por_ordem = {c.ordem: c for c in res.carteira}

    # ---------- insumos (CHAVES): ordem de 1ª aparição, disponível por código|depósito
    codigos: list[str] = []
    disp: dict[str, float] = {}
    det_txt: dict[str, list[str]] = {}
    vistos: set = set()
    for g in geral:
        if g.codigo not in disp:
            codigos.append(g.codigo)
            disp[g.codigo] = 0.0
            det_txt[g.codigo] = []
        chave = (g.codigo, g.deposito)
        if chave not in vistos:
            vistos.add(chave)
            disp[g.codigo] += float(g.disponivel or 0)
            if (g.detalhes_compras or "") != "":
                det_txt[g.codigo].append(str(g.detalhes_compras))

    # ---------- PCs (PC_BASE): até 10 da GERAL por insumo + ajustes + manuais
    ajustes = {(a.codigo, str(a.numero)): a for a in ent.ajustes_pc if a.numero not in ("", None)}
    for cod in codigos:
        lst = []
        texto = ", ".join(det_txt[cod])
        for qtd, num, data in parse_detalhes(texto)[:10]:
            q, d = qtd, data
            a = ajustes.get((cod, num))
            if a is not None:
                if a.quantidade not in (None, ""):
                    q = a.quantidade
                if a.data not in (None, ""):
                    d = a.data
            origem = "SAP" if (q == qtd and d == data) else "SAP - ALTERADO"
            lst.append(PC(cod, num, q, d, qtd, data, origem))
        res.pcs[cod] = lst
    existentes = {(p.codigo, p.numero) for l in res.pcs.values() for p in l}
    for a in ent.ajustes_pc:
        num = str(a.numero) if a.numero not in ("", None) else "MANUAL"
        if a.codigo not in res.pcs or (a.codigo, num) in existentes:
            continue
        if a.quantidade in (None, "") or a.data in (None, ""):
            continue
        res.pcs[a.codigo].append(PC(a.codigo, num, float(a.quantidade), int(a.data),
                                    float(a.quantidade), int(a.data), "MANUAL"))

    # ---------- CALC
    calc: list[CalcLinha] = []
    for i, g in enumerate(geral):
        pl = por_ordem[g.ordem_pa]
        ign = g.codigo in ent.ignorar
        # GL FABRICADO (granel já feito): as matérias-primas (MP) desse PA já foram consumidas -> saem da conta
        gl_mp = (not pl.fora) and pl.decisao.situacao == "GL FABRICADO" and str(g.codigo).startswith("MP")
        nec = 0.0 if (ign or pl.fora or gl_mp) else float(g.necessidade or 0)
        h = SEM_DATA if pl.data_insumos is None else pl.data_insumos
        lt = ent.lead_time.get(g.codigo)
        calc.append(CalcLinha(idx=i, pa_linha=pl, g=g, ignorado=ign, nec=nec,
                              disp=disp[g.codigo], data_nec=h, lead_time=lt))
    res.calc = calc

    por_cod: dict[str, list[CalcLinha]] = {}
    for c in calc:
        por_cod.setdefault(c.g.codigo, []).append(c)

    hoje = ent.hoje
    for cod, linhas in por_cod.items():
        pcs = res.pcs.get(cod, [])
        tot_pc = sum(p.qtd for p in pcs)

        def pc_ate(dt):
            return sum(p.qtd for p in pcs if p.data <= dt)

        def data_cobre(alvo, g0):
            # WEB51: tolerância de ponto flutuante (10,900000000000006 × 10,9 dava "sem data" e PA sem previsão)
            cands = [p.data for p in pcs if g0 + pc_ate(p.data) >= alvo - 1e-9]
            return min(cands) if cands else SEM_DATA

        _fila_do_insumo(linhas, ent)
        for c in linhas:
            G = c.disp
            c.k = G + pc_ate(c.data_nec)
            c.ad = tot_pc
            # com prioridade (fila DESTE insumo — na carga SAP segue a regra R1; na planilha = rank_com_prio)
            jr = c.rank_ins
            c.l = c.l_r1 if c.l_r1 is not None else sum(x.nec for x in linhas if x.rank_ins <= jr)
            c.m = c.k - c.l
            ignorado_ou_fora = c.ignorado or c.pa_linha.fora
            c.n = 0.0 if ignorado_ou_fora else min(c.nec, max(0.0, c.l - c.k))
            if c.n < TOL:
                c.n = 0.0                    # resíduo de ponto flutuante (ex.: 1,8e-15 KG) não é falta
            c.ae = 0.0 if c.n == 0 else min(c.n, max(0.0, c.l - (G + c.ad)))
            if c.ae < TOL:
                c.ae = 0.0
        if any(c.l_r1 is not None for c in linhas):
            if linhas and _extrato_r1(linhas, linhas[0].disp, pcs, hoje):
                for c in linhas:              # WEB51: o cliente que trocou recebe o que ganhou nas vezes dele, pela prioridade
                    if c.r1x is not None:
                        c.n, c.ae, c.l = c.r1x["n"], c.r1x["ae"], c.r1x["l"]
                        c.m = c.k - c.l
            else:
                _ae_fecha_total(linhas)
        for c in linhas:
            G = c.disp
            ignorado_ou_fora = c.ignorado or c.pa_linha.fora
            if c.r1x is not None:
                c.o = c.r1x["o"] if c.n - c.ae > 0 else 0
            else:
                c.o = 0 if c.n - c.ae <= 0 else data_cobre(c.l - c.ae, G)
            if c.n == 0:
                c.af = 0
            elif c.ae == 0:
                c.af = c.o
            elif c.lead_time in (None, ""):
                c.af = SEM_PREVISAO
            else:
                c.af = max(c.o if c.n - c.ae > 0 else 0, hoje + int(c.lead_time))
            # PCP: quando o material deste PA está em casa (só estoque = hoje; senão, a chegada do PC que completa)
            if c.r1x is not None and not (ignorado_ou_fora or c.nec <= 0):
                c.lib, c.pc_atrasado = c.r1x["lib"], c.r1x["pc_atrasado"]
            elif ignorado_ou_fora or c.nec <= 0 or c.l <= G + 1e-9:
                c.lib = hoje
            else:
                cands = [p.data for p in pcs if G + pc_ate(p.data) >= c.l - 1e-9]
                # PC com data de hoje ou já vencida ainda NÃO está em casa: no mínimo amanhã, marcado como atrasado
                c.lib = max(hoje + 1, min(cands)) if cands else SEM_DATA
                c.pc_atrasado = bool(cands) and min(cands) < hoje
            # sem prioridade (I = rank_sem_prio)
            ir = c.pa_linha.rank_sem_prio
            c.p = sum(x.nec for x in linhas if x.pa_linha.rank_sem_prio <= ir)
            c.q = c.k - c.p
            c.r = 0.0 if ignorado_ou_fora else min(c.nec, max(0.0, c.p - c.k))
            c.ag = 0.0 if c.r == 0 else min(c.r, max(0.0, c.p - (G + c.ad)))
            c.s = 0 if c.r - c.ag <= 0 else data_cobre(c.p - c.ag, G)
            if c.r == 0:
                c.ah = 0
            elif c.ag == 0:
                c.ah = c.s
            elif c.lead_time in (None, ""):
                c.ah = SEM_PREVISAO
            else:
                c.ah = max(c.s if c.r - c.ag > 0 else 0, hoje + int(c.lead_time))

    # textos e ordenação por PA (T, U, V, W, X, AK)
    for c in calc:
        g, pl = c.g, c.pa_linha
        lt = c.lead_time
        if pl.fora:
            c.status = f"PA {pl.decisao.situacao} - fora da conta"
        elif pl.decisao.situacao == "GL FABRICADO" and str(g.codigo).startswith("MP"):
            c.status = "GL FABRICADO - MP já consumida"
        elif c.ignorado:
            c.status = "NÃO CONTROLADO"
        elif c.n == 0:
            c.status = "OK"
        elif c.ae == 0:
            c.status = "ATRASA - PC chega " + ddmm(c.o)
        elif c.n - c.ae > 0:
            c.status = "PC PARCIAL - COMPRAR"
        elif c.ad > 0:
            c.status = "PC INSUFICIENTE - COMPRAR"
        else:
            c.status = "SEM PC - COMPRAR"
        desc22 = (g.descricao or "")[:22]
        _cli = ent.codigo_cliente.get(g.codigo) or ""
        cod = f"{g.codigo} (cliente: {_cli})" if _cli else g.codigo
        if c.n == 0:
            c.msg_falta = ""
        else:
            t = f"• {cod} {desc22}: falta {fixed4(c.n)} {g.um}"
            if c.n - c.ae > 0:
                t += f" | PC cobre {fixed4(c.n - c.ae)} (chega {ddmm(c.o)})"
            if c.ae > 0 and c.n - c.ae == 0 and c.ad > 0:
                t += " | pedidos existentes já usados por PAs atendidos antes"
            if c.ae > 0:
                t += f" | COMPRAR {fixed4(c.ae)}"
                if lt in (None, ""):
                    t += " (sem lead time cadastrado)"
                else:
                    t += f" (lead time {_num(lt)} d, se pedir hoje chega {ddmm(hoje + int(lt))})"
            c.msg_falta = t
        if c.n > 0 and c.r == 0:
            c.msg_v = f"• {cod} {desc22}" + (f" (falta comprar {fixed4(c.ae)})" if c.ae > 0 else f" (PC chega {ddmm(c.o)})")
        if c.r > 0 and c.n == 0:
            c.msg_ak = f"• {cod} {desc22}"
        if c.ignorado:
            c.w = None
        elif pl.fora:
            c.w = 0.0
        else:
            c.w = round(-c.n if c.n > 0 else c.m, 6)
    por_pa: dict[int, list[CalcLinha]] = {}
    for c in calc:
        por_pa.setdefault(c.pa_linha.ordem, []).append(c)
    for linhas in por_pa.values():
        validas = [c for c in linhas if c.w is not None]
        for pos, c in enumerate(validas):
            c.x = sum(1 for y in validas if y.w < c.w) + sum(1 for y in validas[:pos + 1] if y.w == c.w)

    # ---------- PAINEL (nível PA)
    for pl in res.carteira:
        linhas = por_pa.get(pl.ordem, [])
        if pl.fora:
            pl.insumos_em_falta = 0
            pl.completos_em = "COMPLETOS"
        else:
            pl.insumos_em_falta = sum(1 for c in linhas if c.n > 0)
            if pl.entrega is None:
                pl.completos_em = None
            elif pl.insumos_em_falta == 0:
                pl.completos_em = "COMPLETOS"
            else:
                mx = max((c.af for c in linhas), default=0)
                pl.completos_em = "SEM PREVISÃO" if mx >= SEM_PREVISAO else mx
        if pl.entrega is None:
            pl.previsao = None
        elif pl.fora:
            pl.previsao = pl.entrega
        elif pl.insumos_em_falta == 0:
            # regra v11: nunca antes de hoje + LT de produção (PA ainda a produzir)
            pl.previsao = max(pl.entrega, _util(ent, ent.hoje + pl.lt))
        elif isinstance(pl.completos_em, int):
            pl.previsao = max(pl.entrega, _util(ent, max(pl.completos_em, ent.hoje) + pl.lt))
        else:
            pl.previsao = None
        prog = ent.programado.get(pl.ordem)
        if prog is not None and not pl.fora and pl.entrega is not None and prog[0] is not None:
            # linha programada pelo PCP: a previsão É a data programada (decisão do Guilherme, 03/12/2026)
            pl.previsao = prog[0]
            pl.atraso = max(0, pl.previsao - pl.entrega)
        else:
            pl.atraso = (pl.previsao - pl.entrega) if pl.previsao is not None else None
        if pl.fora:
            pl.situacao = pl.decisao.situacao
        elif pl.entrega is None:
            pl.situacao = "SEM DATA"
        elif pl.insumos_em_falta == 0:
            pl.situacao = "NO PRAZO" if not pl.atraso else "ATRASA - PRAZO DE PRODUÇÃO"
        elif not any(c.ae > 0 for c in linhas):
            pl.situacao = "ATRASA - AGUARDA PC"
        elif pl.completos_em == "SEM PREVISÃO":
            pl.situacao = "FALTA COMPRAR - SEM PREVISÃO"
        elif (pl.atraso or 0) > 0:
            pl.situacao = "FALTA COMPRAR - ATRASA"
        else:
            pl.situacao = "COMPRAR - AINDA DÁ TEMPO"
        # O QUE FALTA: mensagens U na ordem X (até 45, como o DETALHAMENTO)
        if not pl.fora and pl.insumos_em_falta > 0:
            ordenadas = sorted([c for c in linhas if c.w is not None], key=lambda c: c.x)[:45]
            pl.o_que_falta = "\n".join(c.msg_falta for c in ordenadas if c.msg_falta)
        pl.mensagem = _mensagem(pl, ent.hoje)

    _insumos(ent, res, codigos, disp, por_cod)
    return res


def _mmaaaa(n):
    d = _EPOCH + _dt.timedelta(days=int(n))
    return d.strftime("%m/") + str(d.year)


def _insumos(ent: Entrada, res: Resultado, codigos, disp, por_cod):
    """CHAVES + MES_BASE + antecipação (PC_BASE Q..Y)."""
    hoje = ent.hoje
    for cod in codigos:
        linhas = por_cod[cod]
        g0 = linhas[0].g
        um = g0.um
        pcs = res.pcs.get(cod, [])
        ign = cod in ent.ignorar
        H = disp[cod]
        K = sum(c.nec for c in linhas)
        L = float(sum(p.qtd for p in pcs))
        M = H + L - K
        if abs(M) < TOL:
            M = 0.0
        N = sum(c.n for c in linhas)
        O = min((c.data_nec for c in linhas if c.n > 0), default=None) if N != 0 else None
        lt = ent.lead_time.get(cod)
        # ---- BA e datas de necessidade (antecipação em parcelas)
        ba = {}
        for c in linhas:
            ba[c.idx] = 0.0 if c.nec == 0 else max(0.0, min(c.l - c.disp, c.ad))
        datas = sorted({c.data_nec for c in linhas if c.nec > 0 and c.data_nec < SEM_PREVISAO})[:15] if (N != 0 and L != 0) else []
        xk = [max((ba[c.idx] for c in linhas if c.nec > 0 and c.data_nec <= d), default=0.0) for d in datas]
        antecipar = []   # (data, ordem, texto)
        for pos, p in enumerate(pcs):
            if p.qtd == 0:
                continue
            T = sum(q.qtd for q in pcs if q.data < p.data) + sum(q.qtd for q in pcs[:pos] if q.data == p.data)
            U = max((ba[c.idx] for c in linhas if c.nec > 0 and c.data_nec < p.data), default=0.0)
            V = max(0.0, min(p.qtd, U - T))
            if V <= 0.00001:
                continue
            partes, X, prev = [], 0.0, 0.0
            for d, xv in zip(datas, xk):
                parte = max(0.0, min(p.qtd, xv - T)) - max(0.0, min(p.qtd, prev - T))
                if d > 0 and d < p.data and parte > 0.00001:
                    partes.append(f"{fixed4(parte)} para {ddmmaaaa(d)}")
                    X += parte
                prev = xv
            t = f"PC {p.numero} ({fixed4(p.qtd)}, hoje chega {ddmmaaaa(p.data)}): antecipar " + "; ".join(partes)
            if V - X > 0.001:
                t += f"; + {fixed4(V - X)} em outras datas antes de {ddmmaaaa(p.data)}"
            if p.qtd - V > 0.001:
                t += f" | restante {fixed4(p.qtd - V)} pode manter {ddmmaaaa(p.data)}"
            antecipar.append((1 if p.origem == "MANUAL" else 0, p.data, pos, t))
        antecipar.sort()
        AG = "\n".join(t for *_, t in antecipar)
        # ---- MES_BASE: compra por mês
        grupos: dict[int, list] = {}
        for c in linhas:
            if c.nec == 0:
                continue
            mes = 0 if c.data_nec >= SEM_PREVISAO else date_to_serial(serial_to_date(c.data_nec).replace(day=1))
            grupos.setdefault(mes, []).append(c)
        textos_o, textos_p, ws = [], [], []
        for mes in sorted(grupos):
            gl = grupos[mes]
            hq = sum(c.ae for c in gl)
            if hq == 0:
                continue
            gq = sum(c.n for c in gl)
            if mes == 0:
                I = None
            elif hq > 0:
                I = min(c.data_nec for c in gl if c.ae > 0)
            elif gq > 0:
                I = min(c.data_nec for c in gl if c.n > 0)
            else:
                I = min(c.data_nec for c in gl)
            t = f"{fixed4(hq)} {um}" + (" (PAs sem data)" if mes == 0 else f" até {ddmmaaaa(I)} (necessidade {_mmaaaa(mes)})")
            if lt not in (None, "") and mes != 0:
                if I - lt < hoje:
                    t += f" - URGENTE: pedir já (se pedir hoje chega {ddmmaaaa(hoje + int(lt))})"
                else:
                    t += f" - pedir até {ddmmaaaa(I - int(lt))}"
                ws.append(I - int(lt))
            textos_o.append(t)
            textos_p.append(("sem data" if mes == 0 else _mmaaaa(mes)) + f": {fixed4(hq)} {um}")
        AB = "\n".join(textos_o)
        AC = ", ".join(textos_p)
        AF = min((w for w in ws if w > 0), default=None) if N != 0 else None
        # ---- situação
        if ign:
            P = "NÃO CONTROLADO"
        elif N == 0:
            P = "OK"
        else:
            if AG and M < 0:
                P = "ANTECIPAR + COMPRAR"
            elif M < 0:
                P = "COMPRAR"
            elif AG:
                P = "ANTECIPAR"
            else:
                P = "VERIFICAR"
            if AF is not None and AF < hoje:
                P += " - URGENTE"
        Q = ""
        if P not in ("", "OK", "NÃO CONTROLADO"):
            Q = ("ANTECIPAR:\n" + AG if AG else "") + ("\n" if AG and AB else "") + ("COMPRAR:\n" + AB if AB else "")
        # ---- alerta de excesso
        BH = ""
        if not ign and L > 0:
            if L > K + 0.0001:
                BH = f"URGENTE: pedidos ({fixed4(L)} {um}) maiores que TODA a necessidade da carteira ({fixed4(K)})"
            elif H + L - K > 0.0001:
                BH = f"ATENÇÃO: compra acima do necessário — sobram {fixed4(min(L, H + L - K))} {um} (disponível {fixed4(H)} + pedidos {fixed4(L)} > necessidade {fixed4(K)})"
        # ---- PAs com falta e lista de PCs
        pas = []
        for c in linhas:
            if c.n == 0:
                continue
            pl = c.pa_linha
            ent_txt = "sem data" if pl.entrega is None else ddmmaaaa(pl.entrega)
            pas.append(f"{pl.pedido_cliente if pl.pedido_cliente not in (None, '') else 's/ pedido'} | {pl.pa} | {pl.descricao[:30]} | entrega {ent_txt} | falta {fixed4(c.n)} {um}")
        lista_pc = "; ".join(
            f"PC {p.numero}: {fixed4(p.qtd)} em {ddmmaaaa(p.data)}" + ("" if p.origem == "SAP" else f" ({p.origem})") for p in pcs)
        res.insumos[cod] = dict(
            codigo=cod, codigo_cliente=ent.codigo_cliente.get(cod) or "", descricao=g0.descricao, um=um, ignorado=ign,
            necessidade_total=K, disponivel=H, pedidos_abertos=L, saldo_final=M,
            falta_nas_datas=-N, comprar_total=max(0.0, -M), precisa_ate=O, lead_time=lt,
            pedir_ate=AF, situacao=P, alerta_excesso=BH, o_que_fazer=Q, comprar_por_mes=AC,
            pas_com_falta="\n".join(pas), pedidos_do_insumo=lista_pc,
            ordem_rank=None if ign else round(-N if N > 0 else M, 6))
    validos = [(i, v) for i, v in enumerate(res.insumos.values()) if v["ordem_rank"] is not None]
    for pos, (i, v) in enumerate(validos):
        v["ordem"] = sum(1 for _, y in validos if y["ordem_rank"] < v["ordem_rank"]) + \
            sum(1 for _, y in validos[:pos + 1] if y["ordem_rank"] == v["ordem_rank"])


def _num(v):
    return str(int(v)) if float(v).is_integer() else str(v)


def _mensagem(pl: PALinha, hoje: int) -> str:
    """Igual à coluna MENSAGEM PARA O CLIENTE da planilha v12 (o texto fica em textos.py)."""
    from .textos import mensagem_cliente
    return mensagem_cliente(pl, hoje)


def _lib_por_linha(res: Resultado) -> dict:
    """Data em que o material de cada linha fica completo (maior lib dos insumos; SEM_PREVISAO = falta comprar)."""
    lib = {}
    for c in res.calc:
        o = c.pa_linha.ordem
        lib.setdefault(o, 0)
        if c.ignorado or c.pa_linha.fora or c.nec <= 0:
            continue
        lib[o] = max(lib[o], c.lib)
    return lib


def _completas(res: Resultado) -> set:
    """Ordens com o material completo (em casa ou completo com PC) — o mesmo critério da foto do material (R4)."""
    return {o for o, v in _lib_por_linha(res).items() if v < SEM_PREVISAO}


def calcular(ent: Entrada) -> Resultado:
    """Cálculo completo. R8 (02/12/2026): a linha que já estava com o material completo (ent.protegido, da foto do
    material: ordem -> (desde, data em que estava completo)) não pode perder o material nem ficar completa mais tarde por
    causa de um pedido novo / que não estava completo. Calcula pela regra normal (R1); se alguma linha protegida piorou
    (ficou incompleta ou completa depois da data da foto), ela passa a ter a vez protegida (antes das não protegidas) e
    recalcula — até nenhuma protegida piorar. Assim a proteção só mexe na fila quando é preciso (não guarda estoque à toa)."""
    todas = dict(getattr(ent, "protegido", None) or {})
    if not todas or not ent.cliente_por_ordem:
        return _calcular_uma(ent)
    # quem precisa de proteção é decidido SEM a prioridade do planejador (ela só troca os PAs do próprio cliente — R1):
    # a proteção é contra OUTROS clientes, não contra a ordem que o próprio planejador escolheu
    sem_prio = {o: (dataclasses.replace(d, prioridade=None) if d.prioridade not in (None, "") else d) for o, d in ent.decisoes.items()}
    base = dataclasses.replace(ent, decisoes=sem_prio)
    ativas: dict = {}
    tp = set(todas)
    res = _calcular_uma(dataclasses.replace(base, protegido=ativas, protegido_todos=tp))
    cli = ent.cliente_por_ordem
    for _ in range(8):
        lib = _lib_por_linha(res)
        por_ins: dict = {}
        for c in res.calc:
            por_ins.setdefault(c.g.codigo, []).append(c)
        novas = {}
        for o, v in todas.items():
            ref = v[1] if isinstance(v, tuple) and v[1] is not None else ent.hoje
            lim = max(ref, ent.hoje)
            if o in ativas or o not in lib or lib[o] <= lim:
                continue
            # WEB52 (Guilherme, 09/12): a proteção CONTINUA quando o PA protegido recebe prioridade do planejador. A conta de
            # quem precisa de proteção é feita sem a prioridade (base), então a prioridade não ganha material de outro cliente.
            # só protege contra quem é NOVO para a fila: linha de OUTRO cliente, não protegida, na frente num insumo
            # em que esta linha ficou atrasada (pedido novo, data antecipada…)
            il = getattr(ent, "insumos_lipson", None)
            for c in res.calc:
                if c.pa_linha.ordem != o or c.ignorado or c.nec <= 0 or c.lib <= lim:
                    continue
                if il is not None and c.g.codigo not in il:
                    continue          # R8 (04/12): só insumo da LIPSON (compartilhado) aciona a proteção
                if any(y.rank_ins < c.rank_ins and y.nec > 0 and y.pa_linha.ordem not in todas and cli.get(y.pa_linha.ordem) != cli.get(o)
                       and _novo_para(ent, y.pa_linha.ordem, o, todas)          # R8: só pedido que entrou depois que esta ficou completa
                       and y.pa_linha.ordem not in ent.programado and getattr(y.pa_linha.decisao, "prioridade_geral", None) in (None, "")
                       for y in por_ins.get(c.g.codigo, [])):     # programação do PCP e prioridade geral passam na frente (com motivo)
                    novas[o] = v
                    break
        if not novas:
            break
        ativas = {**ativas, **novas}
        res = _calcular_uma(dataclasses.replace(base, protegido=ativas, protegido_todos=tp))
    res = _calcular_uma(dataclasses.replace(ent, protegido=ativas, protegido_todos=tp))
    res.protegidas = set(ativas)
    return res
