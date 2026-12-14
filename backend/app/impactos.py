"""IMPACTO DAS MUDANÇAS — comparação antes × depois da carteira inteira (todos os clientes) e histórico.

Toda mudança gravada que muda a fila (prioridade, data manual, situação, prazo de produção, programação do PCP, ajuste de
pedido de compra, simulação gravada) registra em `impactos_historico` quem fez, quando, o quê, o motivo e as linhas —
de qualquer cliente — que pioraram ou melhoraram. Prioridade/data manual do planejador que piora outra linha exige motivo.
"""
from __future__ import annotations

import datetime as dt
import json

from . import db

MOTIVOS_PRIORIZACAO = ("Pedido urgente do cliente", "Data combinada com o cliente", "Prioridade da diretoria", "Prioridade do PCP / produção",
                       "Falta de material em outro pedido", "Correção de data / cadastro", "Outro")


def _ident(p: dict) -> tuple:
    return (p["pa"], p["pedido_cliente"] or "", p["entrega_pdv"] or None, p["ocorrencia"])


def _estado(p: dict) -> dict:
    return dict(em_casa=bool(p.get("material_em_casa")), completo_em=p.get("material_completo_em"), previsao=p.get("previsao"),
                atraso=p.get("atraso") or 0, situacao=p.get("situacao") or "", ordem=p.get("ordem_atendimento"),
                n_falta=int(p.get("insumos_em_falta") or 0))


def perdem_material(cmp_: dict) -> list[dict]:
    """WEB48: dos que pioram, os PAs que estavam com TUDO em casa e deixam de estar (ou ficam sem data do material)."""
    out = []
    for x in cmp_.get("pioraram") or []:
        a, d = x.get("antes") or {}, x.get("depois") or {}
        if (a.get("em_casa") and not d.get("em_casa")) or (a.get("completo_em") and not d.get("completo_em")):
            out.append(dict(cliente=x.get("cliente") or "", pedido=x.get("pedido") or "", pa=x.get("pa"), produto=x.get("produto") or "",
                            valor=x.get("valor"), antes="em casa" if a.get("em_casa") else f"completo {a.get('completo_em')}",
                            depois="em casa" if d.get("em_casa") else (f"completo {d.get('completo_em')}" if d.get("completo_em") else "falta comprar")))
    return out


def _prev(d):
    """Previsão comparável: data ISO, ou '9999' quando não há previsão (falta comprar)."""
    return _dd(d) or "9999"


def _diff(ea: dict, ed: dict) -> tuple[list[str], list[str]]:
    """A COMPARAÇÃO ÚNICA do portal (simulação, prioridade, programação do PCP, pedido de compra, histórico):
    uma linha PIORA se perde o material em casa, o material completo fica mais tarde (ou sem previsão), a previsão de
    entrega fica mais tarde (ou sem previsão), o atraso aumenta ou passa a faltar MAIS insumos. MELHORA no contrário."""
    ruim, bom = [], []
    if ea["em_casa"] and not ed["em_casa"]:
        ruim.append("perde o material em casa" + (f" (completo só em {_br(ed['completo_em'])})" if ed["completo_em"] else " (passa a faltar comprar)"))
    elif not ea["em_casa"] and ed["em_casa"]:
        bom.append("passa a ter todo o material em casa")
    elif _prev(ea["completo_em"]) < _prev(ed["completo_em"]):
        ruim.append(f"material completo passa de {_br(ea['completo_em'])} para {_br(ed['completo_em']) if ed['completo_em'] else 'sem previsão (falta comprar)'}")
    elif _prev(ea["completo_em"]) > _prev(ed["completo_em"]):
        bom.append(f"material completo passa de {_br(ea['completo_em']) if ea['completo_em'] else 'sem previsão'} para {_br(ed['completo_em'])}")
    if _prev(ea["previsao"]) < _prev(ed["previsao"]):
        ruim.append(f"previsão de entrega passa de {_br(ea['previsao'])} para {_br(ed['previsao']) if _dd(ed['previsao']) else 'sem previsão'}")
    elif _prev(ea["previsao"]) > _prev(ed["previsao"]):
        bom.append(f"previsão de entrega passa de {_br(ea['previsao']) if _dd(ea['previsao']) else 'sem previsão'} para {_br(ed['previsao'])}")
    if ed["atraso"] > ea["atraso"]:
        ruim.append(f"atraso passa de {ea['atraso']} para {ed['atraso']} dia(s)")
    elif ed["atraso"] < ea["atraso"]:
        bom.append(f"atraso passa de {ea['atraso']} para {ed['atraso']} dia(s)")
    if ed["n_falta"] > ea["n_falta"]:
        ruim.append(f"insumos em falta passam de {ea['n_falta']} para {ed['n_falta']}")
    elif ed["n_falta"] < ea["n_falta"]:
        bom.append(f"insumos em falta passam de {ea['n_falta']} para {ed['n_falta']}")
    return ruim, bom


