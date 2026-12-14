"""PEDIDOS NOVOS — "Posso atender?" mais inteligente (decisões do Guilherme em 03/12/2026).

O planejador monta um CENÁRIO com um ou vários pedidos novos e, se quiser, mudanças de prioridade:
* cada pedido novo = a PO do cliente: PA, data de entrega, fábrica da Lipson (A/B), volume da PO e a DIVISÃO entre os
  CNPJs do grupo do cliente (a soma tem de fechar no volume da PO — não pode sobrar saldo; o lote mínimo vale só para o
  total da PO);
* qualquer PA com estrutura vigente no Beas (não só os que já estão na carteira);
* o cálculo é o MOTOR COMPLETO (regras R1 a R8): a carga SAP é convertida de novo com as linhas novas, como se já
  estivessem na aba PEDIDOS (sem OP), com tudo o que está gravado (decisões, programação do PCP, proteção R8);
* devolve, por linha nova, a data possível, o material, o que falta e o preço TRAVADO (última nota do mesmo CNPJ →
  mesmo estado no grupo → Custos; R$ 0 e R$ 1 bloqueados); e o impacto em TODOS os clientes (quem piorou e por quê).

Gravar o cenário guarda os dados e uma FOTO imutável do resultado; recalcular depois guarda outra foto (histórico dos
impactos). O envio do pedido de venda ao SAP fica DESLIGADO até a descoberta da TI (campo do volume pendente da PO, lote
mínimo e UF de cada CNPJ) — a tela mostra a prévia do que seria enviado.
"""
from __future__ import annotations

import datetime as dt
import json

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import carga_sap, cenario_dados as cd, db, impactos, sap_gravar, servico
from .auth import VEEM_TODOS, clientes_permitidos, get_db, usuario_atual

router = APIRouter()
VEEM_TODOS_CEN = ("ADMIN", "GESTOR", "PCP", "COMPRADOR", "CONSULTA", "CUSTOS")
PODEM_PRIORIDADE_GERAL = ("ADMIN", "GESTOR", "PCP")
CHAVES_CALCULO = ("geral", "pdv", "linhas_info", "lead_time", "donos", "lt_por_ordem", "codigo_cliente", "ignorar", "lotes_vencer")
EPS = 1e-6


def _carga(s):
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    if g is None or not g.arquivo:
        raise HTTPException(404, "Ainda não há carga SAP com o arquivo original. Importe a carga para simular pedidos novos.")
    return g


def _grupos_visiveis(u, s) -> set | None:
    if u.perfil in VEEM_TODOS_CEN or u.acesso_geral:
        return None
    return {c.grupo_economico for c in clientes_permitidos(u, s) if c.grupo_economico} | {c.nome for c in clientes_permitidos(u, s)}


def _pode_ver_cliente(c: dict, vis) -> bool:
    return vis is None or c.get("grupo") in vis or c.get("nome_grupo") in vis or c.get("nome") in vis


def _d(v):
    try:
        return dt.date.fromisoformat(str(v)[:10]) if v else None
    except ValueError:
        return None


def _custos(s) -> dict:
    out = {}
    for p in s.scalars(select(db.PrecoCustos).order_by(db.PrecoCustos.quando)):
        if not cd.preco_valido(p.preco):
            continue                      # preço inválido gravado antes da trava não vale (nem derruba a tela)
        u = s.get(db.Usuario, p.usuario_id) if p.usuario_id else None
        out[(p.pa, p.uf, p.grupo or "")] = dict(preco=p.preco, quando=p.quando.isoformat(timespec="minutes"), por=u.nome if u else "", obs=p.observacao or "")
    return out


# ------------------------------------------------------------------ catálogo
@router.get("/api/cenarios/catalogo")
def catalogo(u=Depends(usuario_atual), s=Depends(get_db)):
    g = _carga(s)
    d = cd.dados(g)
    vis = _grupos_visiveis(u, s)
    clientes = [c for c in d["clientes"] if _pode_ver_cliente(c, vis)]
    grupos = {}
    for c in clientes:
        x = grupos.setdefault(c["grupo"] or c["cod"], dict(grupo=c["grupo"], nome=c["nome_grupo"] or c["nome"], cnpjs=[]))
        x["cnpjs"].append(c)
    # linhas da carteira (para mudar prioridade no cenário) — só dos clientes que a pessoa vê
    nomes_vis = None if vis is None else {c["nome_grupo"] for c in clientes} | {c["nome"] for c in clientes}
    carteira = [dict(pa=p["pa"], pedido=p["pedido_cliente"] or "", entrega_pdv=p.get("entrega_pdv"), ocorrencia=p.get("ocorrencia"), cliente=p.get("cliente") or "",
                     produto=(p.get("produto") or "").split("] ")[-1], quantidade=p.get("quantidade"), prioridade=p.get("prioridade"),
                     prioridade_geral=p.get("prioridade_geral"), previsao=p.get("previsao"), programada=p.get("data_programada"))
                for p in servico.calculo_global(g, s)["painel"]
                if not p.get("op_granel") and (nomes_vis is None or (p.get("cliente") or "") in nomes_vis)]
    carteira.sort(key=lambda x: (x["cliente"], x["entrega_pdv"] or "9999", x["pa"]))
    gvis = {x["grupo"] for x in grupos.values()}
    lote_sap = {k: v for k, v in (d.get("lote_minimo_pa") or {}).items() if k.split("|")[0] in gvis}
    return dict(hoje=g.data_base.isoformat(), carga_id=g.id, pas=d["pas"], grupos=sorted(grupos.values(), key=lambda x: x["nome"]), carteira=carteira,
                pas_grupo={k: v for k, v in (d.get("pas_grupo") or {}).items() if k in gvis}, lote_minimo_sap=lote_sap,
                tem_lote_minimo_sap=bool(d.get("tem_lote_minimo_sap")),
                fabricas=[dict(id=k, nome=v) for k, v in cd.FABRICAS.items()], tem_uf=d["tem_uf"], tem_volume_po=d["tem_volume_po"],
                pode_prioridade_geral=u.perfil in PODEM_PRIORIDADE_GERAL,
                pendente_ti=[x for x, ok in (("estado (UF) de cada CNPJ", d["tem_uf"]), ("volume pendente da PO", d["tem_volume_po"]),
                                                     ("lote mínimo do cliente (tabelas do time de Custos)", d.get("tem_lote_minimo_sap")))
                             if not ok])


# ------------------------------------------------------------------ cálculo
def _manuais(s) -> dict:
    return {(m.grupo, m.po, m.pa or ""): m for m in s.scalars(select(db.PoCliente))}


