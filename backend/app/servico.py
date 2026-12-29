"""Liga banco ↔ motor: monta a Entrada de uma importação, aplica decisões/ajustes do cliente,
calcula e devolve o resultado em formato pronto para as telas (JSON)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import threading

from sqlalchemy import select

from . import alertas, db
from .motor.core import (AjustePC as MAjuste, DecisaoPA as MDecisao, Entrada, LinhaGeral, LinhaPDV, SEM_PREVISAO,
                         calcular, date_to_serial, serial_to_date)
from .motor.visoes import extrato, impacto, pedidos_compra
from .motor import textos

_cache: dict = {}
_entradas_cache: dict[int, dict] = {}   # cache em memória de Importacao.get_entradas()
_marca_cache: dict[int, str] = {}       # cache da marca global por carga_id (evita 5 round-trips de rede ao HANA em cada troca)
_lock = threading.Lock()
_calc_travas: dict = {}          # uma trava por cálculo: quem chega enquanto outro calcula espera e usa o resultado


def _iso(n):
    if n is None or n == "" or isinstance(n, str):
        return n
    d = serial_to_date(n)
    return d.isoformat() if d else None


def _ser(d):
    return date_to_serial(d) if d else None


CARGA_GLOBAL = "__CARGA_SAP_GLOBAL__"     # cliente técnico (inativo) que guarda a carga SAP de todos os clientes


def _ids(cid):
    return list(cid) if isinstance(cid, (list, tuple, set)) else [cid]


_troca = threading.local()      # cenário (pedidos novos simulados): entradas alternativas da carga global, só nesta thread


def calcular_com_entradas(g: db.Importacao, s, entradas: dict, ops=None) -> dict:
    """Calcula a carga SAP global com OUTRAS entradas (a mesma carga + pedidos novos simulados), com tudo o que está gravado
    (decisões, ajustes, programação do PCP, proteção R8) e o rascunho `ops`. Não usa nem altera o cache."""
    _troca.v = (g.id, entradas)
    try:
        return _calcular(g, s, ops)
    finally:
        _troca.v = None


def _get_entradas_mem(imp: db.Importacao) -> dict:
    iid = getattr(imp, "id", None)
    if not iid:
        return imp.get_entradas()
    with _lock:
        e = _entradas_cache.get(iid)
    if e is not None:
        return e
    e = imp.get_entradas()
    with _lock:
        if len(_entradas_cache) > 80:
            for k in sorted(_entradas_cache, key=lambda x: (0, int(x)) if isinstance(x, int) else (1, str(x)))[:-40]:
                _entradas_cache.pop(k, None)
        _entradas_cache[iid] = e
    return e


def base_da_carga(imp: db.Importacao, s):
    """Importação de cliente que aponta para a carga SAP global -> (importação global, entradas globais, ids dos clientes).
    Importação normal -> (ela mesma, entradas dela, [cliente])."""
    tv = getattr(_troca, "v", None)
    if tv is not None and imp.id == tv[0]:
        e = tv[1]
        return imp, e, sorted(set((e.get("clientes_ids") or {}).values()) | {imp.cliente_id})
    e = _get_entradas_mem(imp)
    if "ref" not in e:
        if e.get("clientes_ids"):        # a própria importação global da carga SAP: vale o que foi gravado em todos os clientes
            return imp, e, sorted(set(e["clientes_ids"].values()) | {imp.cliente_id})
        return imp, e, [imp.cliente_id]
    rid = e["ref"]
    if rid in _entradas_cache:
        # Evita SELECT do blob entradas (2.1 MB) no HANA/SQLite quando a carga global já está em memória
        class _ImpRefLeve:
            def __init__(self, gid, cid, dbase):
                self.id = gid
                self.cliente_id = cid
                self.data_base = dbase
            def get_entradas(self):
                return _entradas_cache[rid]
        eg = _entradas_cache[rid]
        meta_g = _entradas_cache.get(f"meta_{rid}")
        if meta_g is None:
            row_g = s.execute(select(db.Importacao.id, db.Importacao.cliente_id, db.Importacao.data_base).where(db.Importacao.id == rid)).first()
            meta_g = (row_g[0], row_g[1], row_g[2]) if row_g else (rid, imp.cliente_id, imp.data_base)
            _entradas_cache[f"meta_{rid}"] = meta_g
        g = _ImpRefLeve(*meta_g)
    else:
        g = s.get(db.Importacao, rid)
        eg = _get_entradas_mem(g)
        _entradas_cache[f"meta_{rid}"] = (g.id, g.cliente_id, g.data_base)
    ids = sorted(set((eg.get("clientes_ids") or {}).values()) | {imp.cliente_id, g.cliente_id})
    return g, eg, ids


def _ajustes_insumo(cid, s, ops=None) -> dict:
    from .simulacao import sobrepor_insumos
    aj = {a.codigo: dict(lead_time=a.lead_time, ignorar=a.ignorar, codigo_cliente=a.codigo_cliente, observacao=a.observacao or "")
          for a in s.scalars(select(db.AjusteInsumo).where(db.AjusteInsumo.cliente_id.in_(_ids(cid))).order_by(db.AjusteInsumo.id))}
    return sobrepor_insumos(aj, ops)


# WEB50: falhas do cálculo que antes ficavam em silêncio, por carga global (id) -> {parte: erro}. A carga SAP copia
# para a "saúde da carga" (saude_carga) e elas viram aviso.
FALHAS_CALCULO: dict[int, dict] = {}


def _entrada_base(imp: db.Importacao, s, ops=None) -> Entrada:
    g, e, cids = base_da_carga(imp, s)
    geral = [LinhaGeral(**g) for g in e["geral"]]
    pdv = [LinhaPDV(p["pedido"], p["pa"], p["descricao"], p["quantidade"],
                    date_to_serial(dt.date.fromisoformat(p["entrega"])) if p["entrega"] else 0) for p in e["pdv"]]
    cli = s.get(db.Cliente, imp.cliente_id)
    if e.get("lead_time") is not None:          # lead time que veio na própria planilha importada
        lt = dict(e["lead_time"])
    else:                                       # importação sem a aba: usa o cadastro do cliente
        lt = {r.codigo: r.dias for r in s.scalars(select(db.LeadTime).where(db.LeadTime.cliente_id == cli.id))}
    if e.get("ignorar") is not None:            # lista IGNORAR que veio na planilha importada
        ign = set(e["ignorar"])
    else:
        ign = {r.codigo for r in s.scalars(select(db.Ignorar).where(db.Ignorar.cliente_id == cli.id))}
    cc = dict(e.get("codigo_cliente") or {})   # código do insumo no cliente (aba LEAD TIME INSUMOS, v14+)
    # ajustes manuais do planejador (por cima da planilha)
    for cod, a in _ajustes_insumo(cids, s, ops).items():
        if a.get("codigo_cliente") is not None:
            if a["codigo_cliente"]:
                cc[cod] = a["codigo_cliente"]
            else:
                cc.pop(cod, None)
        if a["lead_time"] is not None:
            lt[cod] = a["lead_time"]
        if a["ignorar"] is True:
            ign.add(cod)
        elif a["ignorar"] is False:
            ign.discard(cod)
    cpo = {int(k): v["cliente"] for k, v in (e.get("linhas_info") or {}).items()} if len({v["cliente"] for v in (e.get("linhas_info") or {}).values()}) > 1 else {}
    ent = Entrada(cliente_por_ordem=cpo, geral=geral, pdv=pdv, hoje=date_to_serial(g.data_base), lt_producao_padrao=e.get("lt_producao_padrao") or cli.lt_producao_padrao,
                  lead_time=lt, ignorar=ign, codigo_cliente=cc,
                  lt_por_ordem={int(k): int(v) for k, v in (e.get("lt_por_ordem") or {}).items()})
    # R8 (03/12/2026): data em que cada pedido de venda entrou (a proteção da linha completa vale só contra pedido que
    # entrou DEPOIS que ela ficou completa)
    criado = {}
    for k, v in (e.get("linhas_info") or {}).items():
        try:
            criado[int(k)] = date_to_serial(dt.date.fromisoformat(str(v.get("data_pedido"))[:10])) if v.get("data_pedido") else None
        except ValueError:
            pass
    ent.criado = {k: v for k, v in criado.items() if v is not None}
    # 04/12/2026: na carga SAP a previsão que cair no fim de semana vai para a segunda-feira (dia útil)
    ent.dia_util = bool(e.get("linhas_info"))
    # R8 (04/12/2026): a proteção vale só nos insumos da Lipson (compartilhados entre os clientes)
    donos = e.get("donos") or {}
    if cpo and donos:
        ent.insumos_lipson = {cod for cod, d in donos.items() if d == "LIPSON"}
    return ent


def config_insumos(imp: db.Importacao, s, ops=None) -> list[dict]:
    """Todos os insumos da carteira com lead time / ignorar: o que veio da planilha, o ajuste e o que vale."""
    gimp, e, cids = base_da_carga(imp, s)
    so = None
    if gimp is not imp:                        # carga SAP: só as contas usadas pelos pedidos deste cliente
        so = {i["codigo"] for i in resultado(imp, s, ops)["insumos"]}
    lt_pl = dict(e["lead_time"]) if e.get("lead_time") is not None else \
        {r.codigo: r.dias for r in s.scalars(select(db.LeadTime).where(db.LeadTime.cliente_id == imp.cliente_id))}
    ign_pl = set(e["ignorar"]) if e.get("ignorar") is not None else \
        {r.codigo for r in s.scalars(select(db.Ignorar).where(db.Ignorar.cliente_id == imp.cliente_id))}
    aj = _ajustes_insumo(cids, s, ops)
    cc_pl = dict(e.get("codigo_cliente") or {})
    vistos, out = set(), []
    for g in e["geral"]:
        c = g["codigo"]
        if c in vistos or (so is not None and c not in so):
            continue
        vistos.add(c)
        a = aj.get(c)
        lt_aj = a["lead_time"] if a else None
        ig_aj = a["ignorar"] if a else None
        out.append(dict(codigo=c, descricao=g["descricao"], um=g["um"], grupo=g.get("grupo", ""),
                        lead_time_planilha=lt_pl.get(c), lead_time_ajuste=lt_aj,
                        lead_time=lt_aj if lt_aj is not None else lt_pl.get(c),
                        ignorar_planilha=c in ign_pl, ignorar_ajuste=ig_aj,
                        ignorar=ig_aj if ig_aj is not None else (c in ign_pl),
                        codigo_cliente_planilha=cc_pl.get(c, ""),
                        codigo_cliente_ajuste=a.get("codigo_cliente") if a else None,
                        codigo_cliente=(a["codigo_cliente"] if a and a.get("codigo_cliente") is not None else cc_pl.get(c, "")),
                        observacao=(a["observacao"] if a else "") or ""))
    out.sort(key=lambda x: x["codigo"])
    return out


def identidades(res) -> dict[int, tuple]:
    """ordem PA -> (pa, pedido, entrega_pdv(date|None), ocorrência)."""
    cont, out = {}, {}
    for c in sorted(res.carteira, key=lambda c: c.ordem):
        ped = "" if c.pedido_cliente in (None, "") else str(c.pedido_cliente)
        ent = serial_to_date(c.entrega_pdv) if c.entrega_pdv else None
        k = (c.pa, ped, ent)
        cont[k] = cont.get(k, 0) + 1
        out[c.ordem] = (c.pa, ped, ent, cont[k])
    return out


def decisoes_gravadas(cid, s) -> list[dict]:
    """cid = um cliente ou lista de clientes (carga SAP: as decisões de todos valem no cálculo global)."""
    return [dict(id=d.id, pa=d.pa, pedido=d.pedido or "", entrega_pdv=d.entrega_pdv, ocorrencia=d.ocorrencia,
                 data_manual=d.data_manual, prioridade=d.prioridade, prioridade_geral=d.prioridade_geral, situacao=d.situacao or "A PRODUZIR",
                 lt_producao=d.lt_producao, observacao=d.observacao or "")
            for d in s.scalars(select(db.DecisaoPA).where(db.DecisaoPA.cliente_id.in_(_ids(cid))))]


def programacoes(cid, s) -> list[dict]:
    return [dict(id=p.id, cliente_id=p.cliente_id, pa=p.pa, pedido=p.pedido or "", entrega_pdv=p.entrega_pdv, ocorrencia=p.ocorrencia,
                 data_programada=p.data_programada, data_inicio=p.data_inicio, excecao=p.excecao, observacao=p.observacao or "",
                 por=p.atualizado_por, em=p.atualizado_em.isoformat(timespec="minutes") if p.atualizado_em else None)
            for p in s.scalars(select(db.Programacao).where(db.Programacao.cliente_id.in_(_ids(cid))))]


def ajustes_pc(cid, s, ops=None) -> list[dict]:
    from .simulacao import sobrepor_ajustes_pc
    base = [dict(id=a.id, codigo=a.codigo, numero=a.numero or "", quantidade=a.quantidade,
                 data=a.data.isoformat() if a.data else None, observacao=a.observacao or "")
            for a in s.scalars(select(db.AjustePC).where(db.AjustePC.cliente_id.in_(_ids(cid))).order_by(db.AjustePC.id))]
    return sobrepor_ajustes_pc(base, ops)


def montar(imp: db.Importacao, s, ops=None, prog_extra: dict | None = None):
    """Devolve (Entrada com decisões e ajustes, identidades, decisões pendentes).
    ops = rascunho do modo simulação (None = só o que está gravado).
    prog_extra = {identidade: data | None} — programação hipotética (prévia do PCP antes de confirmar)."""
    from .simulacao import sobrepor_decisoes
    ent = _entrada_base(imp, s, ops)
    ids = identidades(calcular(ent))
    _g, _e, cids = base_da_carga(imp, s)
    decs = sobrepor_decisoes(decisoes_gravadas(cids, s), ops)
    por_id = {(d["pa"], d["pedido"], d["entrega_pdv"], d["ocorrencia"]): d for d in decs}
    usadas = set()
    for ordem, ident in ids.items():
        d = por_id.get(ident)
        if d is None:
            continue
        usadas.add(id(d))
        ent.decisoes[ordem] = MDecisao(data_manual=_ser(d["data_manual"]), prioridade=d["prioridade"], prioridade_geral=d.get("prioridade_geral"),
                                       situacao=d["situacao"] or "A PRODUZIR", lt_producao=d["lt_producao"],
                                       observacao=d["observacao"] or "")
    # decisões que não encontraram o PA (ex.: cliente mudou a data) — pedem confirmação
    pend = []
    atuais = {(i[0], i[1]): (o, i) for o, i in ids.items()}
    for d in decs:
        if id(d) in usadas or not _tem_conteudo(d) or d["id"] is None:
            continue
        alvo = atuais.get((d["pa"], d["pedido"]))
        pend.append(dict(decisao_id=d["id"], pa=d["pa"], pedido=d["pedido"], entrega_antiga=d["entrega_pdv"].isoformat() if d["entrega_pdv"] else None,
                         entrega_nova=alvo[1][2].isoformat() if alvo and alvo[1][2] else None,
                         ordem_sugerida=alvo[0] if alvo else None, prioridade=d["prioridade"],
                         data_manual=d["data_manual"].isoformat() if d["data_manual"] else None,
                         situacao=d["situacao"], observacao=d["observacao"]))
    ent.ajustes_pc = [MAjuste(a["codigo"], a["numero"] or "", a["quantidade"], _ser(dt.date.fromisoformat(a["data"]) if a["data"] else None),
                              a["observacao"] or "") for a in ajustes_pc(cids, s, ops)]
    # programação do PCP (programados vão à frente da fila, na ordem da data programada)
    progs = {(p["pa"], p["pedido"], p["entrega_pdv"], p["ocorrencia"]): (p["data_programada"], p["excecao"]) for p in programacoes(cids, s)}
    for k, v in (prog_extra or {}).items():
        if v is None:
            progs.pop(k, None)
        else:
            progs[k] = v if isinstance(v, tuple) else (v, False)
    ent.programado = {o: (_ser(progs[i][0]), bool(progs[i][1])) for o, i in ids.items() if i in progs}
    # WEB44 (Guilherme, 08/12/2026): sem OP aberta no Beas não existe programação nem empenho — a linha programada sem OP
    # não passa na frente da fila nem reserva material (só aparece o aviso para o PCP abrir a OP ou tirar a programação).
    info_ = _e.get("linhas_info") or {}
    ent._sem_op = {int(k) for k, v in info_.items() if (v.get("op_aberta") or 0) <= 0.5} if info_ else set()
    ent.programado = {o: v for o, v in ent.programado.items() if o not in ent._sem_op}
    ent.protegido = protegidos(imp, s, ent, ids)
    return ent, ids, pend


def protegidos(imp, s, ent, ids) -> dict:
    """R8 (02/12/2026): linhas que JÁ ESTAVAM com o material completo (em casa ou completo com PC) na última foto do
    material (R4) — protegem a MP contra pedido novo de outro cliente. Só na carga SAP (vários clientes)."""
    if not ent.cliente_por_ordem:
        return {}
    from .material import COM_PC, EM_CASA, chave
    est = {e.chave: e for e in s.scalars(select(db.MaterialEstado).where(db.MaterialEstado.situacao.in_((EM_CASA, COM_PC))))}
    if not est:
        return {}
    out = {}
    for o, i in ids.items():
        e = est.get(chave(ent.cliente_por_ordem.get(o, ""), i[0], i[1], i[2], i[3]))
        if e is not None:
            # R8 (04/12/2026, Guilherme): a linha só conta como completa na data de chegada do ÚLTIMO insumo.
            # EM CASA: desde quando ficou em casa. COMPLETO COM PC: a chegada do pedido de compra que chega por último.
            if e.situacao == COM_PC and e.completo_em:
                desde = e.completo_em.strftime("%d/%m/%Y")
            else:
                desde = e.completo_desde.strftime("%d/%m/%Y") if e.completo_desde else ""
            out[o] = (desde, _ser(e.completo_em) if e.completo_em else None)
    return out


def _tem_conteudo(d):
    return any([d["data_manual"], d["prioridade"] not in (None, ""), d.get("prioridade_geral") not in (None, ""), (d["situacao"] or "A PRODUZIR") != "A PRODUZIR",
                d["lt_producao"] not in (None, ""), d["observacao"]])


def invalidar(cliente_id: int, so_simulacao: bool = False):
    with _lock:
        if not so_simulacao:
            _marca_cache.clear()
        for k in [k for k in _cache if (k[0] == cliente_id and (not so_simulacao or len(k) > 2)) or k[0] == "json_resp"]:
            _cache.pop(k, None)
    if not so_simulacao and db.USANDO_HANA:
        from . import hana_relatorios
        hana_relatorios.disparar_snapshot_async()


def resultado(imp: db.Importacao, s, ops=None) -> dict:
    """Resultado calculado (com cache). ops = rascunho do modo simulação, se houver.
    Carga SAP: calcula a carga inteira (todos os clientes juntos) e devolve só as linhas deste cliente."""
    e_ = _get_entradas_mem(imp)
    if "ref" in e_:
        return filtrar(calculo_global(imp, s, ops), e_["cliente_carga"])
    if e_.get("clientes_ids"):                   # a importação global da carga SAP: mesmo cache (com a marca das decisões)
        return calculo_global(imp, s, ops)
    chave = (imp.cliente_id, imp.id) if not ops else \
        (imp.cliente_id, imp.id, "sim", hashlib.sha1(json.dumps(ops, sort_keys=True, default=str).encode()).hexdigest())
    with _lock:
        if chave in _cache:
            return _cache[chave]
    out = _calcular(imp, s, ops)
    out["_chave_cache"] = chave
    with _lock:
        _cache[chave] = out
    return out


def calculo_global(imp: db.Importacao, s, ops=None, prog_extra=None) -> dict:
    """Resultado SEM recorte: a carga SAP inteira (todos os clientes) ou a carteira da planilha.
    prog_extra = programação hipotética (prévia do PCP) — não vai para o cache."""
    # Rascunho vazio (ops == []) produz exatamente o mesmo resultado do estado gravado (ops is None)
    ops_efetivo = ops if ops else None
    e_ = _get_entradas_mem(imp)
    if prog_extra is not None:
        return _calcular(imp, s, ops, prog_extra)
    if "ref" not in e_ and not e_.get("clientes_ids"):
        return resultado(imp, s, ops)
    if True:
        g, _eg, cids = base_da_carga(imp, s)
        marca_base = _marca_cache.get(g.id)
        if marca_base is None:
            marca_base = hashlib.sha1(json.dumps([decisoes_gravadas(cids, s), ajustes_pc(cids, s), _ajustes_insumo(cids, s), None,
                                                  [(p["pa"], p["pedido"], p["entrega_pdv"], p["ocorrencia"], p["data_programada"], p.get("data_inicio")) for p in programacoes(cids, s)],
                                                  sorted(s.scalars(select(db.MaterialEstado.chave).where(db.MaterialEstado.situacao.in_(("EM CASA", "COMPLETO COM PC")))))],
                                                 sort_keys=True, default=str).encode()).hexdigest()
            _marca_cache[g.id] = marca_base
        marca = marca_base if ops_efetivo is None else hashlib.sha1(f"{marca_base}|{json.dumps(ops_efetivo, sort_keys=True, default=str)}".encode()).hexdigest()
        chave = ("carga", g.id, marca)
        with _lock:
            glob = _cache.get(chave)
            trava = None if glob is not None else _calc_travas.setdefault(chave, threading.Lock())
        if glob is None:
            # WEB52 (robô de carga, 17 pessoas): com o cache vazio, todo mundo que abria uma tela calculava a MESMA coisa ao
            # mesmo tempo (48 s cada e conexões do banco esgotadas). Agora só o primeiro calcula; os outros esperam e usam o dele.
            with trava:
                with _lock:
                    glob = _cache.get(chave)
                if glob is None:
                    glob = _calcular(imp, s, ops)
                    glob["_chave_cache"] = chave
                    with _lock:
                        velhas = [k for k in _cache if k[0] == "carga" and k[1] == g.id]
                        for k in velhas[:-6]:
                            _cache.pop(k, None)
                        _cache[chave] = glob
                        for k in [k for k in _calc_travas if k not in _cache and k != chave]:
                            _calc_travas.pop(k, None)
        return glob


def _calcular(imp, s, ops, prog_extra=None):
    ent, ids, pend = montar(imp, s, ops, prog_extra)
    res = calcular(ent)
    out = serializar(res, ent, ids, pend)
    _g, _e, _c = base_da_carga(imp, s)
    out["lead_time_origem"] = "planilha" if _e.get("lead_time") is not None else "cadastro"
    out["ignorar_origem"] = "planilha" if _e.get("ignorar") is not None else "cadastro"
    _enriquecer_carga_sap(out, _e)
    _programacao_no_painel(out, res, ent, ids, s, _c)
    alertas.anexar_carga(out, _e)
    _separar_ops_granel(out, _e)
    out["_marca"] = hashlib.sha1(json.dumps([imp.id, getattr(_g, "id", 0), len(out.get("painel") or [])], default=str).encode()).hexdigest()[:12]
    out["_res"] = res      # objeto do motor (extrato sob demanda) — não vai para o JSON
    out["simulacao"] = ops is not None
    return out


def _separar_ops_granel(out: dict, e: dict):
    """OP de fabricação de granel (semiacabado) SEM pedido não é pedido de cliente: fica marcada (op_granel) e sai das
    telas de pedidos (painel do cliente, programação, resumo, plano da semana, BI); aparece dentro dos PAs que usam esse
    granel ("ordem de fabricação do granel"). No cálculo nada muda: continua no painel global como origem de demanda dos
    insumos dela (análise Lipson, ações de compra) e o granel que ela produz continua abastecendo os PAs."""
    info = e.get("linhas_info") or {}
    out["ops_granel"] = []
    por_alvo = {}
    for p in out["painel"]:
        i = info.get(str(p["ordem_pa"])) or {}
        if not i.get("op_granel"):
            continue
        p["op_granel"] = True
        x = dict(ordem=p["ordem_pa"], op=i.get("op") or "", item=p["pa"], descricao=i.get("descricao") or _limpa_desc(p["produto"]),
                 cliente=p.get("cliente") or "", planejado=i.get("op_plan"), produzido=i.get("op_prod"), saldo=p.get("quantidade"),
                 data=p.get("entrega_pdv"), status=p.get("status_producao") or "", data_programada=p.get("data_programada"),
                 material_em_casa=p.get("material_em_casa"), material_completo_em=p.get("material_completo_em"),
                 material_pc_atrasado=p.get("material_pc_atrasado"), o_que_falta=p.get("o_que_falta") or "",
                 codigos=[y["codigo"] for y in p.get("insumos") or []],
                 faltam=[dict(codigo=y["codigo"], descricao=_limpa_desc(y.get("descricao") or ""), falta=y.get("falta"), chega_em=y.get("chega_em"))
                         for y in p.get("insumos") or [] if (y.get("falta") or 0) > 1e-9],
                 para=[k.split("|")[0].split(" · ")[-1] + " (" + k.split("|")[1] + ")" for k in i.get("granel_para") or []])
        out["ops_granel"].append(x)
        for k in i.get("granel_para") or []:
            por_alvo.setdefault(k, []).append(x)
    if not out["ops_granel"]:
        return
    for p in out["painel"]:
        lst = por_alvo.get(f"{p.get('pedido_cliente') or ''}|{p['pa']}")
        if lst:
            p["ordens_granel"] = lst
    out["kpis"] = _kpis(pedidos_do_painel(out["painel"]), out["insumos"], out["pedidos"])


def pedidos_do_painel(painel: list) -> list:
    """Só as linhas de pedido (sem as OPs de granel sem pedido)."""
    return [p for p in painel if not p.get("op_granel")]


def _iso_d(d):
    return d.isoformat() if d else None


def _programacao_no_painel(out, res, ent, ids, s, cids):
    """Para cada linha: material em casa? quando fica completo (para programar)? data programada e alertas."""
    progs = {(p["pa"], p["pedido"], p["entrega_pdv"], p["ocorrencia"]): p for p in programacoes(cids, s)}
    # mudanças de programação (reprogramar / tirar) de cada linha — a linha alterada ganha cor e selo nas telas
    alt = {}
    for h in s.scalars(select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.cliente_id.in_(_ids(cids)),
                                                             db.ProgramacaoHistorico.acao.in_(("REPROGRAMADO", "REMOVIDO")))
                       .order_by(db.ProgramacaoHistorico.quando, db.ProgramacaoHistorico.id)):
        x = alt.setdefault((h.pa, h.pedido or "", h.entrega_pdv, h.ocorrencia), dict(n=0, ultima=None))
        x["n"] += 1
        x["ultima"] = dict(acao=h.acao, de=_iso_d(h.data_anterior), para=_iso_d(h.data_nova), motivo=h.motivo or "",
                           observacao=h.observacao or "", quando=h.quando.isoformat(timespec="minutes") if h.quando else None)
    lib = {}
    atras = set()
    for c in res.calc:
        if c.ignorado or c.pa_linha.fora or c.nec <= 0:
            continue
        lib[c.pa_linha.ordem] = max(lib.get(c.pa_linha.ordem, 0), c.lib)
        if c.pc_atrasado:
            atras.add(c.pa_linha.ordem)
    hoje = ent.hoje
    for p in out["painel"]:
        o = p["ordem_pa"]
        lb = lib.get(o, hoje)
        p["material_em_casa"] = lb <= hoje
        p["material_completo_em"] = None if lb >= SEM_PREVISAO else _iso(lb)
        p["material_pc_atrasado"] = o in atras and lb < SEM_PREVISAO
        pr = progs.get(ids.get(o))
        p["programacao_id"] = pr["id"] if pr else None
        p["data_programada"] = pr["data_programada"].isoformat() if pr else None
        p["data_inicio"] = pr["data_inicio"].isoformat() if pr and pr.get("data_inicio") else None
        p["programacao_excecao"] = bool(pr and pr["excecao"])
        p["programacao_obs"] = pr["observacao"] if pr else ""
        a_ = alt.get(ids.get(o)) or {}
        p["n_alteracoes"] = a_.get("n", 0)
        p["ultima_alteracao"] = a_.get("ultima")
        alerta = ""
        p["programacao_vencida"] = False
        p["programacao_sem_op"] = False
        p["sem_op"] = o in getattr(ent, "_sem_op", set()) and p["situacao"] not in ("PRODUZIDO", "PRODUZINDO", "REPROVADO") \
            and not linha_concluida(p)
        if pr and o in getattr(ent, "_sem_op", set()) and p["situacao"] not in ("PRODUZIDO", "PRODUZINDO", "REPROVADO") \
                and not linha_concluida(p):
            # WEB44: programada mas sem OP aberta no Beas — a programação não vale (não reserva material nem passa na frente)
            p["programacao_sem_op"] = True
            alerta = "PROGRAMADO SEM OP — abra a OP no Beas (sem OP a programação não reserva material nem passa na frente da fila)"
        elif pr:
            dp = _ser(pr["data_programada"])
            if dp < hoje and not linha_concluida(p):
                # a data que o PCP programou passou e o PA não foi finalizado: a previsão (= data programada) ficou no passado.
                # O PCP precisa reprogramar com a nova data (motivo obrigatório, fica no histórico) — pedido do Guilherme 04/12/2026
                p["programacao_vencida"] = True
                alerta = ("PROGRAMAÇÃO VENCIDA — o PA não foi finalizado: reprograme com a nova data"
                          + (" (e falta material)" if lb > hoje else ""))
            elif lb >= SEM_PREVISAO:
                alerta = "PROGRAMADO SEM MATERIAL — falta comprar"
            elif lb > hoje and dp <= lb:
                alerta = f"PROGRAMADO ANTES DO MATERIAL — material completo em {dt.date.fromisoformat(_iso(lb)).strftime('%d/%m/%Y')}"
            elif p["entrega_considerada"] and dp > _ser(dt.date.fromisoformat(p["entrega_considerada"])):
                alerta = "PROGRAMADO DEPOIS DA ENTREGA"
        p["programacao_alerta"] = alerta
        if p["programacao_vencida"] and p["situacao"] not in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
            p["situacao_tela"] = "PROGRAMAÇÃO VENCIDA - AGUARDA O PCP REPROGRAMAR"
        if p["programacao_sem_op"]:
            p["situacao_tela"] = "PROGRAMADO SEM OP - AGUARDA O PCP ABRIR A OP"
        if p["situacao"] in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
            p["pcp"] = "PRODUZIDO"
        elif pr:
            p["pcp"] = "PROGRAMADO COM ALERTA" if alerta else "PROGRAMADO"
        elif lb <= hoje:
            p["pcp"] = "COMPLETO — A PROGRAMAR"
        elif lb < SEM_PREVISAO:
            p["pcp"] = "COMPLETA COM PEDIDO DE COMPRA"
        else:
            p["pcp"] = "INCOMPLETO"


def filtrar(out: dict, cliente) -> dict:
    """Recorte de um cliente (nome) — ou de vários (lista de nomes: opção "Todos os meus clientes") — dentro do cálculo
    global da carga SAP (os números de cada conta continuam globais)."""
    varios = isinstance(cliente, (list, tuple, set))
    nomes = set(cliente) if varios else {cliente}
    painel = [p for p in out["painel"] if p.get("cliente") in nomes and not p.get("op_granel")]
    ordens = {p["ordem_pa"] for p in painel}
    peds = {p["pedido_cliente"] for p in painel}
    granel = [g for g in out.get("ops_granel") or [] if g["cliente"] in nomes]
    cods = {x["codigo"] for p in painel for x in p["insumos"]} | {c for g in granel for c in g["codigos"]}
    insumos = [i for i in out["insumos"] if i["codigo"] in cods]
    pedidos = {k: [p for p in v if p["codigo"] in cods] for k, v in out["pedidos"].items()}
    imp_ = dict(out["impacto"], linhas=[l for l in out["impacto"]["linhas"] if l.get("ordem_pa") in ordens])
    return dict(out, painel=painel, insumos=insumos, pedidos=pedidos, impacto=imp_, ops_granel=granel,
                pendentes=[x for x in out["pendentes"] if x["pedido"] in peds],
                faturados=[f for f in out.get("faturados", []) if f["cliente"] in nomes],
                lotes_vencer=alertas.filtrar(out, ordens),
                kpis=_kpis(painel, insumos, pedidos), cliente_carga=("TODOS" if varios else cliente), _ordens=ordens)


def _kpis(painel, insumos, pcs) -> dict:
    # programação vencida (data do PCP passou e o PA não foi finalizado) não está "no prazo": conta em "atrasam" até o PCP reprogramar
    sit = [("ATRASA - PROGRAMAÇÃO VENCIDA" if p.get("programacao_vencida") and p["situacao"] == "NO PRAZO" else p["situacao"]) for p in painel]
    return dict(pas=len(painel), no_prazo=sit.count("NO PRAZO"),
                atrasam_aguardam_pc=sum(1 for x in sit if x.startswith("ATRASA")),
                programacao_vencida=sum(1 for p in painel if p.get("programacao_vencida")),
                falta_comprar=sum(1 for x in sit if "COMPRAR" in x),
                produzidos=sum(1 for x in sit if x in ("PRODUZIDO", "PRODUZINDO", "REPROVADO")),
                sem_data=sit.count("SEM DATA"),
                priorizados=sum(1 for p in painel if p["prioridade"] not in (None, "")),
                insumos=len([i for i in insumos if not i["ignorado"]]),
                insumos_com_falta=len([i for i in insumos if not i["ignorado"] and i["falta_nas_datas"] < 0]),
                pcs_atrasados=len(pcs["atrasados"]))


def _limpa_desc(d: str) -> str:
    i = (d or "").rfind(" [estoque ")
    return d[:i] if i >= 0 and d.endswith("]") else (d or "")


def _rastreio_pcp(out, res, ent, forn):
    """Rastreio de cada insumo de cada linha (tela do PCP): quanto precisa, quanto está EM CASA para esta linha
    (estoque, na ordem da fila), o que falta, os pedidos de compra da conta (fornecedor, data, atraso, quanto de cada
    um vai para ESTA linha), quando completa e quanto ainda falta comprar."""
    hoje = ent.hoje
    por = {}
    for c in res.calc:
        if c.ignorado or c.pa_linha.fora or c.nec <= 0:
            continue
        G = c.disp
        pcs = sorted(res.pcs.get(c.g.codigo, []), key=lambda p: (p.data, str(p.numero)))
        r1x = getattr(c, "r1x", None)
        if r1x is not None:
            # WEB51: cliente que trocou a ordem dos PAs dele — o que esta linha recebeu vem do extrato (pedaço a pedaço)
            pec = r1x.get("pecas") or []
            em_casa = sum(x["qtd"] for x in pec if x["origem"] == "estoque")
            de_pc = {}
            for x in pec:
                if x["origem"] not in ("estoque", "comprar"):
                    de_pc[x["origem"]] = de_pc.get(x["origem"], 0.0) + x["qtd"]
            coberto = em_casa + sum(de_pc.values())
            lst = [dict(numero=str(p.numero), fornecedor=forn.get(f"{c.g.codigo}|{p.numero}", ""), quantidade=round(p.qtd, 4),
                        chega=_iso(p.data), atrasado=p.data < hoje, chega_tarde=bool(c.data_nec and c.data_nec < SEM_PREVISAO and p.data > c.data_nec),
                        para_esta_linha=round(de_pc.get(str(p.numero), 0.0), 4),
                        destino="esta" if de_pc.get(str(p.numero), 0.0) > 0 else "outros") for p in pcs]
            usados = [p.data for p in pcs if de_pc.get(str(p.numero), 0.0) > 0]
            completa = None if coberto < c.nec - 1e-9 else (max(usados) if usados else hoje)
            por[(c.pa_linha.ordem, c.g.codigo)] = dict(
                item=c.g.codigo.split("@")[0], codigo=c.g.codigo, descricao=_limpa_desc(c.g.descricao), um=c.g.um,
                precisa=round(c.nec, 4), precisa_ate=_iso(c.data_nec) if c.data_nec and c.data_nec < SEM_PREVISAO else None,
                em_casa=round(em_casa, 4), falta=round(c.nec - em_casa, 4), pedidos=lst,
                completa_em=None if completa is None or (completa < hoje) else _iso(completa),
                falta_comprar=round(max(0.0, c.nec - coberto), 4),
                situacao=("EM CASA" if em_casa >= c.nec - 1e-9 else
                          "FALTA COMPRAR" if coberto < c.nec - 1e-9 else
                          "DEPENDE DE PEDIDO DE COMPRA ATRASADO" if any(x["atrasado"] and x["para_esta_linha"] > 0 for x in lst) else
                          "COBERTO POR PEDIDO DE COMPRA"))
            continue
        antes = c.l - c.nec                       # o que as linhas à frente na fila já pegam
        em_casa = max(0.0, min(c.nec, G - antes))
        acum, coberto, completa, lst = G, em_casa, None if em_casa < c.nec - 1e-9 else hoje, []
        for p in pcs:
            ja_coberto = coberto >= c.nec - 1e-9
            acum += p.qtd
            novo = max(0.0, min(c.nec, acum - antes))
            vai = max(0.0, novo - coberto)
            destino = "esta" if vai > 0 else ("depois" if ja_coberto else "antes")
            coberto = max(coberto, novo)
            if completa is None and coberto >= c.nec - 1e-9:
                completa = p.data
            lst.append(dict(numero=str(p.numero), fornecedor=forn.get(f"{c.g.codigo}|{p.numero}", ""), quantidade=round(p.qtd, 4),
                            chega=_iso(p.data), atrasado=p.data < hoje, chega_tarde=bool(c.data_nec and c.data_nec < SEM_PREVISAO and p.data > c.data_nec),
                            para_esta_linha=round(vai, 4), destino=destino))
        por[(c.pa_linha.ordem, c.g.codigo)] = dict(
            item=c.g.codigo.split("@")[0], codigo=c.g.codigo, descricao=_limpa_desc(c.g.descricao), um=c.g.um,
            precisa=round(c.nec, 4), precisa_ate=_iso(c.data_nec) if c.data_nec and c.data_nec < SEM_PREVISAO else None,
            em_casa=round(em_casa, 4), falta=round(c.nec - em_casa, 4), pedidos=lst,
            completa_em=None if completa is None or (completa < hoje) else _iso(completa),
            falta_comprar=round(max(0.0, c.nec - coberto), 4),
            situacao=("EM CASA" if em_casa >= c.nec - 1e-9 else
                      "FALTA COMPRAR" if coberto < c.nec - 1e-9 else
                      "DEPENDE DE PEDIDO DE COMPRA ATRASADO" if any(x["atrasado"] and x["para_esta_linha"] > 0 for x in lst) else
                      "COBERTO POR PEDIDO DE COMPRA"))
    for p in out["painel"]:
        p["rastreio"] = [por[(p["ordem_pa"], x["codigo"])] for x in p["insumos"] if (p["ordem_pa"], x["codigo"]) in por]


def _enriquecer_carga_sap(out: dict, e: dict):
    """Carga SAP: cliente e valor (R$ com IPI) de cada linha do painel, dono de cada conta de insumo,
    clientes que usam cada insumo e o histórico de faturados (dashboard gerencial)."""
    info = e.get("linhas_info") or {}
    donos = e.get("donos") or {}
    out["carga_sap"] = bool(info)
    for p in out["painel"]:
        i = info.get(str(p["ordem_pa"]))
        if i:
            p.update(cliente=i["cliente"], valor=i["valor"], ped_lipson=i.get("ped_lipson", ""), linha_ped=i.get("linha_ped", ""), ped_doc_entry=i.get("ped_doc_entry", ""), ops=i.get("ops") or [],
                     status_producao=i.get("status_producao", ""), andamento=i.get("andamento") or [],
                     op_aberta=i.get("op_aberta"), estoque_pa=i.get("estoque_pa"), saldo_sem_op=i.get("saldo_sem_op"),
                     pa_expedicao=i.get("pa_expedicao") or 0.0, valor_estimado=i.get("valor_estimado"),
                     tipo_produto_sap=i.get("tipo_produto", ""), descricao_pa=i.get("descricao", ""),
                     data_pedido=i.get("data_pedido"))
    # R5: etapa de produção até a nota — Sem OP → Pesagem → Separação → Produção → APONTADO (aguardando faturamento)
    ult_apont = {}
    for a in e.get("apontamentos") or []:
        d_ = a.get("fim") or a.get("inicio")
        if d_ and str(a.get("op")):
            ult_apont[str(a["op"])] = max(ult_apont.get(str(a["op"]), ""), str(d_))
    for p in out["painel"]:
        p["etapa_producao"], p["apontado_em"] = etapa_producao(p, ult_apont)
        # 04/12/2026: PA no depósito -42 (EXPEDIÇÃO) = apontado e liberado, só falta faturar
        q_ = p.get("quantidade") or 0
        if q_ > 0 and (p.get("pa_expedicao") or 0) >= q_ - 1e-6:
            p["situacao_tela"] = "NA EXPEDIÇÃO - AGUARDA FATURAMENTO"
    usa = {}
    for p in out["painel"]:
        for x in p.get("insumos", []):
            if p.get("cliente"):
                usa.setdefault(x["codigo"], set()).add(p["cliente"])
    for i in out["insumos"]:
        if i["codigo"] in donos:
            i["dono"] = donos[i["codigo"]]
        if i["codigo"] in usa:
            i["clientes"] = sorted(usa[i["codigo"]])
        i["envio_cliente"] = envio_do_cliente(i["codigo"], donos.get(i["codigo"]))
    # R05 (revisão 03/12): quando TUDO o que falta na linha é material que o CLIENTE envia (industrialização), a tela não diz
    # "FALTA COMPRAR" — diz que falta o envio do cliente. A situação do cálculo (e as contas que usam "COMPRAR") não muda.
    for p in out["painel"]:
        sit = p.get("situacao") or ""
        faltam = [x for x in p.get("insumos") or [] if (x.get("falta") or 0) > 1e-9]
        if "COMPRAR" in sit and faltam and all(envio_do_cliente(x["codigo"], donos.get(x["codigo"])) for x in faltam):
            p["situacao_tela"] = sit.replace("FALTA COMPRAR", "FALTA ENVIO DO CLIENTE").replace("COMPRAR", "CLIENTE ENVIAR")
    out["faturados"] = e.get("faturados") or []
    forn = e.get("fornecedores") or {}
    for lst in (out["pedidos"]["todos"], out["pedidos"]["atrasados"]):
        for p in lst:
            if forn:
                p["fornecedor"] = forn.get(f"{p['codigo']}|{p['numero']}", "")
            # WEB50: de onde veio o PC — MRP SPS (portal da SPS) ou SAP (lançado direto no SAP); vazio = carga sem a coluna
            p["origem_pc"] = ((e.get("pc_linhas") or {}).get(f"{p['codigo']}|{p['numero']}") or {}).get("origem", "")
            # R7 — industrialização: PC para o cadastro do CLIENTE como fornecedor, no depósito -3x do cliente
            p["envio_cliente"] = envio_do_cliente(p["codigo"], donos.get(p["codigo"]))


def envio_do_cliente(codigo: str, dono) -> bool:
    """Insumo do estoque de industrialização do cliente (depósito -3x): quem compra/envia é o cliente."""
    return bool(dono and dono != "LIPSON" and "@" in codigo and codigo.split("@")[1].split("-")[-1][:1] == "3")


def linha_concluida(p: dict) -> bool:
    """Linha produzida por inteiro (sai da carteira aberta). Parte apontada + parte "Sem OP" ou OP com saldo NÃO está concluída —
    o restante ainda precisa ser programado/produzido. Mesmo critério em Resumo, PCP e Semana."""
    if p.get("situacao") == "PRODUZIDO" or p.get("etapa_producao") == "APONTADO":
        return True
    qtd = p.get("quantidade") or 0
    if qtd > 0 and (p.get("estoque_pa") or 0) >= qtd - 1e-6:
        return True
    partes = [x.strip().lower() for x in (p.get("status_producao") or "").split("·") if x.strip()]
    return bool(partes) and all("apontado" in x for x in partes) and not (p.get("saldo_sem_op") or 0) > 0.5 and not (p.get("op_aberta") or 0) > 0.5


def etapa_producao(p: dict, ult_apont: dict | None = None) -> tuple[str, str | None]:
    """(etapa, apontado_em): SEM OP / OP ABERTA / PESAGEM / SEPARAÇÃO / PRODUÇÃO / APONTADO PARCIAL / APONTADO (todo o pedido
    produzido, aguardando a nota). APONTADO só quando a quantidade inteira está pronta: OP apontada sem saldo a produzir e sem
    parte sem OP, ou o PA no estoque cobrindo o pedido."""
    st = (p.get("status_producao") or "").lower()
    qtd = p.get("quantidade") or 0
    ops = [str(o) for o in p.get("ops") or []]
    quando = max((ult_apont or {}).get(o, "") for o in ops) if ops else ""
    falta_op = (p.get("saldo_sem_op") or 0) > 0.5          # parte do pedido ainda sem OP: não está todo produzido
    aberta = (p.get("op_aberta") or 0) > 0.5                # OP com saldo a produzir
    if (qtd > 0 and (p.get("estoque_pa") or 0) >= qtd - 1e-6) or p.get("situacao") == "PRODUZIDO" \
            or ("apontado" in st and not falta_op and not aberta):
        return "APONTADO", (quando[:10] or None)
    if (p.get("estoque_pa") or 0) > 0 or ("apontado" in st and aberta):
        return "APONTADO PARCIAL", (quando[:10] or None)    # parte pronta; o restante ainda na OP ou sem OP
    if falta_op and not aberta:
        return "SEM OP", None                               # a OP apontada não cobre esta linha (nada pronto no estoque de PA)
    for chave, nome in (("produção", "PRODUÇÃO"), ("separação", "SEPARAÇÃO"), ("pesagem", "PESAGEM")):
        if chave in st:
            return nome, None
    if "op " in st and "sem op" not in st:
        return "OP ABERTA", None
    return "SEM OP", None


def serializar(res, ent, ids, pend) -> dict:
    por_pa = {}
    for c in res.calc:
        por_pa.setdefault(c.pa_linha.ordem, []).append(c)
    painel = []
    for c in sorted(res.carteira, key=lambda c: c.rank_painel):
        ident = ids[c.ordem]
        linhas = sorted([x for x in por_pa.get(c.ordem, []) if x.w is not None], key=lambda x: x.x)
        painel.append(dict(
            ordem_pa=c.ordem, pa=c.pa, produto=c.descricao, quantidade=c.qtde, pedido_cliente=ident[1],
            entrega_pdv=_iso(c.entrega_pdv), ocorrencia=ident[3],
            data_manual=_iso(c.decisao.data_manual), prioridade=c.decisao.prioridade, prioridade_geral=c.decisao.prioridade_geral, situacao_pa=c.decisao.situacao,
            lt_producao=c.decisao.lt_producao, lt_considerado=c.lt, observacao=c.decisao.observacao,
            entrega_considerada=_iso(c.entrega), ordem_atendimento=None if c.fora else c.rank_com_prio,
            insumos_ate=_iso(c.data_insumos), insumos_em_falta=c.insumos_em_falta,
            protegida=c.ordem in (getattr(ent, "protegido", None) or {}), protecao_usada=c.ordem in getattr(res, "protegidas", set()),
            completos_em=_iso(c.completos_em) if isinstance(c.completos_em, int) else c.completos_em,
            previsao=_iso(c.previsao), atraso=c.atraso, situacao=c.situacao,
            o_que_falta="" if c.fora else _o_que_falta([x for x in por_pa.get(c.ordem, []) if x.w is not None], res, ent.hoje),
            mensagem=textos.mensagem_cliente(c, ent.hoje),
            insumos=[dict(codigo=x.g.codigo, codigo_cliente=ent.codigo_cliente.get(x.g.codigo, ""), descricao=x.g.descricao, um=x.g.um, saldo_antes=x.m + x.nec,
                          necessidade=x.g.necessidade, saldo_apos=x.m,
                          atendido=x.g.necessidade if c.fora else x.nec - x.n, falta=x.n, pc_cobre=x.n - x.ae,
                          comprar=x.ae, chega_em=None if x.af == 0 else ("sem previsão" if x.af >= SEM_PREVISAO else _iso(x.af)),
                          situacao=x.status, posicao=x.rank_ins, por_que_posicao=x.pos_motivo) for x in linhas]))
    por_cod = {}
    for c in res.calc:
        por_cod.setdefault(c.g.codigo, []).append(c)
    insumos = []
    for v in sorted(res.insumos.values(), key=lambda v: (v["ignorado"], v.get("ordem", 10**9))):
        d = dict(v)
        d["o_que_fazer_planilha"] = d["o_que_fazer"]
        if not d["ignorado"] and d["falta_nas_datas"] < 0:
            pln = textos.plano_insumo(d["codigo"], por_cod[d["codigo"]], res.pcs.get(d["codigo"], []), d["disponivel"],
                                      d["lead_time"], ent.hoje, d["um"])
            d["o_que_fazer"], d["proxima_acao"] = pln["texto"], pln["proxima_acao"]
            d["plano"] = _plano_json(pln)
        else:
            d["o_que_fazer"], d["proxima_acao"], d["plano"] = "", "", None
        d["pas_com_falta"] = _pas_com_falta(por_cod.get(d["codigo"], []), d["um"])
        d["pedidos_do_insumo"] = _pedidos_txt(res.pcs.get(d["codigo"], []), d["um"], ent.hoje)
        if d["plano"]:
            d["comprar_por_mes"] = ", ".join(
                f"{p['rotulo'].lower()}: {textos.br(p['comprar']['quantidade'])} {d['um']}" for p in d["plano"]["passos"] if p["comprar"])
        d["alerta_excesso"], d["alerta_grave"] = textos.alerta_excesso(d["disponivel"], d["pedidos_abertos"], d["necessidade_total"],
                                                                       d["um"], d["ignorado"])
        d["sobra"] = (min(d["pedidos_abertos"], d["disponivel"] + d["pedidos_abertos"] - d["necessidade_total"])
                      if d["alerta_excesso"] else 0.0)
        d["precisa_ate"] = _iso(d["precisa_ate"])
        d["pedir_ate"] = _iso(d["pedir_ate"])
        d.pop("ordem_rank", None)
        insumos.append(d)
    pcs = pedidos_compra(res, ent.hoje)
    for lst in (pcs["todos"], pcs["atrasados"]):
        for p_ in lst:
            p_["codigo_cliente"] = ent.codigo_cliente.get(p_["codigo"], "")
    for lst in (pcs["todos"], pcs["atrasados"]):
        for p in lst:
            p["data"] = _iso(p["data"])
            p["data_original"] = _iso(p["data_original"])
    imp_ = impacto(res)
    for it in imp_["linhas"]:
        for k in ("passaram", "deixaram", "o_que_falta_depois"):
            it[k] = it.pop(k + "_txt", it.get(k))
        for k in ("entrega", "previsao_antes", "previsao_depois"):
            it[k] = _iso(it[k]) if isinstance(it[k], int) else it[k]
    kpis = _kpis(painel, insumos, pcs)
    return dict(hoje=_iso(ent.hoje), kpis=kpis, painel=painel, insumos=insumos, pedidos=pcs, impacto=imp_,
                pendentes=pend)


def _pas_com_falta(linhas, um) -> str:
    out = []
    for c in linhas:
        if c.n <= 0:
            continue
        pl = c.pa_linha
        ped = pl.pedido_cliente if pl.pedido_cliente not in (None, "") else "sem pedido"
        ent_ = textos.dt(pl.entrega) if pl.entrega else "sem data"
        out.append(f"• {pl.pa} (pedido {ped.split(' · ')[-1]}, entrega {ent_}) {re.sub(r'^\[[^\]]*\] ', '', pl.descricao or '')[:40]}: falta {textos.br(c.n)} {um}")
    return "\n".join(out)


def _pedidos_txt(pcs, um, hoje) -> str:
    out = []
    for p in sorted(pcs, key=lambda p: p.data):
        t = f"PC {p.numero}: {textos.br(p.qtd)} {um} — "
        t += f"ATRASADO (era para {textos.dt(p.data)})" if p.data < hoje else ("chega hoje" if p.data == hoje else f"chega {textos.dt(p.data)}")
        if p.origem != "SAP":
            t += f" ({p.origem})"
        out.append(t)
    return "\n".join(out)


def _o_que_falta(linhas, res, hoje) -> str:
    ordenadas = sorted(linhas, key=lambda c: c.x)[:45]
    return "\n".join(t for t in (textos.falta_linha(c, res.pcs.get(c.g.codigo, []), hoje, res.insumos.get(c.g.codigo, {}).get("codigo_cliente")) for c in ordenadas) if t)


def _plano_json(pln: dict) -> dict:
    passos = []
    for p in pln["passos"]:
        q = dict(p, ate=_iso(p["ate"]), de=_iso(p["de"]), ate_original=_iso(p["ate_original"]),
                 cobrar=[dict(x, data=_iso(x["data"])) for x in p["cobrar"]],
                 antecipar=[dict(a, chegada=_iso(a["chegada"])) for a in p["antecipar"]])
        if p["comprar"]:
            c = dict(p["comprar"])
            for k in ("pedir_ate", "chega_se_pedir_hoje"):
                if k in c:
                    c[k] = _iso(c[k])
            q["comprar"] = c
        passos.append(q)
    r = dict(pln["resumo"], primeira_data=_iso(pln["resumo"]["primeira_data"]) if pln["resumo"]["primeira_data"] else None)
    return dict(passos=passos, resumo=r)


def extrato_insumo(out: dict, codigo: str) -> dict:
    ex = extrato(out["_res"], codigo)
    if not ex:
        return {}
    for m in ex["movimentos"]:
        m["entrega"] = _iso(m["entrega"])
        m["pc_chega"] = _iso(m["pc_chega"]) if m["pc_chega"] and m["pc_chega"] < SEM_PREVISAO else None
        m["insumo_chega"] = ("sem previsão" if m["insumo_chega"] and m["insumo_chega"] >= SEM_PREVISAO else _iso(m["insumo_chega"]))
        for p in m["pcs_entram"]:
            p["data"] = _iso(p["data"])
        m["precisa_ate"] = _iso(m["precisa_ate"]) if m["precisa_ate"] < SEM_PREVISAO else None
    ex["pedidos"] = [dict(numero=p.numero, quantidade=p.qtd, data=_iso(p.data), origem=p.origem) for p in ex["pedidos"]]
    ex["insumo"] = next((i for i in out["insumos"] if i["codigo"] == codigo), None)   # já serializado, com os textos claros
    return ex if ex["insumo"] else None


def publico(out: dict) -> dict:
    return {k: v for k, v in out.items() if not k.startswith("_")}