def _br(d):
    d = str(d or "")
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 and d[4] == "-" else (d or "sem previsão")


EPS = 1e-6


def _dd(d):
    return d if isinstance(d, str) and len(d) >= 10 and d[4] == "-" else None


def por_que(q: dict | None, p: dict, depois: dict, alvos_linhas: list[dict] | None = None, piora=True) -> list[dict]:
    """Insumo a insumo, por que a linha piorou (ou melhorou): quanto passou a faltar, se há pedido de compra (nº,
    fornecedor, quando chega), se não há (lead time, pedir até, chega se pedir hoje) e o que dá para fazer."""
    import datetime as _dt
    hoje = _dt.date.fromisoformat(depois["hoje"])
    ant = {x["codigo"]: x for x in (q or {}).get("insumos") or []}
    ins = {i["codigo"]: i for i in depois.get("insumos") or []}
    pcs = {}
    for pc in (depois.get("pedidos") or {}).get("todos") or []:
        pcs.setdefault(pc["codigo"], []).append(pc)
    usa_alvo = {}
    for a in alvos_linhas or []:
        for x in a.get("insumos") or []:
            usa_alvo.setdefault(x["codigo"], []).append(a)
    out = []
    for x in p.get("insumos") or []:
        y = ant.get(x["codigo"]) or {}
        fa, fd = float(y.get("falta") or 0), float(x.get("falta") or 0)
        ca, cd = _dd(y.get("chega_em")) or ("9999" if y.get("chega_em") else ""), _dd(x.get("chega_em")) or ("9999" if x.get("chega_em") else "")
        pior = fd > fa + EPS or (fd > EPS and (cd or "") > (ca or ""))
        melhor = fd < fa - EPS or (fa > EPS and (cd or "9999") < (ca or "9999"))
        if (piora and not pior) or (not piora and not melhor):
            continue
        i = ins.get(x["codigo"]) or {}
        um = x.get("um") or i.get("um") or ""
        lista = sorted(pcs.get(x["codigo"], []), key=lambda r: r.get("data") or "")
        pedidos = [dict(numero=r["numero"], fornecedor=r.get("fornecedor") or "", quantidade=r.get("quantidade"), data=r.get("data"),
                        atrasado=bool(r.get("data") and r["data"] < depois["hoje"])) for r in lista if (r.get("quantidade") or 0) > 0]
        lt = i.get("lead_time")
        dono = i.get("dono") or ""
        envia = bool(dono and dono != "LIPSON" and "@" in x["codigo"] and x["codigo"].split("@")[1].split("-")[-1][:1] == "3")
        fazer = []
        if fd > EPS:
            if x.get("pc_cobre", 0) > EPS:
                nums = ", ".join(r["numero"] for r in pedidos) or "do pedido de compra"
                fazer.append(f"antecipar {_n(x['pc_cobre'])} {um} do PC {nums}")
            if x.get("comprar", 0) > EPS:
                if envia:
                    fazer.append(f"cobrar do cliente o envio de {_n(x['comprar'])} {um}")
                elif lt in (None, ""):
                    fazer.append(f"comprar {_n(x['comprar'])} {um} (sem lead time cadastrado)")
                else:
                    pedir = i.get("pedir_ate")
                    fazer.append(f"comprar {_n(x['comprar'])} {um}" + (f" até {_br(pedir)}" if pedir else "")
                                 + f" — pedindo hoje chega {_br((hoje + _dt.timedelta(days=int(lt))).isoformat())}")
        lipson = (dono or "LIPSON") == "LIPSON" and not envia
        quem = [a for a in usa_alvo.get(x["codigo"], []) if a is not p]
        levou = [f"{a['pa']} (pedido {(a.get('pedido_cliente') or '').split(' · ')[-1] or '—'}"
                 + (f", cliente {a.get('cliente')}" if lipson and a.get("cliente") else "") + ")" for a in quem]
        out.append(dict(item=x["codigo"].split("@")[0], codigo=x["codigo"], descricao=(x.get("descricao") or "").split(" [estoque ")[0], um=um,
                        lipson=lipson,
                        falta_antes=round(fa, 4), falta_depois=round(fd, 4), chega_antes=y.get("chega_em"), chega_depois=x.get("chega_em"),
                        tem_pedido=bool(pedidos), pedidos=pedidos[:4], lead_time=lt, pedir_ate=i.get("pedir_ate"),
                        chega_se_pedir_hoje=(hoje + _dt.timedelta(days=int(lt))).isoformat() if lt not in (None, "") else None,
                        cliente_envia=envia, levou=levou[:4], fazer="; ".join(fazer),
                        quem=[dict(pa=a["pa"], pedido=(a.get("pedido_cliente") or "").split(" · ")[-1], cliente=a.get("cliente") or "") for a in quem]))
    return out


