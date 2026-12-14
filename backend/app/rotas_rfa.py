"""WEB44 — Portal de Compras: Validação do RFA, correção de linha do RFA (gravada no SAP quando ligado), unidades de venda
dos PA e comparação MRP do Beas/SPS × Portal de Compras.

Regras do Guilherme (07–08/12/2026):
* Aba "Validação do RFA": todos os erros/avisos do RFA de cada cliente (o planejador da carteira corrige) e da Lipson (os
  compradores), mais os itens com demanda e SEM negociação. Também confere a unidade de venda dos PA (cliente que compra por
  caixa ou milheiro).
* Corrigir pelo portal só linha que JÁ existe (incluir negociação continua no SAP). Gravado no SAP pelo Service Layer (PATCH no
  UDO) — desligado por padrão: com a gravação desligada a correção fica registrada para alguém fazer no SAP.
* Permissões: planejador = RFA dos clientes dele (inclusive preço); comprador = RFA da Lipson; administrador = todos; gestor e
  PCP só consultam. Histórico imutável (quem, quando, campo, de → para, motivo, resultado no SAP).
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import compra_inteligente as ci, db, sap_gravar
from .auth import get_db, usuario_atual
from .portal_compras import LIPSON, Ctx, _pode, eh_industrializacao, montar_sugestoes

router = APIRouter()
EDITA = ("ADMIN", "COMPRADOR", "PLANEJADOR")
MOEDAS = ("R$", "USD", "EUR", "GBP", "CHF", "JPY", "CNY")


def _br(iso) -> str:
    return f"{iso[8:10]}/{iso[5:7]}/{iso[:4]}" if iso else "—"


def _donos_visiveis(ctx: Ctx, s) -> list[tuple[str, str]]:
    """[(dono, grupo)] que o usuário vê na Validação: todos (Lipson + clientes) ou os clientes da carteira do planejador."""
    cli = [(c.nome, c.grupo_economico or "") for c in s.scalars(select(db.Cliente).where(db.Cliente.ativo.is_(True)).order_by(db.Cliente.nome))
           if not c.nome.startswith("__") and c.grupo_economico]
    out = [(LIPSON, ci.cs.LIPSON)] if ctx.todos else []
    return out + [(n, g) for n, g in cli if ctx.ve(n)]


def pode_editar(ctx: Ctx, dono: str) -> tuple[bool, str]:
    p = ctx.u.perfil
    if p not in EDITA:
        return False, "Seu perfil só consulta o RFA."
    if p == "ADMIN":
        return True, ""
    if p == "COMPRADOR":
        return (True, "") if dono == LIPSON else (False, "RFA do cliente: quem corrige é o planejador da carteira.")
    if dono == LIPSON:
        return False, "RFA da Lipson: quem corrige é o Comprador."
    return (True, "") if dono in ctx.nomes else (False, "Cliente que não está na sua carteira.")


def unidades_venda(ctx: Ctx, donos: set[str]) -> list[dict]:
    """PA da carteira com unidade de venda diferente da de estoque (caixa, milheiro): erro sem conversão, aviso com 1 por unidade."""
    itens = ctx.cd.get("itens") or {}
    nome_g = {g: n for n, g in ctx.grupo_de.items() if g}
    vistos, out = set(), []
    for p in (ctx.cg.get("pedidos") or []):
        cli = nome_g.get(p.get("grupo") or "")
        if not cli or cli not in donos or (p["pa"], cli) in vistos:
            continue
        vistos.add((p["pa"], cli))
        it = itens.get(p["pa"]) or {}
        uv, ue, fv = ci._um(it.get("um_venda")), ci._um(it.get("um")), it.get("fator_venda")
        if not uv or uv == ue:
            continue
        if fv in (None, 0) or (fv or 0) <= 0:
            nivel, txt = "erro", f"vendido em {uv} sem itens por unidade de venda no cadastro: o pedido de venda fica bloqueado até corrigir"
        elif fv == 1:
            nivel, txt = "aviso", f"unidade de venda {uv} diferente da de estoque {ue} com 1 por unidade: conferir a conversão"
        else:
            nivel, txt = "ok", f"vendido em {uv} de {ci._q(fv)} {ue}"
        out.append(dict(cliente=cli, pa=p["pa"], descricao=it.get("nome") or p.get("descricao") or "", um_estoque=ue, um_venda=uv,
                        fator=fv, nivel=nivel, texto=txt))
    return sorted(out, key=lambda x: ({"erro": 0, "aviso": 1}.get(x["nivel"], 2), x["cliente"], x["pa"]))


@router.get("/api/portal-compras/rfa/validacao")
def validacao(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        return dict(existe=False)
    if not ctx.cd.get("tem_rfa"):
        return dict(existe=True, tem_rfa=False, aviso="A carga do SAP não trouxe o RFA (consulta v11, BLOCO 24). Sem ele não há o que validar.",
                    donos=[], unidades_venda=[])
    donos = _donos_visiveis(ctx, s)
    contas = defaultdict(list)
    for c, i in ctx.ins.items():
        d = i.get("dono") or ""
        if eh_industrializacao(c, d):
            continue
        contas[d].append((c, c.split("@")[0], (i.get("necessidade_total") or 0) > 1e-9))
    itens_um = {k: v.get("um") or "" for k, v in (ctx.cd.get("itens") or {}).items()}
    tem_reg = set((ctx.cd.get("rfa_cliente") or {}).keys())
    # cliente só de industrialização (o cliente envia o insumo) e sem RFA: nada a validar
    alvos = [dict(dono=d, grupo=g, lipson=(d == LIPSON), contas=contas.get(d, [])) for d, g in donos
             if d == LIPSON or g in tem_reg or contas.get(d)]
    res = ci.validacao(ctx.cd, ctx.hoje, alvos, itens_um)
    nome_item = {k: v.get("nome") or "" for k, v in (ctx.cd.get("itens") or {}).items()}
    pend = defaultdict(list)                     # correções registradas e ainda não vistas na carga (desligado ou erro no SAP)
    # todas as correções da linha (a gravação no SAP pode estar desligada: a correção registrada continua aparecendo até o SAP mudar)
    for a in s.scalars(select(db.RFAAlteracao).order_by(db.RFAAlteracao.id.desc()).limit(3000)):
        pend[f"{a.tabela}|{a.code}|{a.linha}"].append(dict(quando=a.quando.isoformat(timespec="minutes"), por=a.usuario_nome,
                                                           campo=ci.CAMPOS_RFA.get(a.campo, ("", "", a.campo))[2],
                                                           de=a.de, para=a.para, situacao=a.situacao))
    for r in res:
        r["pode_editar"], r["porque"] = pode_editar(ctx, r["dono"])
        for x in r["problemas"]:
            x["descricao"] = nome_item.get(x.get("item") or "", "")
            x["correcoes"] = pend.get(x["chave"], [])
        for x in r["falta_cadastro"]:
            x["descricao"] = nome_item.get(x["item"], "")
        for x in r["ignorados"]:
            x["desde"] = _br(x.get("desde"))
    uv = unidades_venda(ctx, {d for d, _ in donos if d != LIPSON})
    return dict(existe=True, tem_rfa=True, hoje=ctx.hoje, donos=res, unidades_venda=uv, sap=sap_gravar.status_rfa(s),
                campos={k: dict(rotulo=v[2], tipo=v[1]) for k, v in ci.CAMPOS_RFA.items()},
                totais=dict(erros=sum(r["n_erros"] for r in res), avisos=sum(r["n_avisos"] for r in res),
                            falta=sum(len(r["falta_cadastro"]) for r in res), unidades=sum(1 for x in uv if x["nivel"] != "ok")))


def _acha_linha(ctx: Ctx, chave: str):
    """(negociação, dono) pela chave 'TABELA|CODE|LINHA' na carga atual."""
    tab = (chave or "").split("|")[0]
    if tab.startswith("LIP"):
        for lst in (ctx.cd.get("rfa_lipson") or {}).values():
            for n in lst:
                if f"{n.get('tabela')}|{n.get('code') or n.get('item')}|{n.get('linha')}" == chave:
                    return n, LIPSON, ci.cs.LIPSON
        return None, "", ""
    nome_g = defaultdict(list)
    for nome, g in ctx.grupo_de.items():
        if g:
            nome_g[g].append(nome)
    for g, regs in (ctx.cd.get("rfa_cliente") or {}).items():
        for reg in regs.values():
            for lst in (reg.get("linhas") or {}).values():
                for n in lst:
                    if f"{n.get('tabela')}|{n.get('code')}|{n.get('linha')}" == chave:
                        return n, (sorted(nome_g.get(g) or [""])[0]), g
    return None, "", ""


def _valor(campo: str, tipo: str, v):
    if tipo == "num":
        try:
            x = float(str(v).replace(",", ".")) if not isinstance(v, (int, float)) or isinstance(v, bool) else float(v)
        except (TypeError, ValueError):
            raise HTTPException(400, f"{ci.CAMPOS_RFA[campo][2]}: número inválido.")
        if x != x or x < 0 or x > 1e9 or (campo in ("preco", "fator", "emb", "minimo") and x <= 0):
            raise HTTPException(400, f"{ci.CAMPOS_RFA[campo][2]}: valor fora do permitido ("
                                     + ("maior que zero" if campo in ("preco", "fator", "emb", "minimo") else "zero ou mais") + ").")
        return x
    if tipo == "data":
        try:
            x = dt.date.fromisoformat(str(v)[:10])
        except ValueError:
            raise HTTPException(400, f"{ci.CAMPOS_RFA[campo][2]}: data inválida.")
        if not (dt.date(2000, 1, 1) <= x <= dt.date.today() + dt.timedelta(days=3660)):
            raise HTTPException(400, f"{ci.CAMPOS_RFA[campo][2]}: data fora do período aceito (até 10 anos à frente).")
        return x.isoformat()
    t = str(v if v is not None else "").strip()
    if campo == "tipo_taxa":
        if t not in ("0", "1", "2"):
            raise HTTPException(400, "Tipo de taxa: 0 = real, 1 = PTAX do dia anterior, 2 = média do mês anterior.")
        return t
    if campo == "moeda":
        t = t.upper()
        if t not in MOEDAS:
            raise HTTPException(400, f"Moeda: use {', '.join(MOEDAS)}.")
        return t
    if not t or len(t) > 50 or any(ch in t for ch in "<>\"'\\") or t[:1] in "=+-@" or any(ord(ch) < 32 or ord(ch) == 127 for ch in t):
        raise HTTPException(400, f"{ci.CAMPOS_RFA[campo][2]}: texto vazio ou inválido (até 50 caracteres).")
    return t.upper() if campo in ("um_compra", "um_estoque") else t


@router.put("/api/portal-compras/rfa/linha")
def corrigir_linha(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{chave, campos: {preco, emb, minimo, fator, ...}, motivo} — corrige uma linha do RFA que já existe."""
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None or not ctx.cd.get("tem_rfa"):
        raise HTTPException(404, "Sem RFA na carga atual.")
    if not isinstance(d, dict) or not isinstance(d.get("campos"), dict) or not d["campos"]:
        raise HTTPException(400, "Informe a linha do RFA e os campos a corrigir.")
    n, dono, grupo = _acha_linha(ctx, str(d.get("chave") or ""))
    if n is None or (dono != LIPSON and not ctx.ve(dono)):
        raise HTTPException(404, "Linha do RFA não encontrada na carga atual.")
    pode, porque = pode_editar(ctx, dono)
    if not pode:
        raise HTTPException(403, porque)
    motivo = d.get("motivo") if isinstance(d.get("motivo"), str) else ""
    motivo = "".join(ch for ch in motivo if ord(ch) >= 32).strip()
    if len(motivo) < 3:
        raise HTTPException(400, "Informe o motivo da correção (fica no histórico).")
    novos, sap_campos = {}, {}
    for k, v in d["campos"].items():
        if k not in ci.CAMPOS_RFA:
            raise HTTPException(400, f"Campo que não se corrige pelo portal: {k}.")
        tecnico, tipo, _rot = ci.CAMPOS_RFA[k]
        x = _valor(k, tipo, v)
        if str(x) != str(n.get(k)) and not (tipo == "num" and n.get(k) is not None and abs(float(n[k]) - x) < 1e-9):
            novos[k] = x
            sap_campos[tecnico] = x
    if not novos:
        raise HTTPException(400, "Nada mudou: os valores são os mesmos da carga.")
    simul = dict(n, **novos)
    v = ci.validar(simul, ctx.hoje, ((ctx.cd.get("itens") or {}).get(n.get("item") or "") or {}).get("um") or "")
    st = sap_gravar.status_rfa(s)
    if st["ativo"]:
        try:
            r = sap_gravar.gravar_rfa(s, n.get("tabela") or "", str(n.get("code") or n.get("item")), str(n.get("linha") or ""), sap_campos)
            situacao, msg = "GRAVADO NO SAP", r["mensagem"]
        except Exception as e:                       # noqa: BLE001 — o motivo vai para o histórico e para a tela
            situacao, msg = "ERRO NO SAP", str(e)[:1000]
    else:
        situacao, msg = "NÃO GRAVADO NO SAP", st["motivo"]
    for k, x in novos.items():
        s.add(db.RFAAlteracao(usuario_id=u.id, usuario_nome=u.nome, tabela=n.get("tabela") or "", code=str(n.get("code") or n.get("item")),
                              linha=str(n.get("linha") or ""), item=n.get("item") or "", dono=dono, campo=k, de=str(n.get(k) if n.get(k) is not None else "")[:200],
                              para=str(x)[:200], motivo=motivo[:300], situacao=situacao, mensagem=msg))
    s.add(db.Auditoria(usuario_id=u.id, acao="rfa_correcao", detalhe=f"{situacao} {d.get('chave')} {novos} — {motivo[:200]}"[:4000]))
    s.commit()
    if situacao == "ERRO NO SAP":
        raise HTTPException(502, "O SAP recusou a correção: " + msg)
    return dict(ok=True, situacao=situacao, mensagem=msg, restam=v,
                aviso=("Gravado no SAP. A sugestão de compra usa o valor novo na próxima carga do SAP." if situacao == "GRAVADO NO SAP" else
                       "Registrado no portal, mas NÃO gravado no SAP: " + msg + " Faça a correção no SAP; a próxima carga traz o valor novo."))


