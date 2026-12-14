"""TODOS OS PEDIDOS DE COMPRA (carga SAP inteira), com filtros, quem depende de cada um e a nova data na própria linha.

* GET  /api/compras/pedidos       — PCs em aberto de todos os estoques (o planejador vê os que afetam os clientes dele).
* POST /api/compras/pedidos/data  — {codigo, numero, data, motivo, observacao}: vale no portal na hora (ajuste do PC,
  recalcula e registra o impacto) e grava no SAP quando a gravação estiver ligada. Comprador, Planejador (só PCs que
  afetam os clientes dele) e Administrador.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, gravacao as gv, impactos, sap_gravar, servico
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_alertas import carga_global

router = APIRouter()
ALTERA = ("ADMIN", "COMPRADOR", "PLANEJADOR")


def pode_mexer(u, dono: str, meu: bool) -> bool:
    """Comprador/Admin mexem em qualquer PC; o Planejador só nos que afetam os clientes dele e NUNCA nos da Lipson."""
    if u.perfil not in ALTERA:
        return False
    if u.perfil == "PLANEJADOR":
        return meu and dono != "LIPSON"
    return True


def _lista(u, s):
    g, out, e = carga_global(s)
    if g is None:
        return None, None, None, []
    hoje = out["hoje"]
    ins = {i["codigo"]: i for i in out["insumos"]}
    atrasados = defaultdict(float)        # PC atrasado conta como já chegado: depende dele quem, sem ele, ficaria sem saldo
    for pc in out["pedidos"]["todos"]:
        if pc.get("data") and pc["data"] < hoje:
            atrasados[pc["codigo"]] += pc.get("quantidade") or 0
    dep = defaultdict(list)
    for p in out["painel"]:
        for x in p.get("insumos") or []:
            if p.get("situacao") in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
                continue
            if (x.get("pc_cobre") or 0) > 1e-9 or (x.get("falta") or 0) > 1e-9 or x.get("chega_em") or \
                    (x["codigo"] in atrasados and (x.get("saldo_apos") or 0) - atrasados[x["codigo"]] < -1e-9):
                dep[x["codigo"]].append(dict(cliente=p.get("cliente") or "", pedido=(p.get("pedido_cliente") or "").split(" · ")[-1], pa=p["pa"],
                                             entrega=p.get("entrega_considerada"), valor=p.get("valor") or 0.0, ordem=p["ordem_pa"]))
    nomes = {c.nome for c in clientes_permitidos(u, s)}
    todos = u.perfil in ("ADMIN", "PCP", "GESTOR", "COMPRADOR")
    # o que passa da necessidade de toda a carteira sai dos PCs que chegam por ÚLTIMO (mesma regra de "Compras acima da
    # necessidade"). Um PC só é "sem necessidade" se ele INTEIRO passa da necessidade — chegar a tempo e cobrir a carteira não
    # é comprar a mais (revisão de cálculos 03/12/2026: 94 de 122 PCs marcados "sem necessidade" eram necessários inteiros).
    excesso_pc = {}
    por_cod = defaultdict(list)
    for pc in out["pedidos"]["todos"]:
        por_cod[pc["codigo"]].append(pc)
    for cod, pcs in por_cod.items():
        i = ins.get(cod) or {}
        sobra = (i.get("disponivel") or 0) + sum(x.get("quantidade") or 0 for x in pcs) - (i.get("necessidade_total") or 0)
        for x in sorted(pcs, key=lambda x: x.get("data") or "0000", reverse=True):
            q = x.get("quantidade") or 0
            e_ = max(0.0, min(q, sobra))
            excesso_pc[(cod, str(x["numero"]))] = e_
            sobra -= e_
            if sobra <= 1e-9:
                break
    linhas = []
    for pc in out["pedidos"]["todos"]:
        i = ins.get(pc["codigo"]) or {}
        ds = dep.get(pc["codigo"], [])
        clientes = sorted({d["cliente"] for d in ds if d["cliente"]})
        dono = i.get("dono") or ""
        meu = bool(set(clientes) & nomes or dono in nomes)
        if not todos and not meu and dono != "LIPSON":       # todos veem os pedidos de compra da Lipson
            continue
        precisa = i.get("precisa_ate")
        data = pc.get("data")
        exc = excesso_pc.get((pc["codigo"], str(pc["numero"])), 0.0)
        inteiro_a_mais = exc >= (pc.get("quantidade") or 0) - 1e-6 and exc > 1e-9
        sit = ("ATRASADO" if data and data < hoje else "CHEGA DEPOIS DA NECESSIDADE" if data and precisa and data > precisa and not inteiro_a_mais
               else "SEM NECESSIDADE" if inteiro_a_mais else "NO PRAZO")
        linhas.append(dict(codigo=pc["codigo"], item=pc["codigo"].split("@")[0], descricao=(pc.get("descricao") or "").split(" [estoque ")[0],
                           um=i.get("um") or "", dono=dono, numero=pc["numero"], fornecedor=pc.get("fornecedor") or "",
                           quantidade=pc.get("quantidade"), quantidade_original=pc.get("quantidade_original"), data=data,
                           data_original=pc.get("data_original"), origem=pc.get("origem"), situacao=sit, precisa_ate=precisa,
                           dias_atraso=(dt.date.fromisoformat(hoje) - dt.date.fromisoformat(data)).days if data and data < hoje else 0,
                           sap_diferente=bool(pc.get("origem") and pc["origem"] != "SAP" and pc.get("data_original") and pc["data_original"] != data),
                           clientes=clientes, dependentes=ds[:30], n_dependentes=len(ds), acima_da_necessidade=round(exc, 6),
                           valor_depende=round(sum(d["valor"] for d in {d["ordem"]: d for d in ds}.values()), 2),
                           pode_alterar=pode_mexer(u, dono, meu), bloqueio=("Pedido de compra da Lipson: só o Comprador (ou o Administrador) altera."
                                                                              if u.perfil == "PLANEJADOR" and dono == "LIPSON" else "")))
    linhas.sort(key=lambda x: (x["situacao"] != "ATRASADO", x["data"] or "9999"))
    return g, out, e, linhas


@router.get("/api/compras/pedidos")
def pedidos(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, e, linhas = _lista(u, s)
    if g is None:
        return dict(existe=False)
    st = sap_gravar.status(s)
    return dict(existe=True, hoje=out["hoje"], pedidos=linhas, sap=dict(st, pode=u.perfil in ALTERA),
                clientes=sorted({c for x in linhas for c in x["clientes"]}), fornecedores=sorted({x["fornecedor"] for x in linhas if x["fornecedor"]}))


@router.post("/api/compras/pedidos/data")
def mudar_data(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in ALTERA:
        raise HTTPException(403, "Só Comprador, Planejador ou Administrador alteram a data do pedido de compra.")
    from .gravacao import data_ok
    if not d.get("data"):
        raise HTTPException(400, "Informe a nova data.")
    nova = data_ok(d.get("data"), "a nova data do pedido de compra", atras=60)
    motivo = str(d.get("motivo") or "").strip()[:80]
    obs = str(d.get("observacao") or "").strip()
    if not motivo:
        raise HTTPException(400, "Informe o motivo da mudança (fica no histórico).")
    g, out, e, linhas = _lista(u, s)
    if g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    pc = next((x for x in linhas if x["codigo"] == d.get("codigo") and str(x["numero"]) == str(d.get("numero"))), None)
    if pc is None:
        raise HTTPException(404, "Pedido de compra não encontrado (ou não afeta os seus clientes).")
    if not pc["pode_alterar"]:
        raise HTTPException(403, pc.get("bloqueio") or "Este pedido de compra não afeta os seus clientes.")
    try:                                             # o motivo tem de bater com o sentido da mudança
        atual = dt.date.fromisoformat(str(pc.get("data"))[:10])
    except ValueError:
        atual = None
    if atual is not None and "antecip" in motivo.lower() and nova > atual:
        raise HTTPException(400, f"O motivo diz que o fornecedor antecipou, mas a nova data ({nova:%d/%m/%Y}) é DEPOIS da atual ({atual:%d/%m/%Y}). "
                                 "Escolha o motivo certo (ex.: atraso do fornecedor).")
    antes = servico.calculo_global(g, s)
    # 1) vale no portal: ajuste do PC na carga global (o cálculo de todos os clientes usa)
    n = gv.norm_ajuste_pc(dict(codigo=pc["codigo"], numero=pc["numero"], data=nova.isoformat(),
                               observacao=f"{motivo}{(' — ' + obs) if obs else ''} ({u.nome})"))
    existente = s.scalar(select(db.AjustePC).filter_by(cliente_id=g.cliente_id, codigo=pc["codigo"], numero=pc["numero"]))
    if existente is not None and existente.quantidade is not None:
        n["quantidade"] = existente.quantidade
    gv.grava_ajuste_pc(s, u, g.cliente_id, n)
    s.commit()
    depois = servico.calculo_global(g, s)
    cmp_ = impactos.comparar(antes, depois)
    texto = f"PC {pc['numero']} de {pc['item']} ({pc['fornecedor'] or 'fornecedor'}): entrega {impactos._br(pc['data'])} → {impactos._br(nova.isoformat())}"
    impactos.registrar(s, u, "PEDIDO DE COMPRA", cmp_, cliente=", ".join(pc["clientes"])[:120], descricao=texto, motivo=motivo, observacao=obs)
    s.commit()
    # 2) grava no SAP (quando a gravação estiver ligada)
    sap = dict(ok=False, mensagem="")
    ref = (e.get("pc_linhas") or {}).get(f"{pc['codigo']}|{pc['numero']}")
    st = sap_gravar.status(s)
    if not st["ativo"]:
        sap["mensagem"] = "Não gravou no SAP: " + st["motivo"] + " A nova data vale no portal."
    elif not ref:
        sap["mensagem"] = "Não gravou no SAP: linha do pedido não encontrada na carga. A nova data vale no portal."
    else:
        try:
            sap = sap_gravar.gravar_linha(s, u, "PC", ref["doc"], ref["linha"], nova, motivo, obs, item=ref["item"], antes=pc["data"], doc_entry=ref.get("doc_entry"))
        except sap_gravar.ErroGravacao as x:
            sap = dict(ok=False, mensagem=str(x))
        if not sap["ok"]:
            sap["mensagem"] = "Não gravou no SAP: " + sap["mensagem"] + " A nova data vale no portal."
    return dict(ok=True, texto=texto, pioraram=len(cmp_["pioraram"]), melhoraram=len(cmp_["melhoraram"]),
                impacto=dict(pioraram=cmp_["pioraram"][:20], melhoraram=cmp_["melhoraram"][:20]), sap=sap)


# ------------------------------------------------------------------ PEDIDOS DE COMPRA ACIMA DA NECESSIDADE
CHECA = ("ADMIN", "COMPRADOR", "GESTOR", "PCP", "PLANEJADOR")


def _excesso(u, s):
    """Um registro por PEDIDO DE COMPRA que passa da necessidade de toda a carteira (mesma conta de Ações de compra →
    Comprado a mais), com o motivo, a ação (cancelar/reduzir) e se alguém já checou (some do alerta enquanto o
    excesso não mudar)."""
    from . import alertas as _al
    from .rotas_alertas import config_alertas
    g, out, e, linhas = _lista(u, s)
    if g is None:
        return None, None, []
    por_pc = {(x["codigo"], str(x["numero"])): x for x in linhas}
    cfg = config_alertas(s)
    chk = db.ler_config(s, "pc_excesso_checados", {}) or {}
    rows = []
    for it in _al.compras_excesso(out, e.get("precos_pc") or {}, cfg["limite_excesso_pct"], sem_necessidade=e.get("pcs_sem_necessidade")):
        for p in it["pcs"]:
            base = por_pc.get((it["codigo"], str(p["numero"])))
            if base is None:            # não visível para este usuário
                continue
            ch = f"{it['codigo']}|{p['numero']}"
            c = chk.get(ch)
            checado = bool(c and abs((c.get("excesso") or 0) - p["excesso"]) < 1e-6)
            rows.append(dict(chave=ch, codigo=it["codigo"], item=it["item"], descricao=it["descricao"], um=it["um"], dono=it["dono"],
                             numero=str(p["numero"]), fornecedor=p.get("fornecedor") or "", data=p.get("data"), quantidade=p["quantidade"],
                             excesso=p["excesso"], preco=p.get("preco"), valor=p.get("valor"), acao=p["acao"],
                             necessidade=it["necessidade"], disponivel=it["disponivel"], pedidos_insumo=it["pedidos"], sobra_insumo=it["sobra"],
                             pct=it["pct"], motivo=it["motivo"], destaque=it["destaque"], estoque_cobre=it["estoque_cobre"],
                             clientes=base["clientes"], situacao=base["situacao"], pode_alterar=base["pode_alterar"], bloqueio=base.get("bloqueio", ""),
                             pode_checar=u.perfil in CHECA and (u.perfil != "PLANEJADOR" or base["pode_alterar"]),
                             checado=checado, checado_por=(c or {}).get("usuario") if checado else None,
                             checado_em=(c or {}).get("quando") if checado else None, checado_obs=(c or {}).get("observacao") if checado else "",
                             checado_antes=bool(c and not checado)))
    rows.sort(key=lambda x: (x["checado"], not x["destaque"], -(x["valor"] or 0), x["data"] or ""))
    return g, out, rows


@router.get("/api/compras/pedidos/excesso")
def excesso_pcs(u=Depends(usuario_atual), s=Depends(get_db)):
    g, out, rows = _excesso(u, s)
    if g is None:
        return dict(existe=False)
    from .rotas_alertas import config_alertas
    ab = [x for x in rows if not x["checado"]]
    return dict(existe=True, hoje=out["hoje"], pedidos=rows, limite_pct=config_alertas(s)["limite_excesso_pct"],
                resumo=dict(pcs=len(ab), valor=round(sum(x["valor"] or 0 for x in ab), 2), fornecedores=len({x["fornecedor"] for x in ab}),
                            cancelar=sum(1 for x in ab if x["acao"] == "cancelar"), reduzir=sum(1 for x in ab if x["acao"] == "reduzir"),
                            checados=sum(1 for x in rows if x["checado"]), sem_preco=sum(1 for x in ab if x["preco"] is None),
                            lipson=sum(1 for x in ab if x["dono"] == "LIPSON")),
                fornecedores=sorted({x["fornecedor"] for x in rows if x["fornecedor"]}), clientes=sorted({c for x in rows for c in x["clientes"]}),
                donos=sorted({x["dono"] for x in rows if x["dono"]}))


@router.post("/api/compras/pedidos/excesso/checar")
def checar_excesso(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{chave: 'CODIGO|PC', observacao, desfazer: bool} — marca o PC acima da necessidade como checado (sai do alerta)."""
    g, out, rows = _excesso(u, s)
    x = next((r for r in rows if r["chave"] == d.get("chave")), None)
    if x is None:
        raise HTTPException(404, "Pedido de compra não está mais acima da necessidade (ou você não vê este pedido).")
    if not x["pode_checar"]:
        raise HTTPException(403, x["bloqueio"] or "Seu perfil não marca este pedido de compra como checado.")
    obs = str(d.get("observacao") or "").strip()
    chk = db.ler_config(s, "pc_excesso_checados", {}) or {}
    if d.get("desfazer"):
        chk.pop(x["chave"], None)
        acao = "desmarcou"
    else:
        if not obs:
            raise HTTPException(400, "Escreva o que foi checado (ex.: fornecedor vai reduzir, compra estratégica, lote mínimo).")
        chk[x["chave"]] = dict(usuario=u.nome, quando=dt.datetime.now().isoformat(timespec="minutes"), observacao=obs[:300], excesso=x["excesso"])
        acao = "checou"
    db.gravar_config(s, "pc_excesso_checados", chk, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="pc_excesso", detalhe=f"{acao} PC {x['numero']} {x['item']} (excesso {x['excesso']:g} {x['um']}): {obs}"))
    s.commit()
    return dict(ok=True)