def _n(v):
    return f"{(v or 0):,.0f}".replace(",", ".")


def comparar(antes: dict, depois: dict, alvos: set | None = None) -> dict:
    """{alvos: [...], pioraram: [...], melhoraram: [...]} — cada item com o estado antes e depois e o motivo em texto."""
    a = {_ident(p): p for p in antes["painel"]}
    alvos = alvos or set()
    pio, mel, alv = [], [], []
    for p in depois["painel"]:
        k = _ident(p)
        q = a.get(k)
        if q is None or p.get("op_granel"):          # OP de granel sem pedido não é pedido de cliente
            continue
        ea, ed = _estado(q), _estado(p)
        base = dict(ordem_pa=p.get("ordem_pa"), entrega_pdv=p.get("entrega_pdv"), ocorrencia=p.get("ocorrencia"),
                    cliente=p.get("cliente") or "", pedido=p["pedido_cliente"], pa=p["pa"], produto=p["produto"],
                    entrega=p.get("entrega_considerada"), valor=p.get("valor"), programado=bool(p.get("data_programada")), antes=ea, depois=ed,
                    _p=p, _q=q)
        if k in alvos:
            alv.append(base)
            continue
        ruim, bom = _diff(ea, ed)
        if ruim:
            pio.append(dict(base, motivo="; ".join(ruim)))
        elif bom:
            mel.append(dict(base, motivo="; ".join(bom)))
    # insumo a insumo: por que piorou / melhorou (e o que a linha alterada ganhou ou perdeu)
    lin_d = {_ident(p): p for p in depois["painel"]}
    alvo_l = [lin_d[k] for k in alvos if k in lin_d]
    for lst, piora in ((pio, True), (mel, False)):
        for x in lst:
            p, q = x.pop("_p"), x.pop("_q")
            x["insumos"] = por_que(q, p, depois, alvo_l, piora)
            x["causa"] = causa_texto(x, piora)
    for x in alv:
        p, q = x.pop("_p"), x.pop("_q")
        x["insumos"] = por_que(q, p, depois, alvo_l, True) + [dict(z, ganhou=True) for z in por_que(q, p, depois, None, False)]
        ruim, bom = _diff(x["antes"], x["depois"])
        x["efeito"] = "PIOROU" if ruim else "MELHOROU" if bom else "SEM MUDANÇA"
        x["motivo"] = "; ".join(ruim or bom)
        if not ruim and not bom:
            x["sem_efeito"] = sem_efeito(p, depois)
    pio.sort(key=lambda x: (x["entrega"] or "9999"))
    mel.sort(key=lambda x: (x["entrega"] or "9999"))
    return dict(alvos=alv, pioraram=pio, melhoraram=mel)