@router.get("/api/portal-compras/rfa/historico")
def historico_rfa(item: str | None = None, code: str | None = None, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    q = select(db.RFAAlteracao).order_by(db.RFAAlteracao.id.desc())
    if item:
        q = q.where(db.RFAAlteracao.item == item.strip().upper())
    if code:
        q = q.where(db.RFAAlteracao.code == code.strip())
    out = [dict(id=a.id, quando=a.quando.isoformat(timespec="minutes"), por=a.usuario_nome, tabela=a.tabela, code=a.code, linha=a.linha, item=a.item,
                dono=a.dono, campo=ci.CAMPOS_RFA.get(a.campo, ("", "", a.campo))[2], de=a.de, para=a.para, motivo=a.motivo, situacao=a.situacao,
                mensagem=a.mensagem) for a in s.scalars(q.limit(1000)) if (a.dono == LIPSON and ctx.todos) or ctx.ve(a.dono)]
    return dict(alteracoes=out)


@router.get("/api/portal-compras/comparacao-mrp")
def comparacao_mrp(u=Depends(usuario_atual), s=Depends(get_db)):
    """Convivência: quanto o MRP do Beas (exportado para o portal MRP da SPS) manda comprar × a sugestão do Portal de Compras."""
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        return dict(existe=False)
    if not ctx.cd.get("tem_mrp_beas"):
        return dict(existe=True, tem_mrp=False, linhas=[],
                    aviso="A carga não trouxe o MRP do Beas (consulta v11, BLOCO 27 — a SPS confirma a view). Sem ele não há o que comparar.")
    nome_g = {g: n for n, g in ctx.grupo_de.items() if g}
    depg = ctx.cd.get("dep_grupo") or {}
    beas = defaultdict(float)
    for m in ctx.cd.get("mrp_beas") or []:
        g = (depg.get(m["deposito"]) or ("", ""))[0] or (ci.cs.LIPSON if m["deposito"].startswith("L") else "")
        dono = LIPSON if g == ci.cs.LIPSON else nome_g.get(g, "")
        if dono:
            beas[(m["item"], dono)] += m["comprar"] or 0.0
    portal, necess = defaultdict(float), defaultdict(float)
    desc = {}
    for r in montar_sugestoes(ctx, s):
        if r.get("tipo") == "CLIENTE ENVIAR":
            continue
        portal[(r["item"], r["dono"])] += r.get("sugerido") or 0.0
        necess[(r["item"], r["dono"])] += max(0.0, (r.get("sugerido") or 0.0) - (r.get("sobra") or 0.0))
        desc[r["item"]] = r.get("descricao") or ""
    nomes = {k: v.get("nome") or "" for k, v in (ctx.cd.get("itens") or {}).items()}
    linhas = []
    for k in sorted(set(beas) | set(portal)):
        item, dono = k
        if not ctx.ve(dono):
            continue
        b, p, nc = round(beas.get(k, 0.0), 3), round(portal.get(k, 0.0), 3), round(necess.get(k, 0.0), 3)
        if b <= 1e-9 and p <= 1e-9:
            continue
        # igual = a necessidade do portal (antes de arredondar pela embalagem) bate com o Beas (2%) ou o Beas fica entre ela e a compra
        sit = ("SÓ NO BEAS" if p <= 1e-9 else "SÓ NO PORTAL" if b <= 1e-9 else
               "IGUAL" if (abs(b - nc) <= max(1.0, 0.02 * max(b, nc)) or nc - 1e-6 <= b <= p + 1e-6) else "DIFERENTE")
        linhas.append(dict(item=item, descricao=desc.get(item) or nomes.get(item, ""), dono=dono, beas=b, portal=p, necessidade_portal=nc,
                           diferenca=round(p - b, 3), situacao=sit))
    ordem = {"SÓ NO BEAS": 0, "SÓ NO PORTAL": 1, "DIFERENTE": 2, "IGUAL": 3}
    linhas.sort(key=lambda x: (ordem[x["situacao"]], -abs(x["diferenca"]), x["item"]))
    tot = defaultdict(int)
    for x in linhas:
        tot[x["situacao"]] += 1
    return dict(existe=True, tem_mrp=True, linhas=linhas, totais=dict(tot),
                explicacao="O portal calcula a cada carga do SAP com a carteira, o estoque (Lote Pendente conta), os PCs e as OPs abertas, e arredonda "
                           "pela negociação do RFA (mínimo e embalagem). O MRP do Beas é o que hoje vai para o portal MRP da SPS. Diferença grande = conferir "
                           "o insumo nas duas telas antes de comprar.")


@router.post("/api/admin/email/compras-agora")
def email_compras_agora(u=Depends(usuario_atual), s=Depends(get_db)):
    """Administrador: manda agora o e-mail do Portal de Compras (resumo e urgentes) — o mesmo que sai depois de cada carga."""
    if u.perfil != "ADMIN":
        raise HTTPException(403, "Só o Administrador.")
    from . import alertas_compras
    r = alertas_compras.enviar_pos_carga(s)
    if r.get("desligado"):
        raise HTTPException(400, "O envio de e-mail está desligado (Conexão SAP e E-mail).")
    return r