def _br(v) -> str:
    try:
        return dt.date.fromisoformat(str(v)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(v or "")


def _validar(pedidos: list, d: dict, pos: dict) -> tuple[list[dict], list[dict]]:
    """Regras do lançamento (03/12/2026): a PO do cliente tem um volume por PA; o que já está no SAP (pedido de venda
    aberto + faturado) mais TODAS as entregas desta PO×PA no cenário tem de fechar exatamente no volume — não pode
    sobrar nem passar. O volume da PO tem de ser ≥ o lote mínimo do cliente (o lote vale só para o total da PO).
    CNPJs do mesmo grupo; fábrica obrigatória. Devolve (validação por entrega, resumo por PO×PA)."""
    por_cod = {c["cod"]: c for c in d["clientes"]}
    pas = {p["pa"] for p in d["pas"]}
    grupos_po: dict = {}
    for i, p in enumerate(pedidos, start=1):
        div = [x for x in p.get("divisao") or [] if float(x.get("quantidade") or 0) > 0]
        g = p.get("grupo") or next(((por_cod.get(x.get("cod")) or {}).get("grupo") for x in div if por_cod.get(x.get("cod"))), "")
        if (p.get("po") or "").strip() and p.get("pa"):
            k = (g, p["po"].strip(), p["pa"].split(" ")[0])
            grupos_po.setdefault(k, []).append(i)
    resumo_po = []
    erros_po: dict = {}
    for k, idx in grupos_po.items():
        info = pos.get(k) or {}
        vols = [float(pedidos[i - 1].get("volume_po") or 0) for i in idx if float(pedidos[i - 1].get("volume_po") or 0) > 0]
        vol = info.get("volume") or (vols[0] if vols else 0)
        # WEB52: lote mínimo do PA vem do SAP (time de Custos) e não é digitado; sem ele no SAP vale o informado
        lm_sap = (d.get("lote_minimo_pa") or {}).get(f"{k[0]}|{k[2]}")
        lm = lm_sap or info.get("lote_minimo")       # WEB52: lote mínimo só do SAP (Custos ou pedido do SAP) — não se digita mais
        lancado = float(info.get("lancado") or 0)
        no_cen = sum(float(x.get("quantidade") or 0) for i in idx for x in pedidos[i - 1].get("divisao") or [])
        saldo = round(vol - lancado - no_cen, 6) if vol else None
        er = []
        if len(set(vols)) > 1:
            er.append(f"As entregas da PO {k[1]} ({k[2]}) estão com volumes diferentes: {', '.join(f'{v:,.0f}' for v in sorted(set(vols)))}.".replace(",", "."))
        if vol and saldo is not None and saldo < -EPS:
            er.append(f"PO {k[1]} ({k[2]}): já lançado {lancado:,.0f} + este cenário {no_cen:,.0f} passa {-saldo:,.0f} do volume da PO ({vol:,.0f}).".replace(",", "."))
        elif vol and saldo is not None and saldo > EPS:
            er.append(f"PO {k[1]} ({k[2]}): sobram {saldo:,.0f} da PO (volume {vol:,.0f}, já lançado {lancado:,.0f}, neste cenário {no_cen:,.0f}). "
                      "Lance o resto em outra entrega desta PO.".replace(",", "."))
        ja_sap = []
        # parte do cenário que já virou pedido de venda no SAP (mesmo CNPJ, quantidade e data) — tirar do cenário
        for i in idx:
            pe = pedidos[i - 1]
            for x in pe.get("divisao") or []:
                q = float(x.get("quantidade") or 0)
                ja = next((y for y in info.get("pedidos") or [] if y.get("cod") == x.get("cod") and abs(float(y.get("quantidade") or 0) - q) <= EPS
                           and str(y.get("entrega") or "")[:10] == str(pe.get("entrega") or "")[:10]), None)
                if q > EPS and ja:                   # a mensagem vai só para a entrega em que está (e para o resumo da PO)
                    msg = (f"{x.get('cod')} · {q:,.0f} para {_br(pe.get('entrega'))} já está no SAP (pedido {ja.get('pedido')}). "
                           "Tire do cenário o que já foi lançado.").replace(",", ".")
                    erros_po.setdefault(i, []).append(msg)
                    ja_sap.append(f"Entrega {i}: {msg}")
        if lm and vol and vol < lm - EPS:
            er.append(f"PO {k[1]} ({k[2]}): o volume da PO ({vol:,.0f}) está abaixo do lote mínimo do cliente ({lm:,.0f}).".replace(",", "."))
        for i in idx:
            erros_po.setdefault(i, []).extend(er)
        resumo_po.append(dict(grupo=k[0], po=k[1], pa=k[2], volume=vol or None, origem_volume=info.get("origem_volume") or ("digitado no cenário" if vol else ""),
                              lote_minimo=lm or None, lancado_sap=lancado, no_cenario=no_cen, saldo=saldo, entregas=idx, erros=er + ja_sap,
                              pedidos_sap=info.get("pedidos") or []))
    out = []
    for i, p in enumerate(pedidos, start=1):
        nome = f"Entrega {i}" + (f" (PO {p['po']})" if p.get("po") else "")
        div = [x for x in p.get("divisao") or [] if float(x.get("quantidade") or 0) > 0]
        erros, avisos = list(dict.fromkeys(erros_po.get(i, []))), []
        if not p.get("pa"):
            erros.append("Escolha o PA.")
        elif p["pa"].split(" ")[0] not in pas:
            erros.append(f"O PA {p['pa']} não tem estrutura vigente no Beas.")
        if not _d(p.get("entrega")):
            erros.append("Informe a data de entrega.")
        if not div:
            erros.append("Informe pelo menos um CNPJ com quantidade.")
        soma = sum(float(x["quantidade"]) for x in div)
        if not (p.get("po") or "").strip():
            avisos.append("Sem número de PO: não dá para conferir o volume e o saldo da PO.")
        elif not any(r["volume"] for r in resumo_po if i in r["entregas"]):
            avisos.append("PO sem volume (nem no SAP nem informado): informe o volume para conferir o saldo.")
        grupos = {(por_cod.get(x.get("cod")) or {}).get("grupo") for x in div}
        if len(grupos) > 1 or (p.get("grupo") and grupos and grupos != {p["grupo"]}):
            erros.append("Os CNPJs precisam ser do mesmo grupo do cliente.")
        if any(x.get("cod") not in por_cod for x in div):
            erros.append("CNPJ não encontrado no cadastro da carga.")
        if len({x.get("cod") for x in div}) < len(div):
            erros.append("O mesmo CNPJ aparece duas vezes na divisão.")
        if not (p.get("filial") or "").strip():
            erros.append("Escolha a fábrica da Lipson.")
        vol_ef = next((r["volume"] for r in resumo_po if i in r["entregas"] and r["volume"]), None)
        out.append(dict(indice=i, nome=nome, erros=erros, avisos=avisos, soma=soma, volume=float(p.get("volume_po") or 0) or vol_ef,
                        volume_digitado=float(p.get("volume_po") or 0) or None))
    return out, resumo_po


@router.get("/api/cenarios/po")
def po_info(grupo: str, po: str, u=Depends(usuario_atual), s=Depends(get_db)):
    """O que o portal sabe de uma PO do cliente: por PA, volume, lote mínimo, já lançado (pedido aberto + faturado) e saldo."""
    g = _carga(s)
    d = cd.dados(g)
    vis = _grupos_visiveis(u, s)
    nome_g = next((c["nome_grupo"] for c in d["clientes"] if c["grupo"] == grupo), grupo)
    if vis is not None and grupo not in vis and nome_g not in vis:
        raise HTTPException(403, "Esse cliente não está na sua carteira.")
    pos = cd.pos_por_pa(d, _manuais(s))
    itens = [dict(v, cnpjs=v["cnpjs"]) for k, v in pos.items() if k[0] == grupo and k[1] == po.strip()]
    return dict(grupo=grupo, po=po.strip(), itens=itens, existe=bool(itens))


def _linhas_extras(pedidos: list, d: dict) -> list[dict]:
    por_cod = {c["cod"]: c for c in d["clientes"]}
    nomes = {p["pa"]: p["descricao"] for p in d["pas"]}
    ex = []
    for i, p in enumerate(pedidos, start=1):
        e = _d(p.get("entrega"))
        if not p.get("pa") or e is None:
            continue
        for j, x in enumerate([x for x in p.get("divisao") or [] if float(x.get("quantidade") or 0) > 0], start=1):
            if x.get("cod") not in por_cod:
                continue
            ex.append(dict(pa=p["pa"], quantidade=float(x["quantidade"]), entrega=e, cod_cli=x["cod"], po=p.get("po") or "",
                           pedido=f"NOVO {i}.{j}" + (f" PO {p['po']}" if p.get("po") else ""), filial=p.get("filial") or "",
                           descricao=nomes.get(p["pa"], p["pa"]), _i=i, _j=j))
    return ex


def _ops(pedidos: list, prioridades: list, ex: list, d: dict, u) -> list:
    """Prioridade das linhas novas (dentro do cliente; geral só para PCP/Gestor) e mudanças de prioridade de linhas da carteira."""
    nomes = {}
    for c in d["clientes"]:
        nomes[c["cod"]] = c["nome_grupo"] or c["nome"]
    ops = []
    for x in ex:
        p = pedidos[x["_i"] - 1]
        campos = {}
        if p.get("prioridade") not in (None, ""):
            campos["prioridade"] = float(p["prioridade"])
        if p.get("prioridade_geral") not in (None, "") and u.perfil in PODEM_PRIORIDADE_GERAL:
            campos["prioridade_geral"] = float(p["prioridade_geral"])
        if campos:
            ops.append(dict(tipo="decisao", chave=dict(pa=x["pa"], pedido=f"{nomes.get(x['cod_cli'], x['cod_cli'])} · {x['pedido']}",
                                                       entrega_pdv=x["entrega"].isoformat(), ocorrencia=1), campos=campos))
    for q in prioridades or []:
        campos = {}
        if "prioridade" in q:
            campos["prioridade"] = None if q["prioridade"] in (None, "") else float(q["prioridade"])
        if "prioridade_geral" in q and u.perfil in PODEM_PRIORIDADE_GERAL:
            campos["prioridade_geral"] = None if q["prioridade_geral"] in (None, "") else float(q["prioridade_geral"])
        if campos:
            ops.append(dict(tipo="decisao", chave=dict(pa=q["pa"], pedido=q.get("pedido") or "", entrega_pdv=q.get("entrega_pdv"),
                                                       ocorrencia=int(q.get("ocorrencia") or 1)), campos=campos))
    return ops


def _resumo_linha(p: dict, x: dict, preco: dict, cli: dict, lt: dict | None = None) -> dict:
    falta = []
    for i in p.get("insumos") or []:
        if (i.get("falta") or 0) <= EPS:
            continue
        como = ("comprar (sem pedido de compra)" if (i.get("comprar") or 0) > EPS else
                f"chega com pedido de compra em {i['chega_em']}" if i.get("chega_em") else "chega com pedido de compra")
        falta.append(dict(codigo=i["codigo"].split("@")[0], conta=i["codigo"], descricao=(i.get("descricao") or "").split(" [estoque ")[0],
                          dono=(i.get("descricao") or "").split(" [estoque ")[-1].rstrip("]") if " [estoque " in (i.get("descricao") or "") else "",
                          um=i.get("um") or "", necessidade=i.get("necessidade"), falta=i.get("falta"), comprar=i.get("comprar") or 0,
                          chega_em=i.get("chega_em"), como=como, por_que=i.get("por_que_posicao") or ""))
    entrega, prev = x["entrega"].isoformat(), p.get("previsao")
    return dict(pedido=x["_i"], parte=x["_j"], cod=x["cod_cli"], cliente=cli.get("nome") or x["cod_cli"], cnpj=cli.get("cnpj") or "", uf=cli.get("uf") or "",
                pa=x["pa"], produto=x["descricao"], quantidade=x["quantidade"], po=x["po"], entrega=entrega, previsao=prev,
                atende=bool(prev and prev <= entrega), dias_atraso=p.get("atraso") or 0, material_em_casa=bool(p.get("material_em_casa")),
                material_completo_em=p.get("material_completo_em"), insumos_ate=p.get("insumos_ate"), lt_producao=p.get("lt_considerado"),
                situacao=p.get("situacao") or "", falta=falta, preco=preco,
                # lead time planejado (o que o SAP confere no PV): maior lead time de insumo da estrutura + prazo de produção
                lt_planejado=(max((float((lt or {}).get(i["codigo"]) or 0) for i in p.get("insumos") or []), default=0.0) + float(p.get("lt_considerado") or 0)) or None, valor=round(preco["preco"] * x["quantidade"], 2) if preco.get("preco") else None,
                identidade=dict(pa=p["pa"], pedido=p["pedido_cliente"], entrega_pdv=p.get("entrega_pdv"), ocorrencia=p.get("ocorrencia")))


def calcular_cenario(s, u, dados: dict) -> dict:
    g = _carga(s)
    d = cd.dados(g)
    pedidos = [p for p in (dados.get("pedidos") or []) if p]
    vis = _grupos_visiveis(u, s)
    por_cod = {c["cod"]: c for c in d["clientes"]}
    for p in pedidos:
        for x in p.get("divisao") or []:
            c = por_cod.get(x.get("cod"))
            if c is not None and not _pode_ver_cliente(c, vis):
                raise HTTPException(403, f"O cliente {c['nome']} não está na sua carteira.")
    valid, resumo_po = _validar(pedidos, d, cd.pos_por_pa(d, _manuais(s)))
    ex = _linhas_extras(pedidos, d)
    if not ex and not dados.get("prioridades"):
        raise HTTPException(400, "Monte pelo menos um pedido (PA, data e um CNPJ com quantidade) ou mude uma prioridade.")
    novo = carga_sap.converter(cd.arquivo(g), g.data_base, extra_pedidos=[{k: v for k, v in x.items() if not k.startswith("_")} for x in ex])
    e2 = dict(g.get_entradas())
    e2.update({k: novo[k] for k in CHAVES_CALCULO if k in novo})
    ops = _ops(pedidos, dados.get("prioridades") or [], ex, d, u)
    antes = servico.calculo_global(g, s)
    depois = servico.calcular_com_entradas(g, s, e2, ops or None)
    custos = _custos(s)
    # linhas novas no resultado (pelo pedido "CLIENTE · NOVO i.j")
    # liga cada linha nova à sua linha do painel pela ORDEM (linhas_info → SIMnnn): mesmo PA, quantidade e data em dois
    # CNPJs (ou igual a um pedido que já está no SAP) não se confundem
    info = novo.get("linhas_info") or {}
    por_ordem = {p.get("ordem_pa"): p for p in depois["painel"]}
    por_ped = {}
    for o, li in info.items():
        if li.get("simulado") and str(li.get("ped_lipson") or "").startswith("SIM"):
            k = int(li["ped_lipson"][3:])
            p = por_ordem.get(int(o))
            if p is not None and 1 <= k <= len(ex):
                por_ped[ex[k - 1]["pedido"]] = p
    if not por_ped:                                  # carga antiga sem linhas_info: pelo nome do pedido
        for p in depois["painel"]:
            if " · NOVO " in (p.get("pedido_cliente") or ""):
                por_ped[p["pedido_cliente"].split(" · ", 1)[1]] = p
    linhas = []
    sem_calculo: dict = {}
    for x in ex:
        p = por_ped.get(x["pedido"])
        if p is None:                                # nunca some em silêncio: vira pendência e o cenário não fica pronto
            sem_calculo.setdefault(x["_i"], []).append(x)
            continue
        cli = por_cod.get(x["cod_cli"], {})
        linhas.append(_resumo_linha(p, x, cd.preco(d, x["pa"], x["cod_cli"], custos), cli, novo.get("lead_time") or {}))
    # impacto nos pedidos que já estavam na carteira (inclui as linhas cuja prioridade foi mudada)
    alvos = {(q["pa"], q.get("pedido") or "", _d(q.get("entrega_pdv")).isoformat() if _d(q.get("entrega_pdv")) else None, int(q.get("ocorrencia") or 1))
             for q in dados.get("prioridades") or []}
    # as linhas novas também são "alvo": o porquê de quem piorou aponta para elas ("o PA X (pedido NOVO 1.1) passou na frente")
    alvos |= {(p["pa"], p["pedido_cliente"] or "", p.get("entrega_pdv") or None, p.get("ocorrencia")) for p in por_ped.values()}
    cmp_ = impactos.comparar(antes, depois, alvos)
    for k in ("pioraram", "melhoraram", "alvos"):
        for y in cmp_[k]:
            y.pop("insumos", None)
    pio = cmp_["pioraram"]
    # R8: o pedido novo pode ATIVAR a proteção dos pedidos já completos — aí quem espera é quem não estava completo,
    # mesmo com data anterior. A frase do porquê diz isso claramente (não é o pedido novo "passando na frente" pela data).
    lin_a = {impactos._ident(p): p for p in antes["painel"]}
    lin_d = {impactos._ident(p): p for p in depois["painel"]}
    for y in pio:
        k = (y["pa"], y["pedido"] or "", y.get("entrega_pdv") or None, y.get("ocorrencia"))
        pd_, pa_ = lin_d.get(k) or {}, lin_a.get(k) or {}
        prot_d = {i["codigo"] for i in pd_.get("insumos") or [] if "protegido" in (i.get("por_que_posicao") or "")}
        prot_a = {i["codigo"] for i in pa_.get("insumos") or [] if "protegido" in (i.get("por_que_posicao") or "")}
        # WEB51: cliente que trocou a ordem dos PAs dele — a falta que o pedido novo causou nas vezes do cliente é
        # repassada pela prioridade do próprio cliente (pode cair num PA dele que está na frente na fila)
        if not y.get("r8") and any("do mesmo cliente" in (i.get("por_que_posicao") or "") or "do cliente —" in (i.get("por_que_posicao") or "")
                                   for i in pd_.get("insumos") or []):
            y["prioridade_cliente"] = True
            y["causa"] = (y.get("causa") or "") + (" Este cliente tem PA priorizado: o material que ele perdeu é repartido pela prioridade "
                                                   "dele, por isso a falta pode cair neste pedido mesmo que ele esteja antes na fila.")
        if prot_d - prot_a:
            y["r8"] = True
            y["causa"] = ("Proteção de material completo: com o pedido novo, pedidos de outro cliente que já estavam com o material completo passaram a segurar o "
                          f"material ({len(prot_d - prot_a)} insumo(s)) e este pedido, que não estava completo, espera por eles. ") + (y.get("causa") or "")
    resumo_ped = []
    for v in valid:
        ls = [l for l in linhas if l["pedido"] == v["indice"]]
        for x in sem_calculo.get(v["indice"], []):
            v["erros"].append(f"A parte de {x['cod_cli']} ({x['quantidade']:,.0f}) não voltou do cálculo da carteira. Confira o CNPJ e a fábrica; "
                              "se continuar, avise o administrador.".replace(",", "."))
        precos_pend = [l for l in ls if l["preco"].get("pendente")]
        precos_pend += [x for x in sem_calculo.get(v["indice"], []) if cd.preco(d, x["pa"], x["cod_cli"], custos).get("pendente")]
        ent = max((l["previsao"] or "9999" for l in ls), default=None)
        resumo_ped.append(dict(v, linhas=len(ls), atende=bool(ls) and all(l["atende"] for l in ls), previsao=None if ent == "9999" else ent,
                               valor=round(sum(l["valor"] or 0 for l in ls), 2), precos_pendentes=len(precos_pend),
                               pronto_para_sap=not v["erros"] and not precos_pend and bool(ls)))
    clientes_af = sorted({y["cliente"] for y in pio})
    # WEB51 (Guilherme, 09/12): entrega que não dá para cumprir → avisa e mostra quando seria possível. A data pedida
    # antes do prazo de produção põe o pedido na frente de todos na fila (a data de necessidade já passou): por isso o
    # portal recalcula com a data possível e mostra quantos pedidos pioram nesse caso.
    datas_possiveis = []
    for v in resumo_ped:
        ls = [l for l in linhas if l["pedido"] == v["indice"]]
        if not ls or all(l["atende"] for l in ls):
            continue
        pedida = min(l["entrega"] for l in ls)
        lt = max(int(l.get("lt_producao") or 0) for l in ls)
        minimo = (g.data_base + dt.timedelta(days=lt)).isoformat()
        prevs = [l["previsao"] for l in ls]
        possivel = max(prevs) if all(prevs) else None
        motivo = (f"a entrega pedida ({_br(pedida)}) é antes do prazo de produção ({lt} dia(s): no mínimo {_br(minimo)}, com todo o material em casa)"
                  if pedida < minimo else "o material não fica completo a tempo")
        datas_possiveis.append(dict(indice=v["indice"], pedida=pedida, possivel=possivel, minimo_producao=minimo, motivo=motivo,
                                    passa_na_frente=pedida < minimo))
    alternativa = None
    if datas_possiveis and not dados.get("_sem_alternativa") and all(x["possivel"] for x in datas_possiveis):
        novas = {x["indice"]: x["possivel"] for x in datas_possiveis}
        r2 = None
        for _ in range(3):                    # com a data nova o pedido vai para outra vez na fila: confere de novo
            ped2 = [dict(p, entrega=novas.get(i, p.get("entrega"))) for i, p in enumerate(pedidos, start=1)]
            try:
                r2 = calcular_cenario(s, u, dict(dados, pedidos=ped2, _sem_alternativa=True))
            except HTTPException:
                r2 = None
                break
            faltam = {x["indice"]: x["possivel"] for x in r2.get("datas_possiveis") or [] if x["possivel"]}
            if not faltam:
                break
            novas.update(faltam)
        if r2 is not None:
            alternativa = dict(entregas={str(i): e for i, e in novas.items()}, atendem=not r2.get("datas_possiveis"),
                               pioraram=r2["resumo"]["pioraram"], clientes_afetados=r2["resumo"]["clientes_afetados"])
            for x in datas_possiveis:
                x["possivel"] = novas.get(x["indice"], x["possivel"])
    return dict(hoje=g.data_base.isoformat(), carga_id=g.id, pedidos=resumo_ped, linhas=linhas, pos=resumo_po,
                datas_possiveis=datas_possiveis, alternativa=alternativa,
                pioraram=pio, melhoraram=cmp_["melhoraram"], alvos=cmp_["alvos"],
                resumo=dict(n_linhas=len(linhas), atendem=sum(1 for l in linhas if l["atende"]), pioraram=len(pio), clientes_afetados=clientes_af,
                            protegidas_afetadas=sum(1 for y in pio if y.get("programado")),
                            valor=round(sum(l["valor"] or 0 for l in linhas), 2), precos_pendentes=sum(x["precos_pendentes"] for x in resumo_ped),
                            erros=sum(len(v["erros"]) for v in valid), pos_com_erro=sum(1 for r in resumo_po if r["erros"])),
                pendente_ti=[x for x, ok in (("estado (UF) de cada CNPJ", d["tem_uf"]), ("volume pendente da PO", d["tem_volume_po"]),
                                                     ("lote mínimo do cliente (tabelas do time de Custos)", d.get("tem_lote_minimo_sap"))) if not ok])


def _mascara(r, u, s):
    """Planejador / comercial / consulta: dos pedidos de OUTROS clientes que pioram ou melhoram aparece só o nome do
    cliente e quantos pedidos (regra do portal: de outros clientes, só o nome)."""
    if r is None or u is None or u.perfil in VEEM_TODOS or getattr(u, "acesso_geral", False):
        return r
    vis = {c.nome for c in clientes_permitidos(u, s)}
    out = dict(r)
    for k in ("pioraram", "melhoraram"):
        lst = r.get(k) or []
        out[k] = [y for y in lst if y.get("cliente") in vis]
        outros: dict = {}
        for y in lst:
            if y.get("cliente") not in vis:
                outros[y.get("cliente") or "?"] = outros.get(y.get("cliente") or "?", 0) + 1
        out[f"outros_{k}"] = outros
    return out


@router.post("/api/cenarios/calcular")
def calcular(dados: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    return _mascara(calcular_cenario(s, u, dados), u, s)


# ------------------------------------------------------------------ gravar, listar, histórico
def _situacao(r: dict) -> str:
    if r["resumo"]["erros"]:
        return "GRAVADO COM PENDÊNCIAS"
    if r["resumo"]["precos_pendentes"]:
        return "AGUARDANDO CUSTOS"
    return "PRONTO PARA O SAP"


def _resumo_txt(r: dict) -> str:
    x = r["resumo"]
    t = f"{x['atendem']} de {x['n_linhas']} linha(s) atendem na data"
    t += f" · {x['pioraram']} pedido(s) da carteira pioram" + (f" ({', '.join(x['clientes_afetados'][:4])})" if x["clientes_afetados"] else "")
    if x["precos_pendentes"]:
        t += f" · {x['precos_pendentes']} preço(s) aguardando Custos"
    return t


def _json_cen(c: db.Cenario, s, com_fotos=False, u=None) -> dict:
    u = s.get(db.Usuario, c.usuario_id) if c.usuario_id else None
    fotos = list(s.scalars(select(db.CenarioFoto).where(db.CenarioFoto.cenario_id == c.id).order_by(db.CenarioFoto.quando.desc())))
    out = dict(id=c.id, nome=c.nome, situacao=c.situacao, criado_em=c.criado_em.isoformat(timespec="minutes"),
               atualizado_em=(c.atualizado_em or c.criado_em).isoformat(timespec="minutes"), por=u.nome if u else "", observacao=c.observacao or "",
               dados=json.loads(c.dados or "{}"), carga_id=c.carga_id, n_fotos=len(fotos), ultimo_resumo=fotos[0].resumo if fotos else "")
    if c.situacao == "AGUARDANDO CUSTOS" and fotos:      # Custos já informou os preços que faltavam? → avisar para recalcular
        try:
            r0 = json.loads(fotos[0].resultado)
            pend = [l for l in r0.get("linhas") or [] if (l.get("preco") or {}).get("pendente")]
            if pend:
                d, cus = cd.dados(_carga(s)), _custos(s)
                out["preco_chegou"] = all(not cd.preco(d, l["pa"], l["cod"], cus).get("pendente") for l in pend)
        except Exception:                            # noqa: BLE001
            pass
    if com_fotos:
        nomes = {}
        out["fotos"] = []
        for f in fotos:
            if f.usuario_id not in nomes:
                uu = s.get(db.Usuario, f.usuario_id) if f.usuario_id else None
                nomes[f.usuario_id] = uu.nome if uu else ""
            out["fotos"].append(dict(id=f.id, quando=f.quando.isoformat(timespec="minutes"), por=nomes[f.usuario_id], motivo=f.motivo, carga_id=f.carga_id, resumo=f.resumo))
        out["resultado"] = _mascara(json.loads(fotos[0].resultado), u, s) if fotos else None
    return out


def _meu(c: db.Cenario, u) -> bool:
    return c.usuario_id == u.id or u.perfil in ("ADMIN", "GESTOR", "PCP")


@router.get("/api/cenarios")
def listar(u=Depends(usuario_atual), s=Depends(get_db)):
    q = select(db.Cenario).where(db.Cenario.situacao != "DESCARTADO").order_by(db.Cenario.atualizado_em.desc())
    if u.perfil not in ("ADMIN", "GESTOR", "PCP", "CUSTOS"):
        q = q.where(db.Cenario.usuario_id == u.id)
    return [_json_cen(c, s) for c in s.scalars(q)]


@router.post("/api/cenarios")
def gravar(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{id?, nome, dados:{pedidos, prioridades}, observacao?} — calcula de novo e guarda a foto."""
    if u.perfil in ("CONSULTA", "COMERCIAL", "CUSTOS"):
        raise HTTPException(403, "Seu perfil só simula; quem grava cenário é o planejador, o PCP ou o gestor.")
    nome = (d.get("nome") or "").strip()
    if not nome:
        raise HTTPException(400, "Dê um nome ao cenário (ex.: PO 4500123 — Wepink).")
    r = calcular_cenario(s, u, d.get("dados") or {})
    if d.get("id"):
        c = s.get(db.Cenario, int(d["id"]))
        if c is None or not _meu(c, u):
            raise HTTPException(404, "Cenário não encontrado.")
        if c.situacao == "LANÇADO NO SAP":
            raise HTTPException(400, "Este cenário já foi lançado no SAP: para outro pedido, grave um cenário novo.")
        motivo = "ALTERADO"
    else:
        c = db.Cenario(usuario_id=u.id)
        s.add(c)
        motivo = "GRAVADO"
    c.nome, c.dados, c.observacao = nome[:200], json.dumps(d.get("dados") or {}, ensure_ascii=False, default=str), (d.get("observacao") or "")[:2000]
    c.situacao, c.carga_id, c.atualizado_em = _situacao(r), r["carga_id"], dt.datetime.now()
    s.flush()
    s.add(db.CenarioFoto(cenario_id=c.id, usuario_id=u.id, motivo=motivo, carga_id=r["carga_id"], resumo=_resumo_txt(r),
                         resultado=json.dumps(r, ensure_ascii=False, default=str)))
    s.add(db.Auditoria(usuario_id=u.id, acao="cenario", detalhe=f"{motivo}: {c.nome} — {_resumo_txt(r)}"))
    s.commit()
    return _json_cen(c, s, com_fotos=True, u=u)


@router.get("/api/cenarios/{cid}")
def detalhe(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    c = s.get(db.Cenario, cid)
    if c is None or not (_meu(c, u) or u.perfil == "CUSTOS"):
        raise HTTPException(404, "Cenário não encontrado.")
    return _json_cen(c, s, com_fotos=True, u=u)


@router.get("/api/cenarios/{cid}/fotos/{fid}")
def foto(cid: int, fid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    c = s.get(db.Cenario, cid)
    f = s.get(db.CenarioFoto, fid)
    if c is None or f is None or f.cenario_id != cid or not (_meu(c, u) or u.perfil == "CUSTOS"):
        raise HTTPException(404, "Foto não encontrada.")
    return dict(id=f.id, quando=f.quando.isoformat(timespec="minutes"), motivo=f.motivo, resumo=f.resumo, resultado=_mascara(json.loads(f.resultado), u, s))


@router.post("/api/cenarios/{cid}/recalcular")
def recalcular(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    c = s.get(db.Cenario, cid)
    if c is None or not _meu(c, u):
        raise HTTPException(404, "Cenário não encontrado.")
    r = calcular_cenario(s, u, json.loads(c.dados or "{}"))
    if c.situacao != "LANÇADO NO SAP":              # lançado continua lançado (o recálculo só mostra a situação de hoje)
        c.situacao = _situacao(r)
    c.carga_id, c.atualizado_em = r["carga_id"], dt.datetime.now()
    s.add(db.CenarioFoto(cenario_id=c.id, usuario_id=u.id, motivo="RECALCULADO", carga_id=r["carga_id"], resumo=_resumo_txt(r),
                         resultado=json.dumps(r, ensure_ascii=False, default=str)))
    s.commit()
    return _json_cen(c, s, com_fotos=True, u=u)


@router.delete("/api/cenarios/{cid}")
def descartar(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    c = s.get(db.Cenario, cid)
    if c is None or not _meu(c, u):
        raise HTTPException(404, "Cenário não encontrado.")
    if c.situacao == "LANÇADO NO SAP":
        raise HTTPException(400, "Cenário já lançado no SAP: fica no histórico (para cancelar o pedido de venda, cancele no SAP).")
    c.situacao, c.atualizado_em = "DESCARTADO", dt.datetime.now()
    s.add(db.Auditoria(usuario_id=u.id, acao="cenario", detalhe=f"DESCARTADO: {c.nome}"))
    s.commit()
    return dict(ok=True)


def _docs_pv(c: db.Cenario, s, u) -> dict:
    """Documentos do POST /Orders (um pedido de venda por CNPJ × fábrica), pendências e AVISOS (05/12/2026: o PV sempre é
    adicionado — limite de crédito, licença vencida do cliente e lead time planejado só avisam)."""
    f = s.scalar(select(db.CenarioFoto).where(db.CenarioFoto.cenario_id == c.id).order_by(db.CenarioFoto.quando.desc()).limit(1))
    r = json.loads(f.resultado) if f else calcular_cenario(s, u, json.loads(c.dados or "{}"))
    dados = json.loads(c.dados or "{}")
    # um pedido de venda por CNPJ × filial da Lipson (revisão SAP 03/12): as entregas e PAs viram LINHAS, cada uma com a sua data
    from . import compras_dados as _cdd, sap_conector
    # BPLId confirmado pelo Guilherme (04/12/2026): fábrica A (LA) = 1 Matriz, B (LB) = 3 Filial — a config pode mudar
    bpl = (sap_conector.config(s).get("filiais_bpl") or {"A": 1, "B": 3})
    g = _carga(s)
    try:
        dcarga = cd.dados(g)
    except Exception:
        dcarga = {}
    try:
        cli_cad = _cdd.dados(g).get("clientes") or {}
        itens_cad = _cdd.dados(g).get("itens") or {}
    except Exception:                                # noqa: BLE001
        cli_cad, itens_cad = {}, {}
    from .compra_inteligente import _q as _qq, _um
    pend_um, avisos_um = [], []
    uso_cli = {c_["cod"]: c_.get("uso") or "" for c_ in dcarga.get("clientes", [])}
    sem_dep = []
    grupos: dict = {}
    for l in r["linhas"]:
        p = (dados.get("pedidos") or [])[l["pedido"] - 1]
        fil = p.get("filial") or ""
        g_ = grupos.setdefault((l["cod"], fil), dict(CardCode=l["cod"], BPL_IDAssignedToInvoice=bpl.get(fil),
                                                     _po=set(), _linhas=[], DocumentLines=[]))
        # nº do pedido que vai na nota (RDR1.U_SKILL_NP, 15 caracteres): igual à PO, ou o número que o cliente pediu na nota
        ped_nf = str(p.get("ped_nf") or l["po"] or "").strip()
        g_["_po"].add(ped_nf)
        g_["_linhas"].append(l)
        uso = uso_cli.get(l["cod"]) or ""
        dep, motivo = cd.deposito_expedicao(dcarga, l["cod"], fil, l["pa"]) if dcarga else (None, "carga não lida")
        if dep is None:
            sem_dep.append(motivo)
        # WEB44: unidade de venda ≠ unidade de estoque (cliente que compra por caixa / milheiro) — converte pelo cadastro do item
        qv, pv_ = l["quantidade"], (l["preco"] or {}).get("preco")
        it_ = itens_cad.get(l["pa"]) or {}
        uv, ue, fv = _um(it_.get("um_venda")), _um(it_.get("um")), it_.get("fator_venda")
        if uv and ue and uv != ue:
            if fv is None or fv <= 0:
                pend_um.append(f"{l['pa']}: vendido em {uv} e o cadastro do item não tem os itens por unidade de venda — corrija o cadastro no SAP "
                               "(sem a conversão o pedido iria com a quantidade errada).")
            else:
                qv = round(l["quantidade"] / fv, 6)
                pv_ = round(pv_ * fv, 6) if pv_ else pv_
                if fv == 1:
                    avisos_um.append(f"{l['pa']}: unidade de venda {uv} diferente da de estoque {ue} com 1 por unidade no cadastro — confira a conversão.")
                else:
                    avisos_um.append(f"{l['pa']}: vendido em {uv} de {_qq(fv)} {ue} — o pedido vai com {_qq(qv)} {uv} ({_qq(l['quantidade'])} {ue})"
                                     + ("; ATENÇÃO: não fecha caixa inteira." if abs(qv - round(qv)) > 1e-6 else "."))
        g_["DocumentLines"].append(dict(ItemCode=l["pa"], Quantity=qv, ShipDate=l["entrega"],
                                        UnitPrice=pv_, DiscountPercent=0,
                                        Usage=int(uso) if uso.isdigit() else (uso or None), WarehouseCode=dep,
                                        U_ASPS_PO=l["po"] or None, U_ASPS_Vol=p.get("volume_po") or None,
                                        U_SKILL_NP=ped_nf[:15] or None, U_SKILL_ItemPed=str(len(g_["DocumentLines"]) + 1)))
    docs, avisos = [], list(dict.fromkeys(avisos_um))
    hoje = r.get("hoje") or dt.date.today().isoformat()
    for (cod, fil), g_ in grupos.items():
        pos = sorted(x for x in g_.pop("_po") if x)
        ls = g_.pop("_linhas")
        datas = [x["ShipDate"] for x in g_["DocumentLines"] if x["ShipDate"]]
        cad = cli_cad.get(cod) or {}
        doc = dict(g_, NumAtCard=(pos[0] if len(pos) == 1 else ", ".join(pos)[:100]) or None, DocDueDate=min(datas) if datas else None)
        # Titular do PV = planejador do cliente (campo "Comprador" do cadastro do PN, código do funcionário) — 05/12/2026
        if str(cad.get("planejador_cod") or "").strip().isdigit():
            doc["DocumentsOwner"] = int(str(cad["planejador_cod"]).strip())
        docs.append(doc)
        nome = cad.get("nome") or cod
        total = sum((x["UnitPrice"] or 0) * (x["Quantity"] or 0) for x in g_["DocumentLines"])
        if cad.get("limite") is not None and cad.get("saldo") is not None and cad["saldo"] + total > cad["limite"] + 0.005:
            avisos.append(f"{nome} ({cod}): limite de crédito R$ {cad['limite']:,.2f}, em aberto R$ {cad['saldo']:,.2f} + este pedido R$ {total:,.2f} "
                          "passa do limite. O pedido é adicionado assim mesmo (o financeiro decide a liberação).".replace(",", "X").replace(".", ",").replace("X", "."))
        for lic, venc in (cad.get("licencas") or {}).items():
            if venc and venc < hoje:
                avisos.append(f"{nome} ({cod}): licença {lic} vencida em {venc[8:10]}/{venc[5:7]}/{venc[:4]}. O pedido é adicionado assim mesmo — avise o cliente.")
        for l in ls:
            if l.get("lt_planejado") and l.get("entrega") and l["entrega"] < (dt.date.fromisoformat(hoje) + dt.timedelta(days=int(l["lt_planejado"]))).isoformat():
                avisos.append(f"{l['pa']} para {nome}: entrega {l['entrega'][8:10]}/{l['entrega'][5:7]} antes do lead time planejado "
                              f"({int(l['lt_planejado'])} dias = maior lead time de insumo + prazo de produção). Só aviso: o pedido é adicionado.")
    pend = []
    if any(not (l["preco"] or {}).get("preco") for l in r["linhas"]):
        pend.append("Há preço aguardando Custos.")
    if any(d["BPL_IDAssignedToInvoice"] is None for d in docs):
        pend.append("Filial da Lipson sem o código do SAP (BPLId): a TI informa em Conexão SAP (filiais A/B → BPLId, descoberta D12).")
    if any(x.get("Usage") is None for d_ in docs for x in d_["DocumentLines"]):
        pend.append("Utilização da linha = \"Uso principal\" do cadastro do cliente: falta a aba USO_CLIENTE na carga (consulta v9, BLOCO 21).")
    for m in sorted(set(sem_dep)):
        pend.append("Depósito de expedição da linha: " + m)
    pend += list(dict.fromkeys(pend_um))
    if any(len(str(p_.get("ped_nf") or "").strip()) > 15 for p_ in (dados.get("pedidos") or [])):
        pend.append("Nº do pedido na nota com mais de 15 caracteres: o SAP guarda só 15 (campo Número do Pedido de Compra).")
    return dict(r=r, documentos=docs, pendencias=pend, avisos=avisos)


@router.get("/api/cenarios/{cid}/previa-sap")
def previa_sap(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    """O que vai ao SAP (Service Layer, POST /Orders) — um pedido de venda por CNPJ × fábrica, com os avisos (crédito,
    licença do cliente, lead time) que não bloqueiam."""
    c = s.get(db.Cenario, cid)
    if c is None or not _meu(c, u):
        raise HTTPException(404, "Cenário não encontrado.")
    x = _docs_pv(c, s, u)
    st = sap_gravar.status_criar(s, "PV")
    pend = list(x["pendencias"])
    pend += [("Envio ao SAP desligado: " + st["motivo"]) if not st["ativo"] else "Envio ao SAP ligado.",
             "Código de imposto, CFOP, condição de pagamento, endereços e data de cancelamento o SAP preenche sozinho pelo cliente, pela "
             "utilização e pelo item (conferir no 1º pedido da base de teste). Série não precisa: o PV tem uma série só. Titular = planejador "
             "do cliente (campo Comprador do cadastro do PN). Campos conferidos na tela em 04/12: U_ASPS_PO, U_ASPS_Vol, U_SKILL_NP, U_SKILL_ItemPed.",
             f"Antes de enviar, o portal procura no SAP um pedido com a mesma referência do portal (campo {sap_gravar.campo_ref(s)}) e não cria em dobro.",
             "Validações do B1UP (B1 Validation System) não rodam quando o pedido entra pelo Service Layer: as regras que valem para o PV "
             "precisam estar no portal ou na TransactionNotification do SAP."]
    pode = st["ativo"] and u.perfil in sap_gravar.CRIA["PV"]["perfis"] and c.situacao == "PRONTO PARA O SAP" and not x["pendencias"]
    return dict(documentos=x["documentos"], pendencias=pend, avisos=x["avisos"], pode_enviar=pode,
                bloqueio="" if pode else (st["motivo"] if not st["ativo"] else "O cenário precisa estar PRONTO PARA O SAP e sem pendências."
                                          if u.perfil in sap_gravar.CRIA["PV"]["perfis"] else "Seu perfil não lança pedido de venda."),
                enviados=[dict(quando=f_.quando.isoformat(timespec="minutes"), motivo=f_.motivo, resumo=f_.resumo)
                          for f_ in s.scalars(select(db.CenarioFoto).where(db.CenarioFoto.cenario_id == c.id, db.CenarioFoto.motivo.in_(("ENVIADO AO SAP", "ERRO AO ENVIAR")))
                                              .order_by(db.CenarioFoto.quando.desc()))])


@router.post("/api/cenarios/{cid}/enviar-sap")
def enviar_sap(cid: int, d: dict = Body(default={}), u=Depends(usuario_atual), s=Depends(get_db)):
    """Lança no SAP os pedidos de venda do cenário (um por CNPJ × fábrica). O PV SEMPRE é adicionado: crédito, licença
    do cliente e lead time só avisam (o usuário confirma que leu: {confirmo_avisos: true})."""
    c = s.get(db.Cenario, cid)
    if c is None or not _meu(c, u):
        raise HTTPException(404, "Cenário não encontrado.")
    if u.perfil not in sap_gravar.CRIA["PV"]["perfis"]:
        raise HTTPException(403, "Seu perfil não lança pedido de venda no SAP (Planejador ou Administrador).")
    if c.situacao != "PRONTO PARA O SAP":
        raise HTTPException(400, f"O cenário está \"{c.situacao}\": só o PRONTO PARA O SAP vai para o SAP.")
    x = _docs_pv(c, s, u)
    if x["pendencias"]:
        raise HTTPException(400, "Resolva antes: " + " · ".join(x["pendencias"]))
    if x["avisos"] and not d.get("confirmo_avisos"):
        raise HTTPException(409, "Confirme que leu os avisos (crédito / licença / lead time / unidade de venda) antes de lançar.")
    st = sap_gravar.status_criar(s, "PV")
    if not st["ativo"]:
        raise HTTPException(400, st["motivo"])
    # trava contra clique duplo: só um envio por vez muda PRONTO → ENVIANDO
    from sqlalchemy import update as _upd
    if s.execute(_upd(db.Cenario).where(db.Cenario.id == c.id, db.Cenario.situacao == "PRONTO PARA O SAP").values(situacao="ENVIANDO AO SAP")).rowcount != 1:
        s.rollback()
        raise HTTPException(409, "Este cenário já está sendo lançado (clique duplo ou outra aba).")
    s.commit()
    c.situacao = "ENVIANDO AO SAP"
    res = []
    for doc in x["documentos"]:
        ref = f"PORTAL-PV-{c.id}-{doc['CardCode']}-{doc.get('BPL_IDAssignedToInvoice') or 'X'}"
        r = sap_gravar.criar_documento(s, u, "PV", doc, ref, por_item=False)
        res.append(dict(cliente=doc["CardCode"], filial=doc.get("BPL_IDAssignedToInvoice"), ok=r["ok"], numero=r.get("numero"), mensagem=r["mensagem"]))
    tudo = all(r_["ok"] for r_ in res)
    resumo = "; ".join(f"{r_['cliente']}: {'PV ' + r_['numero'] if r_['ok'] else 'ERRO — ' + r_['mensagem'][:120]}" for r_ in res)
    s.add(db.CenarioFoto(cenario_id=c.id, usuario_id=u.id, motivo="ENVIADO AO SAP" if tudo else "ERRO AO ENVIAR", carga_id=x["r"].get("carga_id"),
                         resumo=resumo[:1000], resultado=json.dumps(x["r"], ensure_ascii=False, default=str)))
    c.situacao = "LANÇADO NO SAP" if tudo else ("LANÇADO EM PARTE — VER ERROS" if any(r_["ok"] for r_ in res) else "PRONTO PARA O SAP")
    c.atualizado_em = dt.datetime.now()
    s.add(db.Auditoria(usuario_id=u.id, acao="pv_portal", detalhe=f"cenário {c.id} {c.nome}: {resumo}"[:2000]))
    s.commit()
    return dict(ok=tudo, resultado=res, avisos=x["avisos"], situacao=c.situacao)


# ------------------------------------------------------------------ CUSTOS: preço por estado
PODEM_CUSTOS = ("CUSTOS", "ADMIN", "GESTOR")


@router.get("/api/custos/pendentes")
def custos_pendentes(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in PODEM_CUSTOS:
        raise HTTPException(403, "Só Custos, Gestor e Administrador informam preço.")
    g = _carga(s)
    d = cd.dados(g)
    custos = _custos(s)
    nomes_pa = {p["pa"]: p["descricao"] for p in d["pas"]}
    por_cod = {c["cod"]: c for c in d["clientes"]}
    pend = {}
    for c in s.scalars(select(db.Cenario).where(db.Cenario.situacao.notin_(("DESCARTADO", "ENVIADO AO SAP", "LANÇADO NO SAP")))):
        dados = json.loads(c.dados or "{}")
        uu = s.get(db.Usuario, c.usuario_id) if c.usuario_id else None
        for p in dados.get("pedidos") or []:
            for x in p.get("divisao") or []:
                if not p.get("pa") or not x.get("cod"):
                    continue
                pr = cd.preco(d, p["pa"], x["cod"], custos)
                if not pr.get("pendente"):
                    continue
                cli = por_cod.get(x["cod"], {})
                k = (p["pa"], pr["uf"], cli.get("grupo", ""))
                y = pend.setdefault(k, dict(pa=p["pa"], descricao=nomes_pa.get(p["pa"], ""), uf=pr["uf"], grupo=cli.get("grupo", ""),
                                            cliente=cli.get("nome_grupo") or cli.get("nome") or x["cod"], cnpjs=[], cenarios=[], motivo=pr.get("motivo", ""),
                                            referencia=pr.get("referencia"), quantidade=0.0))
                if x["cod"] not in y["cnpjs"]:
                    y["cnpjs"].append(x["cod"])
                if c.nome not in [z["nome"] for z in y["cenarios"]]:
                    y["cenarios"].append(dict(id=c.id, nome=c.nome, por=uu.nome if uu else ""))
                y["quantidade"] += float(x.get("quantidade") or 0)
    hist = []
    for p in s.scalars(select(db.PrecoCustos).order_by(db.PrecoCustos.quando.desc()).limit(300)):
        if not cd.preco_valido(p.preco):
            continue
        uu = s.get(db.Usuario, p.usuario_id) if p.usuario_id else None
        hist.append(dict(id=p.id, pa=p.pa, descricao=nomes_pa.get(p.pa, ""), uf=p.uf, grupo=p.grupo, preco=p.preco, observacao=p.observacao,
                         por=uu.nome if uu else "", quando=p.quando.isoformat(timespec="minutes")))
    return dict(pendentes=sorted(pend.values(), key=lambda y: (y["cliente"], y["pa"], y["uf"])), historico=hist, tem_uf=d["tem_uf"])


UFS = {"AC", "AL", "AP", "AM", "BA", "CE", "DF", "ES", "GO", "MA", "MT", "MS", "MG", "PA", "PB", "PR", "PE", "PI", "RJ", "RN", "RS", "RO", "RR",
       "SC", "SP", "SE", "TO", "EX"}


@router.post("/api/custos/precos")
def custos_gravar(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{pa, uf, grupo?, preco, observacao?} — preço do PA naquele estado (vale quando não há nota faturada)."""
    if u.perfil not in PODEM_CUSTOS:
        raise HTTPException(403, "Só Custos, Gestor e Administrador informam preço.")
    pa, uf = str(d.get("pa") or "").strip(), str(d.get("uf") or "").strip().upper()[:2]
    if not pa or uf not in UFS:
        raise HTTPException(400, "Informe o PA e o estado (UF válida, 2 letras).")
    if len(pa) > 40 or len(str(d.get("grupo") or "")) > 100:
        raise HTTPException(400, "PA ou grupo inválido.")
    try:
        preco = float(str(d.get("preco")).replace(",", "."))
    except (TypeError, ValueError):
        raise HTTPException(400, "Preço inválido.")
    if not cd.preco_valido(preco):
        raise HTTPException(400, "Preço inválido: R$ 0, R$ 1 ou acima de R$ 1.000.000 não são aceitos. Informe o preço real do PA (por unidade).")
    s.add(db.PrecoCustos(pa=pa, uf=uf, grupo=(d.get("grupo") or "").strip(), preco=round(preco, 6), observacao=(d.get("observacao") or "")[:500], usuario_id=u.id))
    s.add(db.Auditoria(usuario_id=u.id, acao="preco_custos", detalhe=f"{pa} {uf} {d.get('grupo') or ''}: R$ {preco:.4f}"))
    s.commit()
    # cenários que esperavam este preço deixam de esperar (a situação muda no próximo recálculo; aqui só a marca)
    return dict(ok=True)


# ------------------------------------------------------------------ POs do cliente com saldo
@router.get("/api/pos-cliente")
def pos_cliente(u=Depends(usuario_atual), s=Depends(get_db)):
    """POs do cliente, uma linha por PO × PA: volume (da carga quando o campo existir; senão o informado pelo
    planejador), quanto já está em pedido de venda (aberto) e faturado, e o SALDO sem pedido; aviso de PO abaixo do lote mínimo."""
    g = _carga(s)
    d = cd.dados(g)
    vis = _grupos_visiveis(u, s)
    nome_grupo = {}
    for c in d["clientes"]:
        nome_grupo.setdefault(c["grupo"], c["nome_grupo"] or c["nome"])
    # o que está em cenários gravados (ainda não lançado no SAP), por PO × PA — e o volume digitado no cenário
    em_cen: dict = {}
    for c in s.scalars(select(db.Cenario).where(db.Cenario.situacao != "DESCARTADO")):
        for p in (json.loads(c.dados or "{}").get("pedidos") or []):
            if not (p.get("po") or "").strip() or not p.get("pa"):
                continue
            k = (p.get("grupo") or "", p["po"].strip(), p["pa"].split(" ")[0])
            e = em_cen.setdefault(k, dict(qtd=0.0, nomes=set(), volume=None))
            e["qtd"] += sum(float(x.get("quantidade") or 0) for x in p.get("divisao") or [])
            e["nomes"].add(c.nome)
            if float(p.get("volume_po") or 0) > 0:
                e["volume"] = float(p["volume_po"])
    pos = cd.pos_por_pa(d, _manuais(s))
    for k, e in em_cen.items():                      # PO que só existe em cenário: aparece também
        if k not in pos and k[0]:
            pos[k] = dict(grupo=k[0], po=k[1], pa=k[2], descricao="", em_pedido=0.0, aberto=0.0, faturado=0.0, cnpjs=[], pedidos=[], lancado=0.0,
                          volume=None, saldo=None, lote_minimo=None, origem_volume="", observacao="", ultima_entrega=None)
    out = []
    for (grp, po, pa), x in pos.items():
        cli = nome_grupo.get(grp, grp)
        if vis is not None and grp not in vis and cli not in vis:
            continue
        e = em_cen.get((grp, po, pa))
        x = dict(x, em_cenario=round(e["qtd"], 6) if e else 0.0, cenarios=sorted(e["nomes"]) if e else [])
        if not x.get("volume") and e and e["volume"]:
            x.update(volume=e["volume"], origem_volume="digitado no cenário", saldo=round(e["volume"] - (x.get("lancado") or 0), 6))
        vol, saldo, lm = x["volume"], x["saldo"], x["lote_minimo"]
        sit = ("SEM VOLUME" if not vol else "COM SALDO" if (saldo or 0) > EPS else "FECHADA" if abs(saldo or 0) <= EPS else "PASSOU DO VOLUME")
        if vol and x["em_cenario"] > max(saldo or 0, 0) + EPS:
            sit = "CENÁRIO PASSA DO SALDO"           # o que está em cenário gravado é mais do que o saldo da PO
        elif vol and sit == "COM SALDO" and x["em_cenario"] > EPS and abs(x["em_cenario"] - (saldo or 0)) <= EPS:
            sit = "SALDO EM CENÁRIO"                 # o saldo inteiro já está num cenário gravado (falta só lançar no SAP)
        x["saldo_sem_cenario"] = round(max((saldo or 0) - x["em_cenario"], 0), 6) if vol else None
        out.append(dict(x, cliente=cli, pas=[pa], abaixo_lote=bool(lm and vol and vol < lm - EPS), situacao=sit))
    ordem = {"CENÁRIO PASSA DO SALDO": 0, "COM SALDO": 1, "SALDO EM CENÁRIO": 2, "SEM VOLUME": 3, "PASSOU DO VOLUME": 4, "FECHADA": 5}
    out.sort(key=lambda x: (ordem[x["situacao"]], x["cliente"], x["po"], x["pa"]))
    return dict(pos=out, tem_volume_po=d["tem_volume_po"], hoje=g.data_base.isoformat())


@router.post("/api/pos-cliente")
def pos_gravar(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{grupo, po, pa, volume, lote_minimo?, observacao?} — volume da PO para aquele PA. PROVISÓRIO até o campo do SAP ser conhecido."""
    if u.perfil in ("CONSULTA", "COMERCIAL", "CUSTOS", "COMPRADOR"):
        raise HTTPException(403, "Quem informa a PO é o planejador do cliente.")
    grp, po = str(d.get("grupo") or "").strip(), str(d.get("po") or "").strip()
    if len(po) > 60 or len(str(d.get("pa") or "")) > 40:
        raise HTTPException(400, "Número da PO ou PA inválido.")
    if not grp or not po:
        raise HTTPException(400, "Informe o cliente (grupo) e o número da PO.")
    vis = _grupos_visiveis(u, s)
    if vis is not None and grp not in vis:
        raise HTTPException(403, "Esse cliente não está na sua carteira.")
    pa = (d.get("pa") or "").strip().upper()
    m = s.scalar(select(db.PoCliente).filter_by(grupo=grp, po=po, pa=pa))
    if m is None:
        m = db.PoCliente(grupo=grp, po=po, pa=pa)
        s.add(m)
    from .gravacao import num
    vol = num(d.get("volume"), "o volume da PO", 0, 1e9)
    lm = num(d.get("lote_minimo"), "o lote mínimo", 0, 1e9)
    if vol is not None and vol <= 0:
        raise HTTPException(400, "O volume da PO precisa ser maior que zero.")
    m.volume, m.lote_minimo = vol, lm
    m.observacao, m.usuario_id, m.atualizado_em = (d.get("observacao") or "")[:500], u.id, dt.datetime.now()
    s.add(db.Auditoria(usuario_id=u.id, acao="po_cliente", detalhe=f"{grp} PO {po}: volume {m.volume} lote mínimo {m.lote_minimo}"))
    s.commit()
    return dict(ok=True)