def causa_texto(x: dict, piora: bool) -> str:
    """Frase do porquê, agrupada por PA: "Piorou porque o PA00050015 (pedidos BRA0040, BRA0041 · cliente BRAÉ) passou na frente
    em 3 insumo(s) do estoque Lipson: A, B, C". Mostra o cliente quando o insumo é da Lipson (comum a vários clientes) e só os
    PAs quando é do estoque do próprio cliente."""
    grupos: dict = {}
    pcs = []
    for i in x.get("insumos") or []:
        for q in i.get("quem") or []:
            g = grupos.setdefault(q["pa"], dict(pedidos=[], lipson=[], cliente=[], nome=q["cliente"]))
            if q["pedido"] and q["pedido"] not in g["pedidos"]:
                g["pedidos"].append(q["pedido"])
            lst = g["lipson"] if i.get("lipson") else g["cliente"]
            if i["descricao"] not in lst:
                lst.append(i["descricao"])
        if not i.get("quem") and piora and i.get("chega_depois") != i.get("chega_antes") and i.get("pedidos"):
            pcs.append(f"o pedido de compra do {i['item']} chega {_br(i.get('chega_depois'))}")
    partes = []
    for pa, g in list(grupos.items())[:3]:
        cli = g["nome"] if g["lipson"] else ""
        quem = f"o {pa} (pedido{'s' if len(g['pedidos']) > 1 else ''} {', '.join(g['pedidos'][:4]) or '—'}" + (f" · cliente {cli}" if cli else "") + ")"
        onde = []
        for rot, lst in (("do estoque Lipson", g["lipson"]), ("do estoque do cliente", g["cliente"])):
            if lst:
                onde.append(f"{len(lst)} insumo(s) {rot}: {', '.join(lst[:3])}{'…' if len(lst) > 3 else ''}")
        # piora: o alvo foi para a frente e usou o insumo; melhora: o alvo foi para trás (perdeu prioridade/data) e liberou o insumo
        partes.append(f"{quem} {'passou na frente' if piora else 'saiu da frente (foi para trás na fila) e liberou'} em " + " e ".join(onde))
    if len(grupos) > 3:
        partes.append(f"e mais {len(grupos) - 3} PA(s)")
    partes += pcs[:2]
    if not partes:
        return ""
    return ("Piorou porque " if piora else "Melhorou porque ") + "; ".join(partes) + "."


def sem_efeito(p: dict, depois: dict) -> str:
    """Por que a linha alterada (ex.: priorizada) NÃO mudou — para o planejador entender o "não aconteceu nada"."""
    if p.get("material_em_casa"):
        return "Já tinha todo o material em casa: a mudança não altera o material desta linha."
    sem_saida = [x for x in p.get("insumos") or [] if (x.get("comprar") or 0) > EPS]
    if sem_saida:
        nomes = ", ".join(f"{x['codigo'].split('@')[0]}" for x in sem_saida[:4])
        return (f"Falta insumo que não tem estoque nem pedido de compra ({nomes}): passar na frente não resolve — precisa comprar"
                " (ou cobrar o envio do cliente).")
    mesma = [q for q in depois["painel"] if q is not p and (q.get("cliente") or "") == (p.get("cliente") or "")
             and p.get("prioridade") not in (None, "") and q.get("prioridade") == p.get("prioridade")]
    if mesma:
        return (f"Há {len(mesma)} outro(s) PA(s) do mesmo cliente com a mesma prioridade {p['prioridade']:g}: entre eles manda a data de "
                "entrega, então a ordem continua igual. Use números diferentes (1, 2, 3…).")
    if any((x.get("pc_cobre") or 0) > EPS for x in p.get("insumos") or []):
        return "O que falta só chega com pedido de compra: mudar a ordem não traz o material antes — é preciso antecipar o pedido."
    return "A posição na fila mudou, mas não o suficiente para pegar material de outra linha."


def registrar(s, u, acao: str, cmp_: dict, cliente_id=None, cliente="", pa="", pedido="", descricao="", motivo="", observacao=""):
    """Grava o histórico (mesmo quando nada piorou — fica o registro de quem mudou o quê)."""
    afetados = sorted({x["cliente"] for x in cmp_["pioraram"] if x["cliente"]})
    h = db.ImpactoHistorico(usuario_id=u.id if u else None, acao=acao[:30], cliente_id=cliente_id, cliente=cliente or "", pa=pa or "",
                            pedido=pedido or "", descricao=descricao or "", motivo=motivo or "", observacao=observacao or "",
                            n_pioraram=len(cmp_["pioraram"]), n_melhoraram=len(cmp_["melhoraram"]), clientes_afetados="; ".join(afetados),
                            afeta_outro_cliente=any(c != cliente for c in afetados),
                            dados=json.dumps(cmp_, ensure_ascii=False, default=str))
    s.add(h)
    try:                                   # R4: histórico do material das linhas que mudaram, com a causa e quem fez
        from . import material
        material.registrar_mudanca(s, cmp_, acao, descricao or acao, u.id if u else None)
    except Exception:                      # noqa: BLE001 — o histórico do material nunca pode impedir a gravação
        import logging
        logging.getLogger(__name__).exception("histórico do material")
    return h


