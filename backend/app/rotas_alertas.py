"""CENTRAL DE AVISOS, PENDÊNCIAS, INDICADORES e análises novas (compras em excesso, estoque de segurança, OTIF,
fornecedores, capacidade, insumos a vencer).

Os avisos são calculados na hora a partir da última carga (não ficam gravados); o que fica gravado é quem já leu
cada aviso. O mesmo cálculo alimenta o e-mail diário (emailer.py) quando a TI ativar o envio.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import alertas, db, servico
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_gestor import classe_mes, dia_corte, grupo_pa
from .rotas_pcp import _linhas, acompanhamento

router = APIRouter()
EDITA_CONFIG = ("ADMIN", "GESTOR")
EDITA_ES = ("ADMIN", "GESTOR", "COMPRADOR")
VE_COMPRAS = ("ADMIN", "GESTOR", "COMPRADOR", "PCP", "PLANEJADOR")
NOMES_PERFIL = dict(ADMIN="Administrador", PLANEJADOR="Planejador", CONSULTA="Consulta", PCP="PCP", GESTOR="Gestor", COMPRADOR="Comprador",
                    COMERCIAL="Comercial")

CONFIG_PADRAO = dict(limite_excesso_pct=alertas.LIMITE_EXCESSO_PADRAO, otif_tolerancia_dias=0, otif_tolerancia_qtd_pct=0.0,
                     fornecedor_tolerancia_dias=0, pendencia_avisar_dias=2)

# 10 indicadores oficiais (estudo de sistemas, seção 6). sentido: "maior" = quanto maior melhor; "menor" = quanto menor melhor.
# verde = atinge a meta; amarelo = entre o alerta e a meta; vermelho = pior que o alerta.
INDICADORES_PADRAO = [
    dict(codigo="FAT_META", nome="Faturado × meta (no ritmo do mês)", como="Faturado do mês ÷ meta proporcional aos dias úteis já passados", unidade="%", sentido="maior", meta=100, alerta=90,
         frequencia="Mensal", dono="Diretoria"),
    dict(codigo="COBERTURA", nome="Previsão de faturamento × meta", como="(Faturado + carteira do mês com material em casa, produzida ou que completa antes do dia de corte) ÷ meta — o RISCO fica de fora", unidade="%", sentido="maior", meta=100, alerta=90,
         frequencia="Semanal", dono="Gerência"),
    dict(codigo="COMPLETA", nome="% da carteira com material completo", como="R$ com material completo ÷ R$ da carteira (mês atual e próximo)",
         unidade="%", sentido="maior", meta=80, alerta=60, frequencia="Semanal", dono="Planejamento"),
    dict(codigo="PARADO", nome="R$ parado por falta de material", como="R$ das linhas incompletas (mês atual e próximo): falta comprar + aguardando PC",
         unidade="R$", sentido="menor", meta=None, alerta=None, frequencia="Semanal", dono="Planejamento + Compras"),
    dict(codigo="ADERENCIA", nome="Aderência à programação", como="Cumpridos na 1ª data ÷ programações vencidas", unidade="%", sentido="maior",
         meta=90, alerta=85, frequencia="Diário", dono="PCP"),
    dict(codigo="REPROG", nome="Reprogramações", como="Reprogramações ÷ programações", unidade="%", sentido="menor", meta=10, alerta=20,
         frequencia="Semanal", dono="PCP"),
    dict(codigo="PC_ATRASADO", nome="PCs atrasados", como="Nº de pedidos de compra com data já passada", unidade="n", sentido="menor", meta=0, alerta=3,
         frequencia="Diário", dono="Compras"),
    dict(codigo="PEDIR_ATE", nome="Compras com \"pedir até\" vencido", como="Nº de insumos a comprar com a data de pedir já passada",
         unidade="n", sentido="menor", meta=0, alerta=2, frequencia="Diário", dono="Compras"),
    dict(codigo="OTIF", nome="Entrega no prazo ao cliente (OTIF)", como="Linhas faturadas até a data e na quantidade ÷ linhas (último mês fechado)",
         unidade="%", sentido="maior", meta=95, alerta=85, frequencia="Mensal", dono="Diretoria"),
    dict(codigo="FORNECEDOR", nome="Entrega no prazo do fornecedor", como="Recebimentos até a data do PC ÷ recebimentos (últimos 90 dias)",
         unidade="%", sentido="maior", meta=90, alerta=80, frequencia="Mensal", dono="Compras"),
]


def _rs(v, casas=0):
    """R$ no padrão brasileiro: 1.234.567 ou 1.234,56."""
    t = f"{(v or 0):,.{casas}f}"
    return "R$ " + t.replace(",", "X").replace(".", ",").replace("X", ".")


def _n(v):
    """Regra única de número nos textos: inteiro a partir de 100; com 1 casa de 10 a 100; 2 casas abaixo de 10 (sem zeros sobrando)."""
    v = float(v or 0)
    casas = 0 if abs(v) >= 100 or float(v).is_integer() else 1 if abs(v) >= 10 else 2
    t = f"{v:,.{casas}f}".replace(",", "X").replace(".", ",").replace("X", ".")
    return t.rstrip("0").rstrip(",") if casas else t


def _cliente_envia(i):
    import re
    dono = i.get("dono")
    return bool(dono) and dono != "LIPSON" and re.search(r"@[A-Z0-9]+-3\d$", i.get("codigo", ""), re.I) is not None


def _br(d):
    """2026-12-10 -> 10/12/2026 (texto dos avisos e do e-mail)."""
    d = str(d or "")
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 and d[4] == "-" else d


_MESES = "jan fev mar abr mai jun jul ago set out nov dez".split()


def _mes(m: str) -> str:
    """2026-11 -> nov/26"""
    return f"{_MESES[int(m[5:7]) - 1]}/{m[2:4]}" if m and len(m) >= 7 else (m or "")


def config_alertas(s) -> dict:
    return dict(CONFIG_PADRAO, **(db.ler_config(s, "alertas", {}) or {}))


def carga_global(s):
    """(importação global, resultado global, entradas) da última carga SAP — ou (None, None, None)."""
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    if g is None:
        return None, None, None
    return g, servico.calculo_global(g, s), g.get_entradas()


def _es_manual(s) -> dict:
    return {x.codigo: x.quantidade for x in s.scalars(select(db.EstoqueSeguranca))}


# ------------------------------------------------------------------ configuração dos alertas
@router.get("/api/config/alertas")
def ler_cfg(u=Depends(usuario_atual), s=Depends(get_db)):
    return dict(config_alertas(s), edita=u.perfil in EDITA_CONFIG)


@router.put("/api/config/alertas")
def gravar_cfg(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in EDITA_CONFIG:
        raise HTTPException(403, "Só o Gestor ou o Administrador alteram os limites dos alertas.")
    c = config_alertas(s)
    for k in CONFIG_PADRAO:
        if k in d and d[k] not in (None, ""):
            from .gravacao import num
            c[k] = num(d[k], k.replace("_", " "), 0, 100000)
    db.gravar_config(s, "alertas", c, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="config alertas", detalhe=str(c)))
    s.commit()
    return c


# ------------------------------------------------------------------ compras em excesso / estoque de segurança
@router.get("/api/compras/excesso")
def excesso(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VE_COMPRAS:
        raise HTTPException(403, "Tela de compras: perfis Comprador, Gestor, PCP e Administrador.")
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    cfg = config_alertas(s)
    lst = alertas.compras_excesso(out, e.get("precos_pc") or {}, cfg["limite_excesso_pct"], sem_necessidade=e.get("pcs_sem_necessidade"))
    return dict(existe=True, hoje=out["hoje"], limite_pct=cfg["limite_excesso_pct"], itens=lst,
                total_destaque=sum(x["valor"] for x in lst if x["destaque"]), n_destaque=sum(1 for x in lst if x["destaque"]),
                tem_preco=bool(e.get("precos_pc")), edita=u.perfil in EDITA_CONFIG)


@router.get("/api/estoque-seguranca")
def es_listar(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    man = {x.codigo: dict(quantidade=x.quantidade, observacao=x.observacao or "") for x in s.scalars(select(db.EstoqueSeguranca))}
    res = alertas.estoque_seguranca(out, e.get("estoque_minimo") or {}, {k: v["quantidade"] for k, v in man.items()}) if g else {}
    return dict(itens=res, manual=man, sap=(e or {}).get("estoque_minimo") or {}, edita=u.perfil in EDITA_ES)


@router.put("/api/estoque-seguranca/{codigo}")
def es_gravar(codigo: str, d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{quantidade: 200, observacao: ""} — quantidade vazia/nula = volta a usar o estoque mínimo do SAP."""
    if u.perfil not in EDITA_ES:
        raise HTTPException(403, "Só Comprador, Gestor ou Administrador alteram o estoque de segurança.")
    item = codigo.split("@")[0].strip().upper()
    x = s.get(db.EstoqueSeguranca, item)
    q = d.get("quantidade")
    if q in (None, ""):
        if x is not None:
            s.delete(x)
        acao = "volta ao SAP"
    else:
        q = float(q)
        if q < 0:
            raise HTTPException(400, "Estoque de segurança não pode ser negativo.")
        if x is None:
            x = db.EstoqueSeguranca(codigo=item, quantidade=q)
            s.add(x)
        x.quantidade, x.observacao, x.atualizado_por = q, d.get("observacao") or "", u.id
        acao = f"{q:g}"
    s.add(db.Auditoria(usuario_id=u.id, acao="estoque de segurança", detalhe=f"{item}: {acao}"))
    s.commit()
    return dict(ok=True)


