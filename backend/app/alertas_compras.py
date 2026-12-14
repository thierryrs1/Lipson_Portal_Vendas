"""WEB44 — avisos do Portal de Compras para quem cuida de cada estoque.

* Central de Avisos e Minhas tarefas: uma TAREFA por cliente com insumo para comprar (para o planejador da carteira) e uma para o
  estoque da Lipson (para os compradores); aviso de RFA com erro de cadastro que bloqueia compra.
* E-mail: depois de cada carga do SAP, um RESUMO por pessoa (só quando a lista muda) e um e-mail na hora para o URGENTE (cada
  insumo urgente uma vez por dia). Só com o e-mail ligado (Conexão SAP e E-mail); cada envio fica registrado.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import html
import json
import logging
import threading
import time

from sqlalchemy import select

from . import db

log = logging.getLogger("portal.compras.avisos")
_cache: dict = {}
_trava = threading.Lock()
TTL = 600


def resumo(u, s) -> dict:
    """{dono: {n, urgentes, bloqueados, itens:[...]}} do que ESTE usuário compra (planejador: clientes dele; comprador: Lipson;
    admin/gestor: tudo, como informação). Guardado por 10 minutos por carga e usuário (a tela de avisos abre muitas vezes)."""
    from .portal_compras import Ctx, montar_sugestoes
    if u.perfil not in ("ADMIN", "GESTOR", "COMPRADOR", "PLANEJADOR"):
        return {}
    ctx = Ctx(u, s)
    if ctx.g is None:
        return {}
    chave = (ctx.g.id, u.id, u.perfil, tuple(sorted(ctx.nomes)))
    with _trava:
        x = _cache.get(chave)
        if x and time.time() - x[0] < TTL:
            return x[1]
    out: dict = {}
    for r in montar_sugestoes(ctx, s):
        if r.get("tipo") == "CLIENTE ENVIAR" and u.perfil == "COMPRADOR":
            continue
        if u.perfil in ("COMPRADOR", "PLANEJADOR") and not ctx.compra(r["dono"])[0]:
            continue
        if r.get("pedido_portal"):                   # já pedido pelo portal depois desta carga: não é mais tarefa
            continue
        d = out.setdefault(r["dono"], dict(n=0, urgentes=0, bloqueados=0, enviar=0, itens=[]))
        d["n"] += 1
        d["urgentes"] += 1 if r.get("urgente") else 0
        d["bloqueados"] += 1 if r["status"] == "BLOQUEADO" else 0
        d["enviar"] += 1 if r.get("tipo") == "CLIENTE ENVIAR" else 0
        d["itens"].append(dict(conta=r["codigo"], item=r["item"], descricao=r["descricao"], um=r["um"], quantidade=r["sugerido"],
                               urgente=bool(r.get("urgente")), status=r["status"], tipo=r.get("tipo"), bloqueio=r.get("bloqueio_rfa") or "",
                               pedir_ate=r.get("pedir_ate")))
    with _trava:
        for k in [k for k in _cache if k[0] != ctx.g.id]:
            _cache.pop(k, None)
        _cache[chave] = (time.time(), out)
    return out


def limpar_cache():
    with _trava:
        _cache.clear()


def _n(v) -> str:
    return f"{v:,.0f}".replace(",", ".") if isinstance(v, (int, float)) else str(v)


def avisos(u, s, add) -> None:
    """Acrescenta na Central de Avisos (tipo COMPRA): a tarefa de compra de cada cliente/Lipson e o aviso de RFA com erro."""
    try:
        res = resumo(u, s)
    except Exception as e:                           # noqa: BLE001 — aviso nunca derruba a central
        log.warning("avisos de compra: %s", e)
        return
    from .rotas_alertas import carga_global
    g, _o, _e = carga_global(s)
    for dono, d in sorted(res.items()):
        lip = dono == "LIPSON"
        quem = "COMPRADOR" if lip else "PLANEJADOR"
        ex = "; ".join(f"{x['item']} {x['descricao'][:40]}{' (URGENTE)' if x['urgente'] else ''}" for x in d["itens"][:4])
        titulo = (f"Portal de Compras — {'Lipson' if lip else dono}: {d['n']} insumo(s) para "
                  f"{'pedir o envio' if d['enviar'] == d['n'] else 'comprar'}" + (f", {d['urgentes']} urgente(s)" if d["urgentes"] else ""))
        detalhe = (ex + ("…" if d["n"] > 4 else "") + ". "
                   + (f"{d['bloqueados']} bloqueado(s) (RFA ou licença: ver o motivo na linha). " if d["bloqueados"] else "")
                   + ("Os compradores fazem o pedido." if lip else "Quem pede é o planejador da carteira."))
        add("COMPRA", "alta" if d["urgentes"] else "media", titulo, detalhe, f"{g.id if g else 0}|{dono}|{d['n']}|{d['urgentes']}",
            f"portal-compras?dono={dono}", "" if lip else dono, dono=quem)
        bloq = [x for x in d["itens"] if x["bloqueio"]]
        if bloq:
            add("RFA_ERRO", "alta", f"RFA com erro bloqueando compra — {'Lipson' if lip else dono}: {len(bloq)} insumo(s)",
                "; ".join(f"{x['item']}: {x['bloqueio'][:120]}" for x in bloq[:3]) + ("…" if len(bloq) > 3 else "")
                + ". Corrija na aba Validação do RFA do Portal de Compras.",
                f"{g.id if g else 0}|{dono}|{len(bloq)}", "portal-compras?aba=rfa", "" if lip else dono, dono=quem)


# ------------------------------------------------------------------ e-mail depois da carga
def _corpo(u, titulo: str, blocos: list[tuple[str, list[dict]]], link: str) -> tuple[str, str]:
    linhas, txt = [], [f"Olá, {u.nome}. {titulo}", ""]
    for dono, itens in blocos:
        linhas.append(f'<tr><td colspan="4" style="background:#F3ECE8;padding:6px 8px;font-weight:bold;color:#7E3331">{html.escape(dono)}</td></tr>')
        txt.append(dono)
        for x in itens[:40]:
            st = "URGENTE" if x["urgente"] else x["status"]
            linhas.append(f'<tr><td style="padding:4px 8px">{html.escape(x["item"])}</td><td style="padding:4px 8px">{html.escape(x["descricao"][:70])}</td>'
                          f'<td style="padding:4px 8px;text-align:right">{_n(x["quantidade"])} {html.escape(x["um"])}</td>'
                          f'<td style="padding:4px 8px;color:{"#B03A2E" if st in ("URGENTE", "BLOQUEADO") else "#4F4C4D"}">{st}'
                          + (f' — {html.escape(x["bloqueio"][:90])}' if x["bloqueio"] else "") + "</td></tr>")
            txt.append(f"  {x['item']} {x['descricao'][:60]} — {_n(x['quantidade'])} {x['um']} [{st}]")
    corpo = (f'<div style="font-family:Arial,sans-serif;color:#2E2A2A;max-width:780px">'
             f'<div style="background:#7E3331;color:#FFF8F5;padding:12px 16px;font-size:18px">Lipson · Portal de Compras</div>'
             f'<p>Olá, {html.escape(u.nome.split()[0])}. {html.escape(titulo)}</p>'
             f'<table style="border-collapse:collapse;width:100%;font-size:13px">{"".join(linhas)}</table>'
             + (f'<p><a href="{html.escape(link)}" style="color:#7E3331">Abrir o Portal de Compras</a></p>' if link else "")
             + '<p style="color:#7A7476;font-size:11px">E-mail automático do portal, depois da carga do SAP.</p></div>')
    return corpo, "\n".join(txt) + (f"\n\nPortal: {link}" if link else "")


def enviar_pos_carga(s, forcar: bool = False) -> dict:
    """Resumo (quando a lista de alguém mudou) e urgentes (cada insumo uma vez por dia) para planejadores e compradores."""
    from . import emailer
    c = emailer.config(s, com_senha=True)
    res = dict(ok=True, resumos=[], urgentes=[], erros=[], desligado=not c["ativo"])
    if not c["ativo"] and not forcar:
        res["ok"] = False
        return res
    limpar_cache()
    reg = db.ler_config(s, "compras_email_enviado", {}) or {}
    hoje = dt.date.today().isoformat()
    link = (c.get("link_portal") or "").rstrip("/") + "/portal-compras" if c.get("link_portal") else ""
    for u in s.scalars(select(db.Usuario).where(db.Usuario.ativo.is_(True), db.Usuario.perfil.in_(("PLANEJADOR", "COMPRADOR")))):
        if not u.email or u.recebe_email is False:
            continue
        try:
            r = resumo(u, s)
        except Exception as e:                       # noqa: BLE001
            res["erros"].append(f"{u.login}: {e}")
            continue
        blocos = [("Lipson" if d == "LIPSON" else d, x["itens"]) for d, x in sorted(r.items()) if x["itens"]]
        if not blocos:
            continue
        urg = [(d, [i for i in its if i["urgente"] and f"{u.id}|{i['conta']}|{hoje}" not in reg]) for d, its in blocos]
        urg = [(d, its) for d, its in urg if its]
        if urg:
            h, t = _corpo(u, "URGENTE: insumo(s) que precisam ser pedidos agora (a necessidade já passou ou chega antes do prazo).", urg, link)
            try:
                emailer.enviar(c, [u.email], "Portal de Compras — URGENTE", h, t)
                for _d, its in urg:
                    for i in its:
                        reg[f"{u.id}|{i['conta']}|{hoje}"] = dt.datetime.now().isoformat(timespec="minutes")
                res["urgentes"].append(f"{u.login} ({sum(len(x) for _, x in urg)})")
            except Exception as e:                   # noqa: BLE001
                res["erros"].append(f"{u.login} (urgente): {e}")
        assin = hashlib.sha1(json.dumps([(d, sorted((i["conta"], round(i["quantidade"] or 0)) for i in its)) for d, its in blocos]).encode()).hexdigest()
        if reg.get(f"{u.id}|RESUMO") == assin:
            continue
        h, t = _corpo(u, f"Depois da última carga do SAP, há {sum(len(x) for _, x in blocos)} insumo(s) para você pedir:", blocos, link)
        try:
            emailer.enviar(c, [u.email], "Portal de Compras — o que pedir depois da carga do SAP", h, t)
            reg[f"{u.id}|RESUMO"] = assin
            res["resumos"].append(u.login)
        except Exception as e:                       # noqa: BLE001
            res["erros"].append(f"{u.login} (resumo): {e}")
    reg = {k: v for k, v in reg.items() if k.endswith("RESUMO") or k.rsplit("|", 1)[-1] >= (dt.date.today() - dt.timedelta(days=7)).isoformat()}
    db.gravar_config(s, "compras_email_enviado", reg)
    s.add(db.Auditoria(acao="email compras", detalhe=f"resumos {len(res['resumos'])}, urgentes {len(res['urgentes'])}, erros {len(res['erros'])}"))
    s.commit()
    return res


def disparar_pos_carga():
    """Roda em segundo plano (a importação da carga não espera o e-mail)."""
    def _rodar():
        try:
            with db.SessionLocal() as s:
                enviar_pos_carga(s)
        except Exception as e:                       # noqa: BLE001
            log.warning("e-mail de compras depois da carga: %s", e)
    threading.Thread(target=_rodar, daemon=True, name="email-compras").start()