def json_hist(h: db.ImpactoHistorico, nomes: dict) -> dict:
    return dict(id=h.id, quando=h.quando.isoformat(timespec="minutes") if h.quando else None, usuario=nomes.get(h.usuario_id, ""),
                acao=h.acao, cliente=h.cliente or "", pa=h.pa or "", pedido=h.pedido or "", descricao=h.descricao or "", motivo=h.motivo or "",
                observacao=h.observacao or "", n_pioraram=h.n_pioraram or 0, n_melhoraram=h.n_melhoraram or 0,
                clientes_afetados=[c for c in (h.clientes_afetados or "").split("; ") if c], afeta_outro_cliente=bool(h.afeta_outro_cliente),
                **json.loads(h.dados or "{}"))


def linha_antes(antes: dict | None, chave: dict) -> dict | None:
    """A linha do painel ANTES da mudança (para escrever de → para no histórico)."""
    if not antes or not isinstance(chave, dict):
        return None
    k = (chave.get("pa"), chave.get("pedido") or "", chave.get("entrega_pdv") or None, int(chave.get("ocorrencia") or 1))
    return next((p for p in antes.get("painel") or [] if _ident(p) == k), None)


def _num_ou(v, vazio):
    return vazio if v in (None, "") else f"{float(v):g}"


def de_para(campos: dict, ant: dict | None) -> list[str]:
    """Textos "prioridade sem → 3", "data manual 01/02/2027 → 16/02/2027" (sem o 'de' quando não se sabe o estado anterior)."""
    partes = []
    if "prioridade" in campos:
        novo = _num_ou(campos["prioridade"], "sem prioridade")
        partes.append(f"prioridade {_num_ou(ant.get('prioridade'), 'sem')} → {novo}" if ant is not None else
                      (f"prioridade {novo}" if campos["prioridade"] is not None else "prioridade apagada"))
    if "prioridade_geral" in campos:
        novo = _num_ou(campos["prioridade_geral"], "sem prioridade geral")
        partes.append(f"prioridade geral {_num_ou(ant.get('prioridade_geral'), 'sem')} → {novo}" if ant is not None else
                      (f"prioridade geral {novo}" if campos["prioridade_geral"] is not None else "prioridade geral apagada"))
    if "data_manual" in campos:
        novo = _br(campos["data_manual"]) if campos["data_manual"] else "sem data manual (volta à data do pedido)"
        if ant is not None:
            de = _br(ant["data_manual"]) if ant.get("data_manual") else f"data do pedido {_br(ant.get('entrega_pdv'))}" if ant.get("entrega_pdv") else "sem data"
            partes.append(f"data manual {de} → {novo}")
        else:
            partes.append(f"data manual {novo}" if campos["data_manual"] else "data manual apagada")
    return partes


def descreve_decisao(campos: dict, ant: dict | None = None) -> tuple[str, str]:
    """(ação, texto) de uma mudança de decisão do planejador; ant = a linha antes da mudança (para o de → para)."""
    partes, acao = de_para(campos, ant), "DECISÃO"
    if "prioridade" in campos:
        acao = "PRIORIDADE"
    if "prioridade_geral" in campos:
        acao = "PRIORIDADE GERAL"
    if "data_manual" in campos:
        acao = "DATA MANUAL" if acao == "DECISÃO" else acao
    if "situacao" in campos:
        acao = "SITUAÇÃO" if acao == "DECISÃO" else acao
        partes.append(f"situação {campos['situacao']}")
    if "lt_producao" in campos:
        acao = "PRAZO" if acao == "DECISÃO" else acao
        partes.append(f"prazo de produção {campos['lt_producao']} dias" if campos["lt_producao"] is not None else "prazo de produção padrão")
    if "observacao" in campos:
        partes.append("observação alterada")
    return acao, "; ".join(partes) or "sem mudança"