# ------------------------------------------------------------------ insumos a vencer
@router.get("/api/insumos-vencer")
def insumos_vencer(u=Depends(usuario_atual), s=Depends(get_db)):
    """Lotes que vencem em até N dias (parâmetro DIAS_ALERTA_VENCIMENTO da carga) e as linhas da carteira que os usam."""
    linhas = _linhas(u, s)
    por_lote = {}
    for l in linhas:
        for x in l.get("insumos_vencer") or []:
            k = (x["item"], x["lote"], x["validade"])
            a = por_lote.setdefault(k, dict(x, linhas=[]))
            a["linhas"].append(dict(cliente=l["cliente_nome"], pedido=l["pedido_cliente"], pa=l["pa"], produto=l["produto"],
                                    entrega=l.get("entrega_considerada"), pcp=l.get("pcp"), material_em_casa=l.get("material_em_casa"),
                                    data_programada=l.get("data_programada"), ordem_pa=l["ordem_pa"], cliente_id=l["cliente_id"]))
    g, out, e = carga_global(s)
    sem_linha = []
    if g is not None and u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR"):
        vistos = {(k[0], k[1]) for k in por_lote}
        sem_linha = [dict(x, linhas=[]) for x in out.get("lotes_vencer", []) if (x["item"], x["lote"]) not in vistos]
    lst = sorted(list(por_lote.values()) + sem_linha, key=lambda x: (x["situacao"] != "VAI PERDER", x["validade"]))
    return dict(itens=lst, dias=(e or {}).get("dias_alerta_vencimento") or 30,
                perda_total=sum((x.get("perde") or 0) for x in lst if x["situacao"] == "VAI PERDER"))