def causas(out: dict) -> dict:
    """Aba de impacto em TODOS os clientes: para cada linha que piorou com a fila atual (prioridades + programação)
    em relação à fila só pela data, quem passou na frente dela usando o mesmo insumo e por quê."""
    pnl = {p["ordem_pa"]: p for p in out["painel"]}
    lin = {l["ordem_pa"]: l for l in out["impacto"]["linhas"]}
    cods = {o: {x["codigo"] for x in p.get("insumos", [])} for o, p in pnl.items()}
    pos = {o: {x["codigo"]: x.get("posicao") for x in p.get("insumos", [])} for o, p in pnl.items()}
    # só conta como causa quem passou na frente num insumo que FALTA para a linha que piorou
    falta = {o: {x["codigo"] for x in p.get("insumos", []) if (x.get("falta") or 0) > 0} for o, p in pnl.items()}
    quem = []
    for o, l in lin.items():
        p = pnl.get(o)
        if p is None or not isinstance(l.get("ordem_atendimento"), int):
            continue
        if l.get("prioridade") not in (None, "") or p.get("data_programada") or p.get("prioridade_geral") not in (None, ""):
            quem.append(o)
    res = {}
    for o, l in lin.items():
        if not str(l.get("efeito", "")).startswith("PIOROU") or not isinstance(l.get("ordem_atendimento"), int):
            continue
        cs = []
        for q in quem:
            if q == o or (lin[q].get("ordem_por_data") or 0) <= (l.get("ordem_por_data") or 0):
                continue
            # passou na frente NESTE insumo (fila por insumo — regra R1)
            alvo = falta[o] or cods[o]
            comuns = [c for c in cods[q] & alvo if (pos[q].get(c) or 10**9) < (pos[o].get(c) or 10**9)]
            if not comuns:
                continue
            pq, lq = pnl[q], lin[q]
            if (not pq.get("data_programada") and pq.get("prioridade_geral") in (None, "")
                    and (pq.get("cliente") or "") != (pnl[o].get("cliente") or "")):
                continue     # prioridade do planejador só reordena o próprio cliente (R1): não é causa de piora em outro cliente
            if pq.get("data_programada"):
                tipo, det = "programação do PCP", f"programado para {_br(pq['data_programada'])}"
            elif pq.get("prioridade_geral") not in (None, ""):
                tipo, det = "prioridade geral (PCP/Gestor)", f"prioridade geral {pq['prioridade_geral']:g}"
            else:
                tipo, det = "prioridade do planejador", (f"prioridade {lq['prioridade']:g}" if lq.get("prioridade") not in (None, "") else "data de entrega mais cedo")
            cs.append(dict(ordem_pa=q, cliente=pq.get("cliente") or "", pedido=pq["pedido_cliente"], pa=pq["pa"], tipo=tipo, detalhe=det,
                           insumos=sorted(c.split("@")[0] for c in comuns)[:6]))
        res[o] = cs
    return res


def mascarar_linha(l: dict, vis: set, acao: str, alvo_cli: str) -> dict:
    """WEB48: uma linha do impacto (piorou/melhorou) para quem só vê os próprios clientes — de outro cliente, só o nome
    (quem passou na frente, 'levou', a causa)."""
    from . import material
    l = dict(l)
    ins = []
    for i in l.get("insumos") or []:
        i = dict(i)
        i["quem"] = [q if q.get("cliente") in vis else dict(pa="", pedido="", cliente=q.get("cliente") or "") for q in i.get("quem") or []]
        lev = []
        for t in i.get("levou") or []:
            c_ = str(t).rsplit(", cliente ", 1)[-1].rstrip(")") if ", cliente " in str(t) else l.get("cliente")
            lev.append(t if c_ in vis else f"um pedido do cliente {c_}")
        i["levou"] = lev
        ins.append(i)
    l["insumos"] = ins
    if l.get("causa") and any(q.get("cliente") and q["cliente"] not in vis for i in l.get("insumos") or [] for q in i.get("quem") or []):
        l["causa"] = material.causa_publica_mudanca(acao, l.get("cliente") or "", l, alvo_cli)
    return l