# ------------------------------------------------------------------ OTIF / fornecedor / capacidade
@router.get("/api/bi/otif")
def otif(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    if g is None or not e.get("faturados_linhas"):
        return dict(existe=False)
    cfg = config_alertas(s)
    nomes = {c.nome for c in clientes_permitidos(u, s)}
    fl = [f for f in e["faturados_linhas"] if f.get("cliente") in nomes]
    return dict(existe=True, **alertas.otif(fl, int(cfg["otif_tolerancia_dias"]), float(cfg["otif_tolerancia_qtd_pct"])),
                tolerancia_dias=cfg["otif_tolerancia_dias"], tolerancia_qtd_pct=cfg["otif_tolerancia_qtd_pct"])


@router.get("/api/fornecedores/desempenho")
def fornecedores(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VE_COMPRAS:
        raise HTTPException(403, "Tela de compras: perfis Comprador, Gestor, PCP e Administrador.")
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    cfg = config_alertas(s)
    return dict(existe=True, tem_recebimentos=bool(e.get("recebimentos")),
                fornecedores=alertas.desempenho_fornecedor(e.get("recebimentos") or [], out["pedidos"]["todos"], out["hoje"],
                                                           int(cfg["fornecedor_tolerancia_dias"])))


@router.get("/api/pcp/capacidade")
def capacidade(semanas: int = 12, u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e = carga_global(s)
    if g is None:
        return dict(existe=False)
    nomes = {c.nome for c in clientes_permitidos(u, s)}
    painel = [p for p in out["painel"] if p.get("cliente") in nomes]          # inclui as OPs de granel (carga dos reatores)
    ordens = {p["ordem_pa"] for p in painel}
    ops = [o for o in e.get("operacoes") or [] if o.get("ordem") in ordens or o.get("ordem") is None]
    return dict(existe=True, **alertas.capacidade(ops, e.get("recursos") or [], painel, out["hoje"], max(1, min(26, semanas))))


# ------------------------------------------------------------------ estabilidade da programação (semana a semana)
@router.get("/api/pcp/estabilidade")
def estabilidade(u=Depends(usuario_atual), s=Depends(get_db)):
    """Por semana (últimas 8): quantas programações caíam naquela semana e quantas foram reprogramadas/tiradas.
    Estabilidade = 1 − mudadas ÷ programadas (quanto mais perto de 100%, mais estável a programação)."""
    a = acompanhamento(u, s)
    hoje = dt.date.fromisoformat(a["hoje"])
    h0 = hoje - dt.timedelta(days=hoje.weekday())
    sems = [h0 - dt.timedelta(weeks=k) for k in range(7, -2, -1)]
    prog, mud, motivos = defaultdict(set), defaultdict(set), defaultdict(lambda: defaultdict(int))
    for i, l in enumerate(a["linhas"]):
        for ev in l["historico"]:
            d = ev["data_anterior"] if ev["acao"] in ("REPROGRAMADO", "REMOVIDO") else ev["data_nova"]
            if not d:
                continue
            dd = dt.date.fromisoformat(d)
            w = dd - dt.timedelta(days=dd.weekday())
            prog[w].add(i)
            if ev["acao"] in ("REPROGRAMADO", "REMOVIDO"):
                mud[w].add(i)
                motivos[w][ev["motivo"] or "(sem motivo)"] += 1
    return dict(semanas=[dict(semana=w.isoformat(), programadas=len(prog[w]), mudadas=len(mud[w]),
                              estabilidade=(1 - len(mud[w]) / len(prog[w])) if prog[w] else None,
                              motivos=sorted(motivos[w].items(), key=lambda x: -x[1])) for w in sems])


# ------------------------------------------------------------------ indicadores (10 oficiais) com faixas configuráveis
def faixas(s) -> list[dict]:
    salvo = {x["codigo"]: x for x in (db.ler_config(s, "indicadores", []) or [])}
    return [dict(i, **{k: salvo[i["codigo"]][k] for k in ("meta", "alerta") if i["codigo"] in salvo and k in salvo[i["codigo"]]})
            for i in INDICADORES_PADRAO]


def _cor(ind, v):
    if v is None or ind.get("meta") is None:
        return "cinza"
    m, a = ind["meta"], ind.get("alerta")
    if ind["sentido"] == "maior":
        return "verde" if v >= m else ("amarelo" if a is not None and v >= a else "vermelho")
    return "verde" if v <= m else ("amarelo" if a is not None and v <= a else "vermelho")


@router.get("/api/indicadores")
def indicadores(u=Depends(usuario_atual), s=Depends(get_db)):
    from .rotas_bi import _metas
    linhas = _linhas(u, s)
    hoje = dt.date.fromisoformat(linhas[0]["hoje"]) if linhas else dt.date.today()
    mes = hoje.strftime("%Y-%m")
    prox = (hoje.replace(day=1) + dt.timedelta(days=32)).strftime("%Y-%m")
    g, out, e = carga_global(s)
    metas = _metas(s)
    meta = metas["meses"].get(mes) or metas["padrao"]
    nomes = {c.nome for c in clientes_permitidos(u, s)}
    fat_mes = sum(f["valor"] for f in (out or {}).get("faturados", []) if f["mes"] == mes and f["cliente"] in nomes)
    janela = [l for l in linhas if (l.get("entrega_considerada") or "")[:7] in (mes, prox) and grupo_pa(l) != "fora"]
    tot = sum((l.get("valor") or 0) for l in janela)
    comp = sum((l.get("valor") or 0) for l in janela if grupo_pa(l) == "completo")
    parado = {k: sum((l.get("valor") or 0) for l in janela if grupo_pa(l) == k) for k in ("comprar", "aguarda_pc")}
    ac = acompanhamento(u, s)
    nprog = len([p for p in ac["linhas"] if p["data_programada"] or p["historico"]])
    pcs_atr = len((out or {}).get("pedidos", {}).get("atrasados", [])) if out else None
    pedir = sum(1 for i in (out or {}).get("insumos", []) if not i.get("ignorado") and i.get("comprar_total", 0) > 1e-9
                and i.get("pedir_ate") and i["pedir_ate"] < hoje.isoformat()) if out else None
    ot = None
    if e and e.get("faturados_linhas"):
        cfg = config_alertas(s)
        o = alertas.otif([f for f in e["faturados_linhas"] if f.get("cliente") in nomes], int(cfg["otif_tolerancia_dias"]),
                         float(cfg["otif_tolerancia_qtd_pct"]))
        ant = (hoje.replace(day=1) - dt.timedelta(days=1)).strftime("%Y-%m")
        m_ = next((x for x in o["por_mes"] if x["chave"] == ant), None) or (o["por_mes"][-1] if o["por_mes"] else None)
        ot = (m_["pct_otif"], m_["chave"]) if m_ else None
    forn = None
    if e and e.get("recebimentos"):
        lim = (hoje - dt.timedelta(days=90)).isoformat()
        rec = [r for r in e["recebimentos"] if r["recebida"] >= lim and r.get("prevista")]
        if rec:
            forn = sum(1 for r in rec if r["recebida"] <= r["prevista"]) / len(rec)
    ini = hoje.replace(day=1)
    fim = (ini + dt.timedelta(days=32)).replace(day=1)
    du = lambda a, b: sum(1 for k in range((b - a).days) if (a + dt.timedelta(days=k)).weekday() < 5)   # noqa: E731
    du_mes, du_pass = du(ini, fim), du(ini, hoje)
    meta_ritmo = meta * du_pass / du_mes if meta and du_mes else 0
    corte = dia_corte(s)
    do_mes = [(l, classe_mes(l, corte)[0]) for l in linhas if (l.get("entrega_considerada") or "")[:7] == mes]
    gar = fat_mes + sum((l.get("valor") or 0) for l, c in do_mes if c in ("completo", "fora"))
    prev = gar + sum((l.get("valor") or 0) for l, c in do_mes if c == "aguarda_pc")
    risco = sum((l.get("valor") or 0) for l, c in do_mes if c in ("risco", "comprar"))
    valores = dict(FAT_META=(fat_mes / meta_ritmo * 100) if meta_ritmo else None, COBERTURA=(prev / meta * 100) if meta else None,
                   COMPLETA=(comp / tot * 100) if tot else None, PARADO=parado["comprar"] + parado["aguarda_pc"],
                   ADERENCIA=ac["aderencia"] * 100 if ac["aderencia"] is not None else None,
                   REPROG=(ac["total_reprogramacoes"] / nprog * 100) if nprog else None, PC_ATRASADO=pcs_atr, PEDIR_ATE=pedir,
                   OTIF=ot[0] * 100 if ot and ot[0] is not None else None, FORNECEDOR=forn * 100 if forn is not None else None)
    det = dict(FAT_META=(f"faturado {_rs(fat_mes)} · meta até hoje {_rs(meta_ritmo)} ({du_pass} de {du_mes} dias úteis de {_mes(mes)})" if du_pass
                         else f"início do mês: ainda sem dias úteis passados · faturado {_rs(fat_mes)} · meta do mês {_rs(meta)}"),
               COBERTURA=f"previsão {_rs(prev)} de meta {_rs(meta)} · material em casa {_rs(gar)} · em risco no mês {_rs(risco)} (corte dia {corte})",
               COMPLETA=f"{_rs(comp)} de {_rs(tot)} ({_mes(mes)} e {_mes(prox)})",
               PARADO=f"falta comprar {_rs(parado['comprar'])} · aguardando PC {_rs(parado['aguarda_pc'])}",
               ADERENCIA=f"{ac['cumpridos_na_data']} de {ac['vencidos']} programações vencidas", REPROG=f"{ac['total_reprogramacoes']} reprogramações em {nprog} programações",
               PC_ATRASADO="pedidos de compra com data passada", PEDIR_ATE="insumos a comprar com o pedir até vencido",
               OTIF=f"mês {_mes(ot[1])}" if ot else "sem a aba FATURADOS por linha do pedido", FORNECEDOR="últimos 90 dias" if forn is not None else "sem a aba RECEBIMENTOS")
    res = []
    for ind in faixas(s):
        v = valores.get(ind["codigo"])
        res.append(dict(ind, valor=v, cor=_cor(ind, v), detalhe=det.get(ind["codigo"], "").replace(",", "X").replace(".", ",").replace("X", ".")))
    return dict(hoje=hoje.isoformat(), indicadores=res, edita=u.perfil in EDITA_CONFIG)


@router.put("/api/indicadores")
def gravar_indicadores(d: list = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """[{codigo, meta, alerta}] — faixas de cada indicador (verde/amarelo/vermelho)."""
    if u.perfil not in EDITA_CONFIG:
        raise HTTPException(403, "Só o Gestor ou o Administrador alteram as faixas dos indicadores.")
    cods = {i["codigo"] for i in INDICADORES_PADRAO}
    lst = []
    for x in d:
        if x.get("codigo") not in cods:
            continue
        lst.append(dict(codigo=x["codigo"], meta=None if x.get("meta") in (None, "") else float(x["meta"]),
                        alerta=None if x.get("alerta") in (None, "") else float(x["alerta"])))
    db.gravar_config(s, "indicadores", lst, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="faixas dos indicadores", detalhe=str(lst)))
    s.commit()
    return dict(ok=True)


# ------------------------------------------------------------------ pendências
def _pend_json(p, nomes):
    return dict(id=p.id, titulo=p.titulo, descricao=p.descricao or "", cliente=p.cliente or "", referencia=p.referencia or "",
                perfil_responsavel=p.perfil_responsavel or "", responsavel_id=p.responsavel_id, responsavel=nomes.get(p.responsavel_id, ""),
                prazo=p.prazo.isoformat() if p.prazo else None, status=p.status, solucao=p.solucao or "",
                criado_por=nomes.get(p.criado_por, ""), criado_em=p.criado_em.isoformat(timespec="minutes") if p.criado_em else None,
                concluido_em=p.concluido_em.isoformat(timespec="minutes") if p.concluido_em else None)


def _minhas(u, p) -> bool:
    return p.responsavel_id == u.id or (not p.responsavel_id and p.perfil_responsavel == u.perfil) or p.criado_por == u.id


@router.get("/api/pendencias")
def pendencias(u=Depends(usuario_atual), s=Depends(get_db)):
    nomes = {x.id: x.nome for x in s.scalars(select(db.Usuario))}
    vis = {c.nome for c in clientes_permitidos(u, s)}
    lst = [p for p in s.scalars(select(db.Pendencia).order_by(db.Pendencia.status, db.Pendencia.prazo, db.Pendencia.id))
           if not p.cliente or p.cliente in vis or _minhas(u, p)]
    usuarios = [dict(id=x.id, nome=x.nome, perfil=x.perfil) for x in s.scalars(select(db.Usuario).where(db.Usuario.ativo.is_(True)))]
    return dict(itens=[dict(_pend_json(p, nomes), minha=_minhas(u, p)) for p in lst], usuarios=usuarios,
                clientes=sorted(vis - {servico.CARGA_GLOBAL}), perfis=NOMES_PERFIL, pode_criar=u.perfil not in ("CONSULTA", "COMERCIAL"),
                hoje=dt.date.today().isoformat())


def _resp_valido(s, rid):
    if rid in (None, "", 0):
        return None
    try:
        x = s.get(db.Usuario, int(rid))
    except (TypeError, ValueError):
        x = None
    if x is None or not x.ativo:
        raise HTTPException(400, "Responsável inválido.")
    return x.id


@router.post("/api/pendencias")
def criar_pendencia(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil in ("CONSULTA", "COMERCIAL"):
        raise HTTPException(403, "Perfil de consulta não cria pendências.")
    if not (d.get("titulo") or "").strip():
        raise HTTPException(400, "Informe o título da pendência.")
    if not d.get("prazo"):
        raise HTTPException(400, "Informe o prazo.")
    if not d.get("responsavel_id") and not d.get("perfil_responsavel"):
        raise HTTPException(400, "Informe o responsável (pessoa ou perfil).")
    resp_id = _resp_valido(s, d.get("responsavel_id"))
    try:
        prazo = dt.date.fromisoformat(str(d["prazo"])[:10])
    except ValueError:
        raise HTTPException(400, "Prazo inválido.") from None
    if not (dt.date.today() - dt.timedelta(days=365) <= prazo <= dt.date.today() + dt.timedelta(days=730)):
        raise HTTPException(400, "Prazo fora do período aceito (até 1 ano para trás e 2 anos para frente).")
    cli = str(d.get("cliente") or "").strip()[:200]
    from .auth import clientes_permitidos
    if cli and cli not in {c.nome for c in clientes_permitidos(u, s)}:
        raise HTTPException(403, "Cliente que você não atende.")
    p = db.Pendencia(titulo=d["titulo"].strip()[:200], descricao=str(d.get("descricao") or "")[:4000], cliente=cli,
                     referencia=str(d.get("referencia") or "")[:300], perfil_responsavel=str(d.get("perfil_responsavel") or "")[:30],
                     responsavel_id=resp_id, prazo=prazo, criado_por=u.id)
    s.add(p)
    s.add(db.Auditoria(usuario_id=u.id, acao="pendência criada", detalhe=p.titulo))
    s.commit()
    return dict(ok=True, id=p.id)


@router.put("/api/pendencias/{pid}")
def editar_pendencia(pid: int, d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    p = s.get(db.Pendencia, pid)
    if p is None:
        raise HTTPException(404, "Pendência não encontrada.")
    if u.perfil == "CONSULTA" or not (_minhas(u, p) or u.perfil in ("ADMIN", "GESTOR")):
        raise HTTPException(403, "Só o responsável, quem criou, o Gestor ou o Administrador alteram a pendência.")
    for k in ("titulo", "descricao", "cliente", "referencia", "perfil_responsavel", "solucao"):
        if k in d:
            setattr(p, k, str(d[k] or "")[:4000 if k in ("descricao", "solucao") else 200])
    if "responsavel_id" in d:
        p.responsavel_id = _resp_valido(s, d["responsavel_id"])
    if d.get("prazo"):
        p.prazo = dt.date.fromisoformat(d["prazo"])
    if d.get("status") in ("ABERTA", "CONCLUÍDA", "CANCELADA") and d["status"] != p.status:
        if d["status"] == "CONCLUÍDA" and not (d.get("solucao") or p.solucao):
            raise HTTPException(400, "Para concluir, escreva o que foi feito (solução).")
        p.status = d["status"]
        p.concluido_em = dt.datetime.now() if p.status != "ABERTA" else None
    s.add(db.Auditoria(usuario_id=u.id, acao="pendência alterada", detalhe=f"{p.id} {p.titulo} → {p.status}"))
    s.commit()
    return dict(ok=True)


# ------------------------------------------------------------------ central de avisos
def gerar_avisos(u, s) -> list[dict]:
    """Avisos de hoje para este usuário (pelo perfil e pelos clientes que ele vê). chave = identifica o aviso
    (para marcar como lido): muda quando a situação muda (ex.: nova data do PC)."""
    av = []
    p_ = u.perfil
    todos = p_ in ("ADMIN", "GESTOR")
    linhas = _linhas(u, s)
    hoje = linhas[0]["hoje"] if linhas else dt.date.today().isoformat()

    def add(tipo, gravidade, titulo, detalhe, chave, tela, cliente="", dono=None):
        # dono = perfil que precisa AGIR (vira tarefa em "Minhas tarefas"); "" = só informação
        av.append(dict(tipo=tipo, gravidade=gravidade, titulo=titulo, detalhe=detalhe, chave=f"{tipo}|{chave}", tela=tela, cliente=cliente,
                       dono=DONO_TIPO.get(tipo, "") if dono is None else dono))
    # WEB50: parte da carga SAP que não foi lida/calculada (antes ficava em silêncio) e compra bloqueada sem a carga do dia
    if todos or p_ in ("PCP", "COMPRADOR", "PLANEJADOR"):
        try:
            from . import saude_carga
            sc = saude_carga.estado(s)
        except Exception:                            # noqa: BLE001
            sc = None
        if sc:
            for f in sc["falhas"]:
                add("FALHA_CARGA", "alta", f"Carga SAP de {_br(sc.get('data_base'))}: não foi lido — {f['parte']}",
                    f"{f['erro']}." + (" Enquanto isso a COMPRA fica bloqueada." if f.get("impede_compra") else "")
                    + " Veja em Validação da Carga SAP e revise com a TI/SPS.", f"{sc.get('carga_id')}|{f['parte'][:60]}", "validacao", "", dono="")
            if not sc["pode_comprar"] and p_ != "PCP":
                add("FALHA_CARGA", "alta", "Compra bloqueada: sem a carga do SAP de hoje" if not sc["carga_de_hoje"] else "Compra bloqueada: carga do SAP com falha",
                    sc["motivo_bloqueio"][:400] + ". O Portal de Compras não deixa montar nem gravar pedido até a carga do dia entrar sem falha.",
                    f"BLOQ|{sc.get('carga_id')}|{dt.date.today().isoformat()}", "portal-compras", "", dono="")
    # WEB48: conferência automática da última carga — o que não fechou
    if todos or p_ == "PCP":
        try:
            from . import conferencia_carga
            cf = conferencia_carga.ultima(s)
        except Exception:                            # noqa: BLE001
            cf = None
        if cf and cf.get("n_achados"):
            ex = "; ".join(a["texto"] for a in cf["achados"][:6])
            add("CONFERENCIA", "alta", f"Conferência da carga SAP de {_br(cf.get('data_base'))}: {cf['n_achados']} conta(s) não fecharam",
                f"{ex}{_mais(cf['achados'], 6)}. Veja em Validação da Carga SAP. Confira a carga antes de decidir compras e programação.",
                f"{cf.get('carga_id')}|{cf['n_achados']}", "validacao", "", dono="")
    # programação vencida / programada sem material
    if todos or p_ in ("PCP", "PLANEJADOR"):
        for l in linhas:
            al = l.get("programacao_alerta") or ""
            if al and (p_ != "PLANEJADOR" or "VENCIMENTO DO LOTE" in al):
                add("PROGRAMACAO", "alta" if "VENCIDA" in al or "SEM MATERIAL" in al or "VENCIMENTO" in al or "SEM OP" in al else "media",
                    f"{al.split(' — ')[0].capitalize()}: {l['cliente_nome']} · {l['pa']}",
                    f"Pedido {l['pedido_cliente']} · programado para {_br(l['data_programada'])}. {al}",
                    f"{l['cliente_id']}|{l['pa']}|{l['pedido_cliente']}|{l['ocorrencia']}|{l['data_programada']}|{al[:20]}", "programacao", l["cliente_nome"])
    # WEB50: a entrega do PV mudou no SAP e a programação do PCP foi mantida na linha — o PCP confere a data de produção
    if todos or p_ in ("PCP", "PLANEJADOR"):
        vis_e = {c.id: c.nome for c in clientes_permitidos(u, s)}
        lim_e = dt.datetime.now() - dt.timedelta(days=14)
        for h in s.scalars(select(db.ProgramacaoHistorico).where(db.ProgramacaoHistorico.acao == "ENTREGA MUDOU",
                                                                 db.ProgramacaoHistorico.quando >= lim_e)):
            cli_ = vis_e.get(h.cliente_id)
            if cli_ is None:
                continue
            ped_ = (h.pedido or "").split(" · ")[-1] or "—"
            prog_ = s.scalar(select(db.Programacao.data_programada).where(
                db.Programacao.cliente_id == h.cliente_id, db.Programacao.pa == h.pa, db.Programacao.pedido == (h.pedido or ""),
                db.Programacao.entrega_pdv == h.entrega_pdv, db.Programacao.ocorrencia == h.ocorrencia))
            depois = bool(prog_ and h.data_nova and prog_ > h.data_nova)
            add("ENTREGA_SAP", "alta" if depois or (h.data_nova and h.data_anterior and h.data_nova < h.data_anterior) else "media",
                f"Entrega do pedido mudou no SAP: pedido {ped_} do cliente {cli_} ({h.pa})",
                f"A entrega passou de {_br(h.data_anterior.isoformat() if h.data_anterior else None)} para "
                f"{_br(h.data_nova.isoformat() if h.data_nova else None)}. A programação foi mantida"
                + (f" (produção em {_br(prog_.isoformat())})" if prog_ else "")
                + (" — a produção fica DEPOIS da entrega nova: reprograme ou combine com o cliente" if depois else
                   " — confira se a data de produção ainda faz sentido") + ".",
                str(h.id), "programacao", cli_, dono="PCP" if p_ in ("PCP", "ADMIN", "GESTOR") else "")
    # data do pedido de venda no portal ≠ data no SAP (a gravação no SAP está desligada ou falhou): o SAP e o portal
    # ficam diferentes até alguém mudar no SAP — o planejador precisa saber (revisão SAP 03/12/2026)
    if todos or p_ == "PLANEJADOR":
        div = defaultdict(list)
        for l in linhas:
            dm, ep = l.get("data_manual"), l.get("entrega_pdv")
            if dm and ep and str(dm)[:10] != str(ep)[:10] and l.get("ped_lipson") and not str(l.get("ped_lipson")).startswith("SIM"):
                div[l["cliente_nome"]].append(l)
        for cli_, ls_ in div.items():
            ex_ = "; ".join(f"pedido {alertas._desc(x.get('pedido_cliente') or '').split(' · ')[-1]} ({x['pa']}): portal {_br(x['data_manual'])} × SAP {_br(x['entrega_pdv'])}"
                            for x in ls_[:4])
            add("PV_DIVERGENTE", "media", f"Data do pedido de venda diferente do SAP: {cli_} ({len(ls_)})",
                f"O portal calcula com a data nova, mas o pedido de venda no SAP continua com a data antiga: {ex_}"
                + ("…" if len(ls_) > 4 else "") + ". Mude a data no SAP (ou peça a gravação pelo portal) para os dois ficarem iguais.",
                f"{cli_}|{len(ls_)}|{max(str(x['data_manual']) for x in ls_)}", "painel", cli_, dono="")
    # mudanças na programação feitas por outra pessoa desde a última visita (planejador da carteira, gestor)
    if todos or p_ == "PLANEJADOR":
        from .rotas_pcp_bi import novas_para
        for e in novas_para(u, s)[-40:]:
            rep = e["acao"] == "REPROGRAMADO"
            add("PROG_MUDOU", "media", f"Programação {'reprogramada' if rep else 'retirada'}: {e['cliente']} · {e['pa']}",
                f"Pedido {e['pedido']}: {_br(e['de'])}" + (f" → {_br(e['para'])}" if rep else " (saiu da programação)")
                + f". Motivo: {e['motivo'] or '—'}{(' — ' + e['observacao']) if e['observacao'] else ''}. Por {e['usuario']}.",
                str(e["id"]), "mudancas-pcp", e["cliente"])
    # R2: prioridades repetidas (de antes da regra do número único) foram renumeradas pela data — avisa quem cuida do cliente
    vis_ = {c.nome for c in clientes_permitidos(u, s)}
    if todos or p_ == "PLANEJADOR":
        for r_ in db.ler_config(s, "prioridades_renumeradas", []) or []:
            if r_.get("cliente") in vis_:
                add("PRIO_RENUM", "media", f"Prioridades renumeradas: {r_['cliente']}",
                    "Havia PAs com o MESMO número de prioridade. Agora cada PA priorizado tem um número único (1, 2, 3…) — o portal "
                    "renumerou pela data de necessidade: " + "; ".join(f"{i['pa']} (pedido {i['pedido'] or '—'}) {i['de']:g} → {i['para']:g}" for i in r_["itens"][:12])
                    + ". Confira a ordem em Simular → Mudar prioridades (dá para arrastar).", str(r_["id"]), "simulador", r_["cliente"])
    # planejador pediu para liberar a data do PV de uma linha programada (PCP decide: tira da programação ou responde)
    from .rotas_pcp import REF_LIBERAR
    if todos or p_ == "PCP":
        for p in s.scalars(select(db.Pendencia).where(db.Pendencia.status == "ABERTA", db.Pendencia.referencia.like(REF_LIBERAR + "|%"))):
            add("LIBERAR_PV", "alta", p.titulo, (p.descricao or "").rstrip(" .") + (f" (prazo {p.prazo:%d/%m/%Y})" if p.prazo else "")
                + ". Para liberar: Programação → tirar da programação (com motivo). Se não for possível, responda na pendência.",
                str(p.id), "programacao", p.cliente or "")
    # OP com data diferente no Beas (alguém mudou direto no Beas): o portal é o dono da data — o PCP decide
    if todos or p_ == "PCP":
        from . import chao_fabrica
        _g0, _o0, e0 = carga_global(s)
        prog = [dict(l) for l in linhas if l.get("data_programada") and l.get("ops")]
        chao_fabrica.datas_beas(prog, (e0 or {}).get("ops_beas") or [])
        for l in prog:
            if l.get("divergencia_beas"):
                d = l["divergencia_beas"]
                add("OP_BEAS", "alta" if d > 0 else "media", f"Data da OP diferente no Beas: {l['cliente_nome']} · {l['pa']}",
                    f"Pedido {l['pedido_cliente']} · OP {', '.join(str(o) for o in l['ops'])}: programado no portal para {_br(l['data_programada'])}, "
                    f"no Beas termina em {_br(l['beas_fim'])} ({'+' if d > 0 else ''}{d} dia(s)). O portal é o dono da data: em Programação → "
                    "Programados, escolha aceitar a data do Beas ou regravar a do portal na OP.",
                    f"{l['cliente_id']}|{l['pa']}|{l['pedido_cliente']}|{l['ocorrencia']}|{l['data_programada']}|{l['beas_fim']}", "programacao?aba=programados",
                    l["cliente_nome"])
    # insumo a vencer (PCP, planejador da carteira, comprador)
    if todos or p_ in ("PCP", "PLANEJADOR", "COMPRADOR"):
        lotes = {}
        for l in linhas:
            for x in l.get("insumos_vencer") or []:
                k = (x["item"], x["lote"], x["validade"])
                lotes.setdefault(k, dict(x, clientes=set(), linhas=0, pas=[]))
                lotes[k]["clientes"].add(l["cliente_nome"])
                lotes[k]["linhas"] += 1
                lotes[k]["pas"].append(f"{l['cliente_nome']} · pedido {str(l.get('pedido_cliente') or '').split(' · ')[-1] or '—'} ({l['pa']})")
        for (item, lote, val), x in sorted(lotes.items(), key=lambda kv: kv[0][2]):
            perde = x["situacao"] == "VAI PERDER"
            def _q(v):                               # 0,13 KG não pode virar "0"
                v = float(v or 0)
                return (f"{v:,.0f}" if abs(v) >= 100 or float(v).is_integer() else f"{v:,.2f}").replace(",", "X").replace(".", ",").replace("X", ".")
            um_ = x.get("um") or ""
            q = f"{_q(x['qtd'])} {um_}".strip()
            txt = (f"Vai perder {_q(x['perde'])} {um_}".rstrip() + f" de {q} (não dá tempo de usar antes de vencer)" if perde else
                   "Usar este lote primeiro nas OPs" if x["situacao"] != "GRANEL" else "Granel: usar antes de vencer")
            add("VENCIMENTO", "alta" if perde else "media", f"Insumo vence em {x['dias']} dia(s): {item} {x['descricao']} · lote {lote}",
                f"Validade {_br(val)} · {q} no lote. {txt}. PAs que dependem deste insumo ({x['linhas']}): "
                + "; ".join(x["pas"][:8]) + _mais(x["pas"], 8) + "."
                + (" Programe esses PAs antes do vencimento, use o lote em outra OP ou combine a troca com a qualidade e o comprador." if perde else ""),
                f"{item}|{lote}|{val}", "insumos-vencer", ", ".join(sorted(x["clientes"])))
    # lote que a linha vai usar e vence até 30 dias depois da entrega (04/12/2026): o PA sai com validade curta
    if todos or p_ in ("PCP", "PLANEJADOR"):
        for l in linhas:
            lst = l.get("lotes_validade_entrega") or []
            if not lst or l.get("pcp") == "PRODUZIDO":
                continue
            v0 = min(lst, key=lambda x: x["validade"])
            add("VALIDADE_ENTREGA", "media", f"Lote vence perto da entrega: {l['cliente_nome']} · {l['pa']}",
                f"Pedido {l['pedido_cliente']} · entrega {_br(v0['entrega'])}. "
                + "; ".join(f"{x['item']} lote {x['lote']} vence {_br(x['validade'])}" for x in sorted(lst, key=lambda x: x["validade"])[:4])
                + ". O produto sai com insumo de validade curta: confira com o cliente / a qualidade antes de produzir.",
                f"{l['cliente_id']}|{l['pa']}|{l['pedido_cliente']}|{l['ocorrencia']}|{v0['lote']}|{v0['validade']}", "painel", l["cliente_nome"], dono="")
    g, out, e = carga_global(s)
    um = {i["codigo"]: i["um"] for i in out["insumos"]} if g is not None else {}
    if g is not None and (todos or p_ in ("COMPRADOR", "PCP")):
        for pc in out["pedidos"]["atrasados"]:
            if (pc.get("quantidade") or 0) <= 0:
                continue
            add("PC_ATRASADO", "alta", f"Pedido de compra atrasado: {pc['numero']} · {pc['codigo'].split('@')[0]}",
                f"{pc.get('fornecedor') or 'Fornecedor'} · {pc['quantidade']:,.0f} {um.get(pc['codigo'], '')} deviam chegar em {_br(pc['data'])} "
                f"({pc.get('dias_atraso', '')} dia(s) de atraso). Cobrar nova data do fornecedor."
                .replace(",", "."), f"{pc['codigo']}|{pc['numero']}|{pc['data']}", "insumos-lipson")
    if g is not None and p_ == "PLANEJADOR":       # PC atrasado que trava pedido de um cliente do planejador
        trava = {}
        for l in linhas:
            for x in l.get("rastreio") or []:
                for pc in x.get("pedidos") or []:
                    if pc.get("atrasado") and (pc.get("para_esta_linha") or 0) > 0:
                        k = (x["item"], str(pc["numero"]))
                        r = trava.setdefault(k, dict(pc=pc, desc=x.get("descricao") or "", um=x.get("um") or "", clientes=set(), pedidos=[],
                                                     do_cliente="@" in (x.get("codigo") or "") and not x["codigo"].split("@", 1)[1].upper().startswith("L")))
                        r["clientes"].add(l["cliente_nome"])
                        r["pedidos"].append(alertas._desc(l.get("pedido_cliente") or "").split(" · ")[-1])
        for (item, num), r in sorted(trava.items()):
            pc = r["pc"]
            add("PC_ATRASADO", "alta", f"Pedido de compra atrasado trava seu cliente: {num} · {item} {alertas._desc(r['desc'])}",
                f"{pc.get('fornecedor') or 'Fornecedor'} · devia chegar em {_br(pc.get('chega'))}. Trava {len(r['pedidos'])} pedido(s) de "
                f"{', '.join(sorted(r['clientes']))}: {', '.join(r['pedidos'][:6])}{_mais(r['pedidos'], 6)}. "
                + ("Insumo do depósito do cliente: cobre a nova data do fornecedor e atualize o pedido de compra." if r["do_cliente"]
                   else "Insumo da Lipson: o comprador já foi avisado; confirme a nova data com ele."),
                f"{item}|{num}|{pc.get('chega')}", "pedidos", ", ".join(sorted(r["clientes"])), dono="PLANEJADOR" if r["do_cliente"] else "")
    if g is not None and p_ == "PLANEJADOR":       # R6: o planejador compra os itens do depósito do cliente e cobra o envio
        for i in out["insumos"]:
            dono_i = i.get("dono") or ""
            if not dono_i or dono_i == "LIPSON" or dono_i not in vis_:
                continue
            if i.get("ignorado") or i.get("comprar_total", 0) <= 1e-9 or not i.get("pedir_ate") or i["pedir_ate"] >= hoje:
                continue
            if _cliente_envia(i):
                add("PEDIR_ATE", "alta", f"Cobrar envio do cliente ({dono_i}): {i['codigo'].split('@')[0]} {alertas._desc(i['descricao'])}",
                    f"O cliente devia ter enviado até {_br(i['pedir_ate'])}. Faltam {_n(i['comprar_total'])} {i['um']} (industrialização). "
                    "Faça o pedido de envio para o cadastro do cliente (se ainda não existe) e cobre o envio.",
                    f"{i['codigo']}|{i['pedir_ate']}", "resumo-cliente", dono_i, dono="PLANEJADOR")
            else:
                add("PEDIR_ATE", "alta", f"\"Pedir até\" vencido no depósito do cliente ({dono_i}): {i['codigo'].split('@')[0]} {alertas._desc(i['descricao'])}",
                    f"Devia ter sido pedido até {_br(i['pedir_ate'])}. Comprar {_n(i['comprar_total'])} {i['um']}.",
                    f"{i['codigo']}|{i['pedir_ate']}", "acoes-compra", dono_i, dono="PLANEJADOR")
    if g is not None and (todos or p_ == "COMPRADOR"):
        for i in out["insumos"]:
            if i.get("ignorado") or i.get("comprar_total", 0) <= 1e-9 or not i.get("pedir_ate") or i["pedir_ate"] >= hoje:
                continue
            if _cliente_envia(i):
                add("PEDIR_ATE", "alta", f"Cobrar envio do cliente ({i.get('dono')}): {i['codigo'].split('@')[0]} {alertas._desc(i['descricao'])}",
                    f"O cliente devia ter enviado até {_br(i['pedir_ate'])}. Faltam {_n(i['comprar_total'])} {i['um']} — material de industrialização, quem compra é o cliente.",
                    f"{i['codigo']}|{i['pedir_ate']}", "insumos-lipson")
                continue
            add("PEDIR_ATE", "alta", f"\"Pedir até\" vencido: {i['codigo'].split('@')[0]} {alertas._desc(i['descricao'])}",
                f"Devia ter sido pedido até {_br(i['pedir_ate'])}. Comprar {_n(i['comprar_total'])} {i['um']}.",
                f"{i['codigo']}|{i['pedir_ate']}", "insumos-lipson")
        cfg = config_alertas(s)
        chk = db.ler_config(s, "pc_excesso_checados", {}) or {}
        for x in alertas.compras_excesso(out, e.get("precos_pc") or {}, cfg["limite_excesso_pct"], sem_necessidade=e.get("pcs_sem_necessidade")):
            if all(abs((chk.get(f"{x['codigo']}|{p['numero']}") or {}).get("excesso", -1) - p["excesso"]) < 1e-6 for p in x["pcs"]):
                continue                    # todos os PCs deste insumo já foram checados (e o excesso não mudou)
            if x["destaque"]:
                v = f" ({_rs(x['valor'], 2)})" if x["valor"] else ""
                add("EXCESSO", "media", f"Compra acima da necessidade: {x['item']} {x['descricao']}",
                    f"Sobram {_n(x['sobra'])} {x['um']}{v} — {x['motivo']}. Rever os pedidos {', '.join(str(p['numero']) for p in x['pcs'])}.",
                    f"{x['codigo']}|{round(x['sobra'])}", "pedidos?aba=excesso")
        es = alertas.estoque_seguranca(out, e.get("estoque_minimo") or {}, _es_manual(s))
        for cod, x in es.items():
            if x["abaixo"]:
                add("ESTOQUE_SEGURANCA", "media", f"Abaixo do estoque de segurança: {cod.split('@')[0]}",
                    f"Saldo final {x['saldo_final']:,.0f} · estoque de segurança {x['es']:,.0f} ({x['origem']}). Faltam {x['falta_es']:,.0f}.".replace(",", "."),
                    f"{cod}|{round(x['saldo_final'])}|{x['es']}", "insumos-lipson")
    # pendências vencidas ou vencendo
    dias = int(config_alertas(s)["pendencia_avisar_dias"])
    lim = (dt.date.fromisoformat(hoje) + dt.timedelta(days=dias)).isoformat()
    for p in s.scalars(select(db.Pendencia).where(db.Pendencia.status == "ABERTA")):
        if (p.referencia or "").startswith(REF_LIBERAR + "|"):
            continue                    # o PCP já recebe como "LIBERAR_PV" (com o prazo); quem pediu acompanha em "Aguardando o PCP"
        if not p.prazo or p.prazo.isoformat() > lim or not (_minhas(u, p) or todos):
            continue
        venc = p.prazo.isoformat() < hoje
        add("PENDENCIA", "alta" if venc else "media", f"Tarefa {'vencida' if venc else 'vence em breve'}: {p.titulo}",
            f"Prazo {_br(p.prazo.isoformat())}. {p.descricao or ''}".strip(), f"{p.id}|{p.prazo.isoformat()}", "pendencias", p.cliente or "")
    from .rotas_impactos import avisos_impacto
    av.extend(avisos_impacto(u, s))
    # WEB44: Portal de Compras — tarefa de compra por cliente (planejador) e da Lipson (compradores), RFA com erro
    if todos or p_ in ("PLANEJADOR", "COMPRADOR"):
        from . import alertas_compras
        alertas_compras.avisos(u, s, add)
    # o que mudou na última carga do SAP (PV novo, PV que saiu/faturou, data do PV, PC recebido / adiado) — só informação
    mc = db.ler_config(s, "mudancas_carga", {}) or {}
    vis_n = {c.nome for c in clientes_permitidos(u, s)}
    ve_todos = p_ in ("ADMIN", "GESTOR", "PCP", "COMPRADOR")
    for x in (mc.get("itens") or [])[:300]:
        cli = x.get("cliente") or ""
        if not (ve_todos or (cli and cli in vis_n) or (x.get("dono") and x["dono"] in vis_n)):
            continue
        add("CARGA", "media", x["titulo"], x["texto"] + f" (carga SAP de {_br(mc.get('data_base'))}).", f"{mc.get('carga_id')}|{x['chave']}",
            x.get("tela") or "historico", cli or x.get("dono") or "", dono="")
    ordem = dict(alta=0, media=1)
    av.sort(key=lambda a: (ordem.get(a["gravidade"], 2), a["tipo"]))
    return av


DONO_TIPO = dict(ENTREGA_SAP="PCP", PROGRAMACAO="PCP", LIBERAR_PV="PCP", OP_BEAS="PCP", PC_ATRASADO="COMPRADOR", PEDIR_ATE="COMPRADOR", EXCESSO="COMPRADOR",
                 ESTOQUE_SEGURANCA="COMPRADOR", PRIO_RENUM="PLANEJADOR", PENDENCIA="MANUAL")


def eh_tarefa(u, a) -> bool:
    """O aviso é uma AÇÃO deste usuário (vai para Minhas tarefas) — senão é só informação (fica na Central de Avisos)."""
    d = a.get("dono") or ""
    return bool(d) and (d in (u.perfil, "MANUAL") or u.perfil in ("ADMIN", "GESTOR"))


TIPOS = dict(FALHA_CARGA="Parte da carga SAP não foi lida", ENTREGA_SAP="Entrega do pedido mudou no SAP (programação mantida)", CONFERENCIA="Conferência da carga", PV_DIVERGENTE="Data do PV diferente do SAP", PROGRAMACAO="Programação", PROG_MUDOU="Programação alterada", VENCIMENTO="Insumo a vencer", VALIDADE_ENTREGA="Lote vence perto da entrega", PC_ATRASADO="Pedido de compra atrasado", PEDIR_ATE="\"Pedir até\" vencido",
             EXCESSO="Compra acima da necessidade", ESTOQUE_SEGURANCA="Abaixo do estoque de segurança", PENDENCIA="Tarefa com prazo",
             IMPACTO="Mudança que piorou pedidos", LIBERAR_PV="Pedido para liberar a data do PV", PRIO_RENUM="Prioridades renumeradas", OP_BEAS="Data da OP diferente no Beas",
             CARGA="Mudou na carga do SAP", COMPRA="Portal de Compras: insumo para comprar", RFA_ERRO="RFA com erro bloqueando compra")


@router.get("/api/avisos")
def avisos(u=Depends(usuario_atual), s=Depends(get_db)):
    av = gerar_avisos(u, s)
    lidos = {x.chave for x in s.scalars(select(db.AvisoLido).where(db.AvisoLido.usuario_id == u.id))}
    for a in av:
        a["lido"] = a["chave"] in lidos
        a["tarefa"] = eh_tarefa(u, a)
    cont = defaultdict(int)
    for a in av:
        if not a["lido"]:
            cont[a["tipo"]] += 1
    info = [a for a in av if not a["tarefa"]]
    return dict(avisos=av, nao_lidos=sum(cont.values()), por_tipo=dict(cont), tipos=TIPOS,
                info_nao_lidos=sum(1 for a in info if not a["lido"]), n_tarefas=_n_tarefas(u, s, av))


def _mais(lst, n: int) -> str:
    return f" e mais {len(lst) - n}" if len(lst) > n else ""


def _n_tarefas(u, s, av) -> int:
    """O mesmo número de Minhas tarefas (abertas — sem as feitas, adiadas e passadas para outra pessoa)."""
    try:
        from .tarefas import contagem
        return contagem(u, s, av)["abertas"]
    except Exception:                                # noqa: BLE001
        return sum(1 for a in av if a["tarefa"])


@router.get("/api/avisos/contagem")
def avisos_contagem(u=Depends(usuario_atual), s=Depends(get_db)):
    try:
        av = gerar_avisos(u, s)
    except Exception:                                  # noqa: BLE001 — o sininho nunca pode derrubar a tela
        return dict(nao_lidos=0, altas=0)
    lidos = {x.chave for x in s.scalars(select(db.AvisoLido).where(db.AvisoLido.usuario_id == u.id))}
    nl = [a for a in av if a["chave"] not in lidos]
    info = [a for a in nl if not eh_tarefa(u, a)]
    try:
        from .tarefas import contagem
        tar = contagem(u, s, av)
    except Exception:                                  # noqa: BLE001
        tar = dict(abertas=0, altas=0)
    return dict(nao_lidos=len(nl), altas=sum(1 for a in nl if a["gravidade"] == "alta"),
                info_nao_lidos=len(info), info_altas=sum(1 for a in info if a["gravidade"] == "alta"),
                tarefas=tar["abertas"], tarefas_altas=tar["altas"])


@router.post("/api/avisos/lidos")
def marcar_lidos(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{chaves: [...], lido: true|false}"""
    ch = [c for c in (d.get("chaves") or []) if c][:500]
    if d.get("lido", True):
        ja = {x.chave for x in s.scalars(select(db.AvisoLido).where(db.AvisoLido.usuario_id == u.id))}
        for c in ch:
            if c not in ja:
                s.add(db.AvisoLido(usuario_id=u.id, chave=c[:200]))
    else:
        for x in s.scalars(select(db.AvisoLido).where(db.AvisoLido.usuario_id == u.id, db.AvisoLido.chave.in_(ch))):
            s.delete(x)
    s.commit()
    return dict(ok=True)
