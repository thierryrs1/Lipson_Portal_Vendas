"""PORTAL DE COMPRAS (aba nova, 05/12/2026) — o que comprar, de quem, quanto, para quando e POR QUÊ.

Resolve as dores do portal MRP da SPS (diagnóstico de 05/12/2026):
* mostra quem gera a compra (cliente, pedido de venda, PO, PA, data em que o pedido foi lançado);
* necessidade com data já passada fica numa faixa ATRASADO (compra urgente em 5 dias úteis); pedido/OP muito antigo
  ainda aberto é separado como "verificar se a OP ainda vale" (não vira compra);
* separa a necessidade pelo MÊS EM QUE O INSUMO PRECISA ESTAR NA FÁBRICA (entrega do PA − prazo de produção), no
  horizonte inteiro; a data para pedir (necessidade − lead time) fica numa coluna à parte;
* separa estoque, lotes e pedidos de compra em aberto; item sem falta não aparece;
* sugere o fornecedor pelas regras (tela Regras de fornecedor) e mostra preço, lead time, pontualidade, licença e a
  sobra do lote mínimo; guarda o histórico de cada decisão (o que o portal sugeriu, o que foi pedido e a demanda);
* gera o PC no SAP (um por fornecedor × fábrica, item recusado não derruba os outros), o PDF e o envio por e-mail com
  registro (quem enviou, para quem, dia e hora). Gravação no SAP e e-mail ficam DESLIGADOS por padrão.

Quem usa: Comprador (insumos do estoque da Lipson), Planejador (estoque dos clientes dele e o envio da
industrialização), Administrador. Gestor e PCP só consultam. O cálculo é o mesmo do portal (motor), nada muda nele.
"""
from __future__ import annotations

import datetime as dt
import json
import math
import re
import unicodedata
from collections import defaultdict
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import Response
from sqlalchemy import select

from . import carga_sap as cs_, cenario_dados as cd, compra_inteligente as ci, compras_dados as cdd, db, sap_conector, sap_gravar
from .auth import clientes_permitidos, get_db, usuario_atual
from .rotas_alertas import carga_global

router = APIRouter()
VE = ("ADMIN", "GESTOR", "PCP", "COMPRADOR", "PLANEJADOR")
COMPRA = ("ADMIN", "COMPRADOR", "PLANEJADOR")
EDITA_REGRAS = ("ADMIN", "GESTOR")
LIPSON = "LIPSON"
PARAM_PADRAO = dict(dias_uteis_urgente=5, dias_op_antiga=60, fora_prefixos=[], fora_so_lipson=True, dias_carga_velha=2, feriados=[],
                    meses_max_cobertura=6, economia_min_valor=500, economia_min_pct=5,
                    folga_entrega_dias=7, janela_entrega_dias=7, antecipar_aviso_dias=15)      # WEB45: entrega 7 dias corridos antes, juntando por semana
REGRAS_PADRAO = [
    dict(id=1, ativo=True, nome="Contrato BASF", tipo="SEMPRE", itens=[], descricao="", fornecedor_atual="BASF", fornecedor_atual_nao="",
         fornecedor="BASF", observacao="Item com contrato BASF: compra sempre da BASF."),
    dict(id=2, ativo=True, nome="Sun Chemical", tipo="SEMPRE", itens=[], descricao="", fornecedor_atual="SUN CHEMICAL", fornecedor_atual_nao="",
         fornecedor="SUN CHEMICAL", observacao="Item da Sun Chemical: compra sempre da Sun Chemical."),
    dict(id=3, ativo=True, nome="Filtro solar fora da BASF", tipo="PODE", itens=[], descricao="FILTRO SOLAR|FILTRO UV|UVA|UVB",
         fornecedor_atual="", fornecedor_atual_nao="BASF", fornecedor="SYMRISE",
         observacao="Filtro solar que não é da BASF também pode ser comprado da Symrise (aparece como alternativa)."),
]
MOTIVOS = ("Lote mínimo / múltiplo do fornecedor", "Estoque de segurança", "Previsão do cliente (forecast)", "Pedido do cliente incerto",
           "Preço ou negociação em andamento", "Material alternativo / substituto", "Preço melhor na embalagem maior", "Demanda futura", "Outro")
MOTIVOS_ACIMA = ("Preço melhor na embalagem maior", "Demanda futura", "Outro")     # comprar ACIMA da sugestão (WEB44): lista curta
_MES = "janeiro fevereiro março abril maio junho julho agosto setembro outubro novembro dezembro".split()


# ------------------------------------------------------------------ utilidades
def _br(d) -> str:
    d = str(d or "")
    return f"{d[8:10]}/{d[5:7]}/{d[:4]}" if len(d) >= 10 and d[4] == "-" else (d or "—")


def _q(v) -> str:
    from .rotas_alertas import _n
    return _n(v)


def _norm(s) -> str:
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().upper().strip()


def rot_mes(m: str) -> str:
    if m == "ATRASADO":
        return "ATRASADO"
    return f"{_MES[int(m[5:7]) - 1][:3]}/{m[2:4]}" if m and len(m) >= 7 and m[:4].isdigit() else m


def _pascoa(a: int) -> dt.date:
    """Domingo de Páscoa (algoritmo de Meeus/Jones/Butcher)."""
    a_, b_, c_ = a % 19, a // 100, a % 100
    d_, e_ = b_ // 4, b_ % 4
    f_ = (b_ + 8) // 25
    g_ = (b_ - f_ + 1) // 3
    h_ = (19 * a_ + b_ - d_ - g_ + 15) % 30
    i_, k_ = c_ // 4, c_ % 4
    l_ = (32 + 2 * e_ + 2 * i_ - h_ - k_) % 7
    m_ = (a_ + 11 * h_ + 22 * l_) // 451
    mes = (h_ + l_ - 7 * m_ + 114) // 31
    dia = ((h_ + l_ - 7 * m_ + 114) % 31) + 1
    return dt.date(a, mes, dia)


_FERIADOS: dict = {}
FERIADOS_EXTRAS: set = set()          # datas da tela Regras (feriados municipais/estaduais, emendas) — carregadas por Ctx


def feriados(ano: int) -> set:
    """Feriados nacionais (fixos + Carnaval, Sexta-feira Santa e Corpus Christi) e os da tela Regras de fornecedor."""
    if ano not in _FERIADOS:
        p = _pascoa(ano)
        fixos = {(1, 1), (4, 21), (5, 1), (9, 7), (10, 12), (11, 2), (11, 15), (11, 20), (12, 25)}
        s = {dt.date(ano, m, d) for m, d in fixos}
        s |= {p - dt.timedelta(days=48), p - dt.timedelta(days=47), p - dt.timedelta(days=2), p + dt.timedelta(days=60)}
        _FERIADOS[ano] = s
    return _FERIADOS[ano] | {x for x in FERIADOS_EXTRAS if x.year == ano}


def eh_util(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in feriados(d.year)


def dia_util(d: dt.date) -> dt.date:
    while not eh_util(d):
        d += dt.timedelta(days=1)
    return d


def soma_dias_uteis(d: dt.date, n: int) -> dt.date:
    while n > 0:
        d += dt.timedelta(days=1)
        if eh_util(d):
            n -= 1
    return d


def dia_util_antes(d: dt.date) -> dt.date:
    while not eh_util(d):
        d -= dt.timedelta(days=1)
    return d


def _serial_iso(n) -> str | None:
    from .servico import _iso
    return _iso(n)


def fila_insumo(ctx, conta: str) -> list[dict]:
    """Linhas do insumo na ORDEM DE ATENDIMENTO do motor (a mesma da 'conta bancária'): consumo, compra (ae) e data em que
    precisa estar na fábrica. É a base das entregas, do 'na frente na fila' e do balanço (WEB45)."""
    from .motor.core import SEM_PREVISAO
    res = ctx.out.get("_res")
    if res is None:
        return []
    idx = getattr(ctx, "_calc_idx", None)
    if idx is None:
        idx = defaultdict(list)
        for c in res.calc:
            idx[c.g.codigo].append(c)
        ctx._calc_idx = idx
    out = []
    for c in sorted(idx.get(conta, []), key=lambda c: (c.rank_ins or c.pa_linha.rank_com_prio, c.idx)):
        if c.nec <= 1e-12 or c.pa_linha.fora:
            continue
        sem = c.data_nec is None or c.data_nec >= SEM_PREVISAO
        d = None if sem else _serial_iso(c.data_nec)
        pl = c.pa_linha
        out.append(dict(posicao=c.rank_ins or pl.rank_com_prio, ordem=pl.ordem, pa=pl.pa, pedido=pl.pedido_cliente or "",
                        prioridade=getattr(pl.decisao, "prioridade", None), motivo_posicao=c.pos_motivo or "",
                        precisa_ate=d, consumo=float(c.nec), comprar=float(c.ae or 0.0)))
    return out


def pcs_da_conta(ctx, conta: str) -> list[dict]:
    """PCs em aberto da conta (com a data já ajustada no portal), da carga atual."""
    idx = getattr(ctx, "_pcs_idx", None)
    if idx is None:
        idx = defaultdict(list)
        for p in (ctx.out.get("pedidos") or {}).get("todos") or []:
            idx[p.get("codigo")].append(p)
        ctx._pcs_idx = idx
    return idx.get(conta, [])


def cobertura_pcs(ctx, conta: str) -> dict:
    """numero do PC -> {cobre: [linhas da fila que ele cobre, com a quantidade], sobra, chega_depois}. O estoque cobre
    primeiro, depois os PCs em ordem de entrega, as linhas na ordem da fila (a mesma conta do motor: PC que chega depois
    da necessidade cobre e aparece como 'chega depois' = antecipar)."""
    disp = float((ctx.ins.get(conta) or {}).get("disponivel") or 0.0)
    fontes = [["ESTOQUE", max(0.0, disp), None]] + [[str(p["numero"]), float(p.get("quantidade") or 0.0), p.get("data")]
                                                      for p in sorted(pcs_da_conta(ctx, conta), key=lambda p: (p.get("data") or "", str(p["numero"])))]
    out = {f[0]: dict(quantidade=f[1], entrega=f[2], cobre=[], sobra=0.0) for f in fontes[1:]}
    k = 0
    for l in fila_insumo(ctx, conta):
        q = l["consumo"]
        while q > 1e-9 and k < len(fontes):
            usa = min(q, fontes[k][1])
            if usa > 1e-9 and fontes[k][0] != "ESTOQUE":
                d = out[fontes[k][0]]
                d["cobre"].append(dict(pedido=l["pedido"], pa=l["pa"], precisa_ate=l["precisa_ate"], quantidade=round(usa, 6),
                                       chega_depois=bool(d["entrega"] and l["precisa_ate"] and d["entrega"] > l["precisa_ate"]),
                                       prioridade=l["prioridade"]))
            fontes[k][1] -= usa
            q -= usa
            if fontes[k][1] <= 1e-9:
                k += 1
        if k >= len(fontes):
            break
    for f in fontes[1:]:
        out[f[0]]["sobra"] = round(max(0.0, f[1]), 6)
    return out


def _foto_json(f) -> dict | None:
    if f is None:
        return None
    d = json.loads(f.dados or "{}")
    return dict(data_base=f.data_base.isoformat() if f.data_base else None, origem=f.origem, portal_pedido_id=f.portal_pedido_id,
                quantidade=f.quantidade, entrega=f.entrega.isoformat() if f.entrega else None, **d)


def pcs_porque(ctx, s, codigo: str, pcs: list[dict]) -> list[dict]:
    """WEB45 — para cada PC em aberto do insumo: de onde veio (portal ou direto no SAP), a demanda que o gerou (foto da
    1ª carga em que apareceu; pelo portal, a demanda gravada na compra) e o que ele cobre hoje."""
    fotos = {f.numero: f for f in s.scalars(select(db.PCFoto).where(db.PCFoto.conta == codigo))}
    if any(str(p["numero"]).split("/")[0] not in fotos for p in pcs) and ctx.g is not None:
        fotografar_pcs(s, ctx.g)                        # 1º uso (base antiga): foto desta carga
        fotos = {f.numero: f for f in s.scalars(select(db.PCFoto).where(db.PCFoto.conta == codigo))}
    primeira = s.scalar(select(db.PCFoto.carga_id).order_by(db.PCFoto.id).limit(1))
    cob = cobertura_pcs(ctx, codigo)
    portal = {}
    for pdc in s.scalars(select(db.PedidoCompraPortal).where(db.PedidoCompraPortal.numero_sap != "")):
        for l in json.loads(pdc.dados or "{}").get("linhas") or []:
            if l.get("conta") == codigo:
                uu = s.get(db.Usuario, pdc.usuario_id) if pdc.usuario_id else None
                portal[str(pdc.numero_sap)] = dict(id=pdc.id, por=uu.nome if uu else "", quando=pdc.criado_em.isoformat(timespec="minutes"),
                                                   situacao=pdc.situacao, motivo=l.get("motivo") or "", sugerido=l.get("sugerido"),
                                                   quantidade=l.get("quantidade"),
                                                   demanda=[{k: d.get(k) for k in ("cliente", "pedido", "pa", "precisa_ate", "quantidade", "falta")}
                                                            for d in (l.get("demanda") or [])][:40])
    out = []
    for p in pcs:
        num = str(p["numero"]).split("/")[0]
        f = fotos.get(num)
        cb = cob.get(str(p["numero"])) or {}
        out.append(dict(numero=p["numero"], fornecedor=p.get("fornecedor"), quantidade=p.get("quantidade"), entrega=p.get("entrega"),
                        data_pedido=p.get("data_pedido"), atrasado=p.get("atrasado"), origem_pc=p.get("origem_pc") or "",
                        origem="PORTAL" if num in portal else "SAP", portal=portal.get(num), foto=_foto_json(f),
                        foto_desde_inicio=bool(f is not None and f.carga_id == primeira),
                        cobre_hoje=cb.get("cobre") or [], sobra_hoje=cb.get("sobra", 0.0),
                        historico=historico_pc(s, codigo, num)))
    return out


def fotografar_pcs(s, imp) -> int:
    """Foto do porquê de cada PC na 1ª carga em que ele aparece (chamada depois de cada carga SAP). Devolve quantas."""
    from types import SimpleNamespace
    from . import servico
    out = servico.calculo_global(imp, s)
    if not out or not (out.get("pedidos") or {}).get("todos"):
        return 0
    ctx = SimpleNamespace(out=out, ins={i["codigo"]: i for i in out["insumos"]})
    ja = {(f.numero, f.conta) for f in s.scalars(select(db.PCFoto))}
    portal = {}
    for pdc in s.scalars(select(db.PedidoCompraPortal).where(db.PedidoCompraPortal.numero_sap != "")):
        portal[str(pdc.numero_sap)] = pdc
    contas = sorted({p["codigo"] for p in out["pedidos"]["todos"]})
    n = 0
    for c in contas:
        pcs = [p for p in pcs_da_conta(ctx, c) if (str(p["numero"]).split("/")[0], c) not in ja]
        if not pcs:
            continue
        cob = cobertura_pcs(ctx, c)
        i = ctx.ins.get(c) or {}
        for p in pcs:
            num = str(p["numero"]).split("/")[0]
            if (num, c) in ja:
                continue
            ja.add((num, c))
            cb = cob.get(str(p["numero"])) or {}
            pdc = portal.get(num)
            s.add(db.PCFoto(numero=num, conta=c, carga_id=imp.id, data_base=imp.data_base, origem="PORTAL" if pdc else "SAP",
                            portal_pedido_id=pdc.id if pdc else None, quantidade=float(p.get("quantidade") or 0.0),
                            fornecedor=p.get("fornecedor") or "", entrega=dt.date.fromisoformat(p["data"]) if p.get("data") else None,
                            dados=json.dumps(dict(disponivel=i.get("disponivel"), necessidade_total=i.get("necessidade_total"),
                                                  outros_pcs=round(sum(float(x.get("quantidade") or 0) for x in pcs_da_conta(ctx, c)) - float(p.get("quantidade") or 0), 6),
                                                  cobre=cb.get("cobre") or [], sobra=cb.get("sobra", 0.0)), ensure_ascii=False)))
            n += 1
    eventos_pcs(s, imp, ctx)
    s.commit()
    return n


def eventos_pcs(s, imp, ctx) -> int:
    """WEB47 — compara os PCs desta carga com o último estado guardado e grava o que mudou (entrou / data / quantidade /
    saiu). A 1ª vez só guarda o estado (sem eventos: não se sabe o que havia antes)."""
    cfg = s.get(db.Config, "pcs_estado")
    ant = json.loads(cfg.valor) if cfg and cfg.valor else None
    if ant is not None and ant.get("_carga") == imp.id:
        return 0
    novo = {}
    for p in (ctx.out.get("pedidos") or {}).get("todos") or []:
        num = str(p["numero"]).split("/")[0]
        k = f"{num}|{p['codigo']}"
        z = novo.setdefault(k, [0.0, None, p.get("fornecedor") or ""])
        z[0] = round(z[0] + float(p.get("quantidade") or 0.0), 6)
        ent = p.get("data_original") or p.get("data")      # a data do SAP (o ajuste do portal entra como AJUSTE NO PORTAL)
        z[1] = min(z[1], ent) if z[1] and ent else (z[1] or ent)
    n = 0
    if ant is not None:
        def ev(k, evento, de="", para="", detalhe=""):
            num, conta = k.split("|", 1)
            s.add(db.PCEvento(numero=num, conta=conta, carga_id=imp.id, data_base=imp.data_base, evento=evento,
                              de=str(de or "")[:60], para=str(para or "")[:60], detalhe=detalhe))
        for k, (q, ent, forn) in novo.items():
            a = ant.get(k)
            if a is None:
                ev(k, "ENTROU", "", f"{q:g}", f"PC novo de {forn or 'fornecedor'} — entrega {_br_iso(ent)}")
                n += 1
                continue
            if (a[1] or "") != (ent or ""):
                ev(k, "DATA MUDOU", _br_iso(a[1]), _br_iso(ent), "fornecedor adiou" if (ent or "") > (a[1] or "") else "fornecedor antecipou")
                n += 1
            if abs(float(a[0] or 0) - q) > 1e-6:
                ev(k, "QUANTIDADE MUDOU", f"{float(a[0]):g}", f"{q:g}",
                   "recebimento parcial ou quantidade alterada no SAP" if q < float(a[0]) else "quantidade aumentada no SAP")
                n += 1
        for k, a in ant.items():
            if k.startswith("_") or k in novo:
                continue
            ev(k, "SAIU", f"{float(a[0]):g}", "0", "saiu da carga: recebido, cancelado ou fechado no SAP")
            n += 1
    novo["_carga"] = imp.id
    if cfg is None:
        s.add(db.Config(chave="pcs_estado", valor=json.dumps(novo, ensure_ascii=False)))
    else:
        cfg.valor = json.dumps(novo, ensure_ascii=False)
    return n


def _br_iso(d) -> str:
    try:
        return dt.date.fromisoformat(str(d)[:10]).strftime("%d/%m/%Y")
    except Exception:
        return str(d or "—")


def historico_pc(s, codigo: str, numero: str) -> list[dict]:
    """Linha do tempo de um PC desta conta: eventos das cargas + ajustes feitos no portal."""
    num = str(numero).split("/")[0]
    out = [dict(quando=e.quando.isoformat(timespec="minutes"), data_base=e.data_base.isoformat() if e.data_base else None,
                evento=e.evento, de=e.de, para=e.para, detalhe=e.detalhe or "", quem="carga SAP")
           for e in s.scalars(select(db.PCEvento).where(db.PCEvento.conta == codigo, db.PCEvento.numero == num).order_by(db.PCEvento.id))]
    nomes = {u.id: u.nome for u in s.scalars(select(db.Usuario))}
    for a in s.scalars(select(db.AjustePC).where(db.AjustePC.codigo.in_([codigo, codigo.split("@")[0]]),
                                                (db.AjustePC.numero == num) | db.AjustePC.numero.like(f"{num}/%"))):
        out.append(dict(quando=a.atualizado_em.isoformat(timespec="minutes") if a.atualizado_em else None, data_base=None,
                        evento="AJUSTE NO PORTAL", de="", para=(_br_iso(a.data) if a.data else "") + (f" · {a.quantidade:g}" if a.quantidade is not None else ""),
                        detalhe=a.observacao or "", quem=nomes.get(a.atualizado_por, "")))
    return sorted(out, key=lambda x: x["quando"] or "")


def data_urgente(ctx) -> dt.date:
    """Entrega do que já está atrasado: hoje (ou a data da carga, se for mais nova) + N dias úteis."""
    return soma_dias_uteis(max(ctx.d_hoje, dt.date.today()), int(ctx.p["dias_uteis_urgente"]))


def plano_entregas(ctx, conta: str, total: float, sug: float, lote: float, minimo: float, ja_pedido: float,
                   urgente_data: dt.date, lead_time: int) -> tuple[list[dict], dict, dict]:
    """WEB45 (decisão do Guilherme, 08/12): a compra chega `folga` dias corridos antes da data em que o insumo precisa
    estar na fábrica, juntando o que se precisa na mesma semana numa entrega só, em embalagens fechadas. A fila do motor
    vale (pedido com prioridade consome antes): o que precisa estar em casa numa data é o MAIOR consumo acumulado da
    fila entre as linhas que precisam até aquela data. O mínimo do pedido vai na 1ª entrega — se ele já cobre tudo, é
    uma entrega só. Devolve (entregas, por_mes, cobre = mês da necessidade -> data da entrega que o cobre)."""
    folga = int(ctx.p.get("folga_entrega_dias") or 7)
    janela = max(1, int(ctx.p.get("janela_entrega_dias") or 7))
    antigo = int(ctx.p["dias_op_antiga"])
    hoje = ctx.d_hoje
    # A fila do motor (prioridade primeiro, depois a data): o que precisa estar em casa numa data é o MAIOR consumo
    # acumulado da fila entre as linhas que precisam até ela, menos o estoque e TODOS os PCs em aberto (PC que chega
    # depois da necessidade = "antecipar", igual ao motor e às Ações de compra; o aviso da linha mostra quando isso é
    # arriscado). Não usa a compra por linha do motor: ela não fecha com o total quando um PC cobre só parte (WEB45).
    disp = float((ctx.ins.get(conta) or {}).get("disponivel") or 0.0)
    pcs_tot = sum(float(p.get("quantidade") or 0.0) for p in pcs_da_conta(ctx, conta))
    acum, pts = 0.0, []
    for l in fila_insumo(ctx, conta):
        if not l["precisa_ate"]:
            continue
        d = dt.date.fromisoformat(l["precisa_ate"])
        if (hoje - d).days > antigo:          # pedido muito antigo: fora da compra até alguém confirmar (a verificar)
            continue
        acum += l["consumo"]
        pts.append((d, acum))
    pts.sort(key=lambda x: x[0])
    curva, mx, mx_acum = [], 0.0, 0.0         # (data, compra acumulada que precisa estar em casa)
    for d, a in pts:
        mx_acum = max(mx_acum, a)
        nec = min(total, max(0.0, mx_acum - disp - pcs_tot))
        if nec > mx + 1e-9:
            mx = nec
            curva.append((d, max(0.0, mx - ja_pedido)))
    if total - ja_pedido > (curva[-1][1] if curva else 0.0) + 1e-9:     # o que o plano do mês pede a mais fica na última necessidade
        if curva:
            curva[-1] = (curva[-1][0], total - ja_pedido)
        elif pts:
            curva = [(pts[-1][0], total - ja_pedido)]
    grupos: dict = {}
    for d, a in curva:
        if a <= 1e-9:
            continue
        if d < hoje:
            k = ("ATRASADO",)
        else:
            k = ("S", (d - hoje).days // janela) if janela != 7 else ("S",) + tuple(d.isocalendar()[:2])
        g = grupos.setdefault(k, dict(primeira=d, alvo=0.0, mes="ATRASADO" if k[0] == "ATRASADO" else d.isoformat()[:7]))
        g["alvo"] = max(g["alvo"], a)
    entregas, entregue, cobre = [], 0.0, {}
    for k, g in grupos.items():
        alvo = g["alvo"]
        if lote and lote > 0:
            alvo = math.ceil(alvo / lote - 1e-9) * lote
        if not entregas and minimo and alvo < minimo:
            alvo = minimo
        q = round(alvo - entregue, 6)
        if q <= 1e-9:
            if entregas:
                cobre.setdefault(g["mes"], entregas[-1]["data"])     # coberto pela entrega anterior (embalagem/mínimo)
            continue
        if entregas and lote and q < lote - 1e-9:
            # WEB47 (decisão do Guilherme, 08/12): entrega menor que uma embalagem não vira entrega — vai junto na anterior
            entregas[-1]["quantidade"] = round(entregas[-1]["quantidade"] + q, 6)
            cobre.setdefault(g["mes"], entregas[-1]["data"])
            entregue = alvo
            continue
        if k[0] == "ATRASADO":
            data, urg = urgente_data, True
        else:
            data = dia_util_antes(g["primeira"] - dt.timedelta(days=folga))
            urg = data < urgente_data
            if urg:
                data = urgente_data
        entregas.append(dict(mes=g["mes"], data=data.isoformat(), quantidade=q, precisa_ate=g["primeira"].isoformat(), urgente=urg,
                             abaixo_lead_time=bool(lead_time and data < hoje + dt.timedelta(days=lead_time))))
        cobre.setdefault(g["mes"], data.isoformat())
        entregue = alvo
    if entregas and sug - ja_pedido - entregue > 1e-6:          # arredondamento do pedido inteiro (mínimo/embalagem) vai na 1ª
        entregas[0]["quantidade"] = round(entregas[0]["quantidade"] + sug - ja_pedido - entregue, 6)
    juntas: dict = {}
    ult = None
    for e in entregas:
        # WEB45: entrega a menos de uma janela da anterior (ex.: a urgente em 15/12 e a da semana em 16/12) vai junto na anterior
        if ult is not None and (dt.date.fromisoformat(e["data"]) - dt.date.fromisoformat(ult)).days < janela:
            cobre = {m: (ult if v == e["data"] else v) for m, v in cobre.items()}
            e = dict(e, data=ult)
        ult = e["data"]
        j = juntas.get(e["data"])
        if j is None:
            juntas[e["data"]] = dict(e, meses=[e["mes"]])
        else:
            j["quantidade"] = round(j["quantidade"] + e["quantidade"], 6)
            j["meses"].append(e["mes"])
            j["precisa_ate"] = min(j["precisa_ate"], e["precisa_ate"])
            j["urgente"] = j["urgente"] or e["urgente"]
    por_mes: dict = defaultdict(float)
    out = []
    for e in juntas.values():
        ms = list(dict.fromkeys(e.pop("meses")))
        por_mes[ms[0]] += e["quantidade"]
        e["mes"] = " + ".join(rot_mes(m) for m in ms)
        out.append(e)
    return out, {k: round(v, 6) for k, v in por_mes.items()}, cobre


def na_frente_da_fila(ctx, conta: str) -> dict:
    """mês -> pedidos de OUTROS meses que entram na compra daquele mês por estarem na frente na fila do insumo
    (prioridade do PCP/gestor ou ordem do insumo). Quantidade = a compra (ae) daquela linha."""
    hoje = ctx.d_hoje
    linhas = [l for l in fila_insumo(ctx, conta) if l["precisa_ate"]]
    def mes(l):
        d = dt.date.fromisoformat(l["precisa_ate"])
        return "ATRASADO" if d < hoje else l["precisa_ate"][:7]
    ultimo = {}
    for i, l in enumerate(linhas):
        ultimo[mes(l)] = i
    feitos, out = set(), defaultdict(list)
    for m in sorted(ultimo, key=lambda m: ("0" if m == "ATRASADO" else m)):
        for i, l in enumerate(linhas[:ultimo[m] + 1]):
            if i in feitos:
                continue
            feitos.add(i)
            if mes(l) != m and l["comprar"] > 1e-9:
                pq = (f"prioridade {_q(l['prioridade'])}" if l["prioridade"] not in (None, "", 0) else (l["motivo_posicao"] or "ordem do insumo"))
                out[m].append(dict(pedido=l["pedido"], pa=l["pa"], precisa_ate=l["precisa_ate"], quantidade=round(l["comprar"], 6), por_que=pq))
    return out


def deposito_recebimento(conta: str) -> str:
    """Regra do SAP da Lipson (05/12/2026): filial A = Matriz, B = Filial; PC recebe no -01 (full / Lipson) ou -31
    (industrialização) do DONO do estoque. Ex.: MP@LB-03 → LB-01; EM@B1110-03 → B1110-01; MP@B1111-33 → B1111-31. Nunca o 99."""
    dep = conta.split("@", 1)[1] if "@" in conta else ""
    if "-" not in dep:
        return ""
    base, suf = dep.rsplit("-", 1)
    return f"{base}-{'31' if suf[:1] in ('3', '4') else '01'}"


def filial_de(conta: str) -> str:
    dep = conta.split("@", 1)[1] if "@" in conta else ""
    if dep[:1] == "L":
        return dep[1:2] if dep[1:2] in ("A", "B") else ""
    return dep[:1] if dep[:1] in ("A", "B") else ""


def eh_industrializacao(conta: str, dono: str) -> bool:
    dep = conta.split("@", 1)[1] if "@" in conta else ""
    return bool(dono) and dono != LIPSON and dep.rsplit("-", 1)[-1][:1] in ("3", "4")


def params(s) -> dict:
    p = dict(PARAM_PADRAO, **(db.ler_config(s, "compras_param", {}) or {}))
    if not p.get("_web44") and [str(x).upper() for x in (p.get("fora_prefixos") or [])] == ["EM"]:
        p["fora_prefixos"] = []          # WEB44 (decisão de 05/12): embalagem da Lipson entra na sugestão
    p["_web44"] = True
    return p


def regras(s) -> list[dict]:
    r = db.ler_config(s, "compras_regras", None)
    return REGRAS_PADRAO if r is None else r


def _pode(u):
    if u.perfil not in VE:
        raise HTTPException(403, "Portal de Compras: Comprador, Planejador, PCP, Gestor e Administrador.")


class Ctx:
    """Tudo o que as telas do Portal de Compras usam, montado uma vez por chamada."""

    def __init__(self, u, s):
        self.u, self.s = u, s
        self.g, self.out, self.e = carga_global(s)
        if self.g is None:
            return
        self.hoje = self.out["hoje"]
        self.d_hoje = dt.date.fromisoformat(self.hoje)
        try:
            self.cd = cdd.dados(self.g)
        except Exception:                                # noqa: BLE001
            self.cd = cdd._ler(b"")
        try:
            self.cg = cd.dados(self.g)
        except Exception:                                # noqa: BLE001
            self.cg = dict(compra={}, pedidos=[], clientes=[], itens={})
        self.p = params(s)
        FERIADOS_EXTRAS.clear()
        for x in self.p.get("feriados") or []:
            try:
                FERIADOS_EXTRAS.add(dt.date.fromisoformat(str(x)[:10]))
            except ValueError:
                pass
        self.nomes = {c.nome for c in clientes_permitidos(u, s)}
        # WEB44: no Portal de Compras o planejador só vê e compra a carteira dele, mesmo com acesso geral
        if u.perfil == "PLANEJADOR":
            self.nomes = {c.nome for c in (u.clientes or []) if c.ativo}
        self.grupo_de = {c.nome: (c.grupo_economico or "") for c in s.scalars(select(db.Cliente))}
        self.todos = u.perfil in ("ADMIN", "GESTOR", "PCP", "COMPRADOR")
        self.ins = {i["codigo"]: i for i in self.out["insumos"] if not i.get("ignorado")}
        self.po_de = {(p["pedido"], str(p["linha"])): p.get("po") or "" for p in self.cg.get("pedidos") or []}

    # quem vê / quem compra
    def ve(self, dono: str) -> bool:
        if self.todos:
            return True
        return dono in self.nomes and dono != LIPSON

    def compra(self, dono: str) -> tuple[bool, str]:
        p = self.u.perfil
        if p not in COMPRA:
            return False, "Seu perfil só consulta o Portal de Compras."
        if p == "ADMIN":
            return True, ""
        if p == "COMPRADOR":
            if dono != LIPSON:
                return False, "Estoque do cliente: quem pede é o planejador do cliente."
            # WEB52: a Lipson é comprada pelo "Comprador" do parceiro de negócio da Lipson no SAP (sem ele na carga: qualquer comprador)
            cl = db.ler_config(self.s, "comprador_lipson") or {}
            if cl.get("usuario_id") and cl["usuario_id"] != self.u.id:
                return False, f"Lipson: quem compra é o comprador cadastrado no SAP ({cl.get('usuario') or cl.get('nome')})."
            return True, ""
        if dono == LIPSON:
            return False, "Lipson: quem compra é o comprador cadastrado no SAP."
        return (True, "") if dono in self.nomes else (False, "Cliente que não está na sua carteira.")

    def demanda(self) -> dict:
        """conta -> linhas da carteira que consomem o insumo (quem gera a compra), com o mês em que o insumo precisa estar na fábrica."""
        if hasattr(self, "_dem"):
            return self._dem
        dem = defaultdict(list)
        li = (self.e or {}).get("linhas_info") or {}
        for p in self.out["painel"]:
            if p.get("situacao") in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
                continue
            info = li.get(str(p["ordem_pa"])) or {}
            ate = p.get("insumos_ate")
            for x in p.get("insumos") or []:
                nec = max(0.0, (x.get("saldo_antes") or 0) - (x.get("saldo_apos") or 0))
                if nec <= 1e-9:
                    continue
                ped_lip = str(p.get("ped_lipson") or info.get("ped_lipson") or "")
                dem[x["codigo"]].append(dict(
                    cliente=p.get("cliente") or "", pedido=(p.get("pedido_cliente") or "").split(" · ")[-1], pedido_lipson=ped_lip,
                    po=self.po_de.get((ped_lip, str(p.get("linha_ped") or info.get("linha_ped") or ""))) or "",
                    pa=p["pa"], produto=re.sub(r"^\[[^\]]*\] ", "", p.get("produto") or ""), data_pedido=p.get("data_pedido") or info.get("data_pedido"),
                    entrega=p.get("entrega_considerada"), precisa_ate=ate, quantidade=round(nec, 6), falta=round(x.get("falta") or 0, 6),
                    ops=", ".join(p.get("ops") or []), situacao=p.get("situacao_tela") or p.get("situacao") or "", valor=p.get("valor") or 0.0,
                    mes=("ATRASADO" if ate and ate < self.hoje else (ate or "")[:7] or "sem data"), ordem=p["ordem_pa"],
                    antiga=bool(ate and (self.d_hoje - dt.date.fromisoformat(ate)).days > int(self.p["dias_op_antiga"]))))
        for c in dem:
            dem[c].sort(key=lambda l: (l["precisa_ate"] or "9999", l["ordem"]))
        self._dem = dem
        return dem

    def grupo(self, dono: str) -> str:
        return cs_.LIPSON if dono == LIPSON else (self.grupo_de.get(dono) or "")

    def fornecedor_nome(self, cod: str) -> str:
        return ((self.cd.get("fornecedores") or {}).get(cod) or {}).get("nome") or cod


# ------------------------------------------------------------------ escolha do fornecedor
def _cod_por_nome(cdados: dict, nome: str, item: str = "", hist: list | None = None) -> str:
    """Código do fornecedor pelo nome (ou código) escrito na regra. Quando o nome serve para mais de um cadastro (ex.:
    "BASF" e "BASF SA"), prefere o que já vendeu o item, depois o homologado para o item, depois o nome exato."""
    n = _norm(nome)
    if not n:
        return ""
    f = cdados.get("fornecedores") or {}
    if nome in f:
        return nome
    cands = sorted(c for c, x in f.items() if n == _norm(x["nome"]) or n in _norm(x["nome"]))
    if len(cands) <= 1:
        return cands[0] if cands else ""
    for h in hist or []:
        if h.get("cod_fornecedor") in cands:
            return h["cod_fornecedor"]
    homolog = {k.split("|")[0] for k, v in (cdados.get("homologada") or {}).items() if item and item in v}
    hc = [c for c in cands if c in homolog]
    if hc:
        return hc[0]
    ex = [c for c in cands if _norm(f[c]["nome"]) == n]
    return (ex or cands)[0]


def _bate(regra: dict, item: str, desc: str, atual_nome: str) -> bool:
    if not regra.get("ativo", True):
        return False
    if regra.get("itens") and item not in regra["itens"]:
        return False
    if regra.get("descricao"):
        ds = _norm(desc)
        if not any(_norm(p) and _norm(p) in ds for p in str(regra["descricao"]).split("|")):
            return False
    if regra.get("fornecedor_atual") and _norm(regra["fornecedor_atual"]) not in _norm(atual_nome):
        return False
    if regra.get("fornecedor_atual_nao") and atual_nome and _norm(regra["fornecedor_atual_nao"]) in _norm(atual_nome):
        return False
    return bool(regra.get("itens") or regra.get("descricao") or regra.get("fornecedor_atual"))


def escolhe_fornecedor(ctx: Ctx, conta: str, desc: str, dono: str, regras_: list[dict]) -> dict:
    """Ordem (rotina do Guilherme): 1) regra SEMPRE da tela de regras; 2) industrialização → o cadastro do cliente como
    fornecedor; 3) item sempre comprado do mesmo fornecedor; 4) última compra (empate na data → menor preço);
    5) fornecedor padrão do cadastro do item. Regra PODE só acrescenta alternativa."""
    item = conta.split("@")[0]
    cdados = ctx.cd
    # WEB52: contrato vigente do item (tela Contratos de fornecedor) vem antes das regras da tela
    if not hasattr(ctx, "_regras_contrato"):
        from . import contratos
        ctx._regras_contrato = contratos.regras(ctx.s, ctx.hoje)
    regras_ = list(ctx._regras_contrato) + list(regras_ or [])
    hist = cdd.historico_item(cdados, item)
    for h in hist:
        if not h.get("cod_fornecedor") or len(h["cod_fornecedor"]) <= 1:
            h["cod_fornecedor"] = _cod_por_nome(cdados, h.get("fornecedor"), item) or h.get("fornecedor") or ""
    pont = cdd.pontualidade(cdados)
    cands: dict = {}

    def add(cod, origem):
        if not cod:
            return None
        c = cands.get(cod)
        if c is None:
            hs = [h for h in hist if h["cod_fornecedor"] == cod]
            pr = next((h["preco"] for h in hs if h.get("preco")), None)
            f = (cdados.get("fornecedores") or {}).get(cod) or {}
            lic = cdd.checa_licenca(cdados, item, cod, ctx.hoje)
            c = cands[cod] = dict(cod=cod, nome=f.get("nome") or (hs[0]["fornecedor"] if hs else cod), compras=len(hs),
                                  ultima=hs[0]["data"] if hs else None, preco=pr, email=f.get("email") or "", ativo=f.get("ativo", True),
                                  licenca=lic, pontualidade=pont.get(cod) or pont.get(f.get("nome") or ""), origem=[])
        if origem not in c["origem"]:
            c["origem"].append(origem)
        return c

    for h in hist:
        add(h["cod_fornecedor"], "histórico de compras")
    it = (cdados.get("itens") or {}).get(item) or {}
    if it.get("forn_padrao"):
        add(it["forn_padrao"], "fornecedor padrão do cadastro do item")
    atual_nome = hist[0]["fornecedor"] if hist else (cands.get(it.get("forn_padrao") or "") or {}).get("nome", "")
    escolhido, motivo = None, ""
    for r in regras_:
        if not _bate(r, item, desc, atual_nome):
            continue
        cod = _cod_por_nome(cdados, r.get("fornecedor") or "", item, hist)
        if not cod:
            continue
        c = add(cod, f"regra: {r.get('nome')}")
        if r.get("tipo") == "SEMPRE" and escolhido is None:
            escolhido, motivo = c, f"Regra \"{r.get('nome')}\"" + (f" — {r['observacao']}" if r.get("observacao") else "")
    if escolhido is None and eh_industrializacao(conta, dono):
        g = ctx.grupo_de.get(dono, "")
        cs_ = sorted(c for c, f in (cdados.get("fornecedores") or {}).items() if g and f.get("grupo") == g)
        if cs_:
            escolhido, motivo = add(cs_[0], "cliente cadastrado como fornecedor"), "Industrialização: PC de envio para o cadastro do cliente como fornecedor"
    if escolhido is None and hist:
        dist = {h["cod_fornecedor"] for h in hist if h["cod_fornecedor"]}
        if len(dist) == 1:
            escolhido, motivo = cands[next(iter(dist))], ("Único fornecedor no histórico (1 compra)" if len(hist) == 1 else f"Único fornecedor no histórico ({len(hist)} compras)")
        else:
            ult = hist[0].get("data")
            empate = [cands[h["cod_fornecedor"]] for h in hist if h.get("data") == ult and h["cod_fornecedor"] in cands]
            empate = list({c["cod"]: c for c in empate}.values())
            if len(empate) > 1:
                escolhido = min(empate, key=lambda c: c["preco"] if c["preco"] else 1e18)
                motivo = f"Última compra ({_br(ult)}) — empate entre {len(empate)} fornecedores, escolhido o de menor preço"
            else:
                escolhido, motivo = cands[hist[0]["cod_fornecedor"]], f"Última compra do grupo Lipson ({_br(ult)})"
    if escolhido is None and it.get("forn_padrao"):
        escolhido, motivo = cands.get(it["forn_padrao"]), "Fornecedor padrão do cadastro do item (sem compra anterior)"
    preco = escolhido["preco"] if escolhido else None
    preco_origem = "último preço deste fornecedor" if preco else ""
    if escolhido and not preco:
        outro = next((h for h in hist if h.get("preco")), None)
        if outro:
            preco, preco_origem = outro["preco"], f"último preço do item (fornecedor {outro.get('fornecedor')}) — confirmar"
    lista = sorted(cands.values(), key=lambda c: (c is not escolhido, -(1 if c["ultima"] else 0), c["ultima"] or ""), reverse=False)
    return dict(escolhido=escolhido, motivo=motivo, preco=preco, preco_origem=preco_origem, candidatos=lista, historico=hist[:15])


# ------------------------------------------------------------------ sugestões
def _neg_json(n: dict | None) -> dict | None:
    if not n:
        return None
    k = ("chave", "tabela", "code", "linha", "item", "cod_forn", "nome_forn", "ref_forn", "desc_forn", "fabricante", "moeda", "preco", "emb", "minimo",
         "um_compra", "um_estoque", "fator", "lt", "lt_teo", "cond", "frete", "contato", "validade", "tipo_taxa", "erros", "avisos", "bloqueada",
         "bloqueada_licenca", "calc", "rank", "origem", "ref_cliente")
    x = {a: n.get(a) for a in k}
    lic = n.get("licenca") or {}
    x["licenca"] = lic.get("texto") if lic.get("exige") else ""
    x["tipo_taxa_txt"] = ci.NOME_TAXA.get(str(n.get("tipo_taxa") or "").strip(), "")
    return x


def _ja_pedido(s, ctx) -> dict:
    """conta -> pedido do portal que a carga atual ainda NÃO traz: rascunho feito desde a data-base da carga, ou PC gravado
    no SAP cujo número não está entre os PCs em aberto da carga (a próxima carga traz e a sugestão já conta com ele).
    WEB45: dois pedidos do portal para o mesmo insumo SOMAM; e o pedido mais antigo que a carga que não está nos PCs em
    aberto (cancelado, recebido ou rascunho que não virou PC) não conta mais — vai em 'sumiu' para a linha avisar."""
    out, sumiu = {}, {}
    base = ctx.g.data_base if ctx.g is not None and ctx.g.data_base else None
    na_carga = {str(p["numero"]).split("/")[0] for p in ctx.out["pedidos"]["todos"]} if ctx.g is not None else set()
    for pdc in s.scalars(select(db.PedidoCompraPortal).where(db.PedidoCompraPortal.situacao.in_(("RASCUNHO", "GRAVADO NO SAP")))
                         .order_by(db.PedidoCompraPortal.id)):
        if pdc.situacao == "GRAVADO NO SAP" and pdc.numero_sap and pdc.numero_sap in na_carga:
            continue
        antigo = base is not None and pdc.criado_em.date() < base
        for l in (json.loads(pdc.dados or "{}").get("linhas") or []):
            if l.get("status") not in ("gravada", "rascunho"):
                continue
            if antigo:
                if (base - pdc.criado_em.date()).days <= 30:
                    sumiu.setdefault(l["conta"], []).append(dict(id=pdc.id, numero=pdc.numero_sap, situacao=pdc.situacao,
                                                                  quando=pdc.criado_em.isoformat(timespec="minutes"), quantidade=l.get("quantidade")))
                continue
            q = float(l.get("quantidade") or 0.0)
            x = out.get(l["conta"])
            if x is None:
                out[l["conta"]] = dict(id=pdc.id, numero=pdc.numero_sap, situacao=pdc.situacao, quando=pdc.criado_em.isoformat(timespec="minutes"),
                                       quantidade=q, pedidos=1)
            else:
                x.update(quantidade=round(x["quantidade"] + q, 6), pedidos=x["pedidos"] + 1, id=pdc.id,
                         numero=", ".join(v for v in (x["numero"], pdc.numero_sap) if v), quando=pdc.criado_em.isoformat(timespec="minutes"))
    out["_sumiu"] = sumiu
    return out


def montar_sugestoes(ctx: Ctx, s) -> list[dict]:
    from .rotas_lipson import _decisoes
    dem = ctx.demanda()
    regras_ = regras(s)
    lote = ctx.cg.get("compra") or {}
    n_urg = int(ctx.p["dias_uteis_urgente"])
    urgente_data = data_urgente(ctx)   # carga antiga: nunca antes de hoje + 5 dias úteis
    no_carr = {c.conta: c.usuario_id for c in s.scalars(select(db.CompraCarrinho))}
    meu_carr = {c.conta for c in s.scalars(select(db.CompraCarrinho).where(db.CompraCarrinho.usuario_id == ctx.u.id))}
    pedidos_portal = _ja_pedido(s, ctx)
    sumiu_portal = pedidos_portal.pop("_sumiu", {})
    decs = _decisoes(s)
    fora_pref = [str(x).upper() for x in (ctx.p.get("fora_prefixos") or [])]
    rows = []
    for c, i in ctx.ins.items():
        dono = i.get("dono") or ""
        if not ctx.ve(dono) or c.upper().startswith("SEM ESTRUTURA"):
            continue
        passos = [p for p in ((i.get("plano") or {}).get("passos") or []) if p.get("comprar")]
        if not passos:
            continue
        item = c.split("@")[0]
        lt = int(i.get("lead_time") or 0)
        linhas = dem.get(c, [])
        antigas = [l for l in linhas if l["antiga"] and l["falta"] > 1e-9]
        verificar = round(sum(l["falta"] for l in antigas), 6)
        meses, entregas = {}, []
        total = 0.0
        for p in passos:
            m = "ATRASADO" if p["vencido"] else p["mes"]
            q = float(p["comprar"]["quantidade"])
            if m == "ATRASADO":
                q = max(0.0, q - verificar)
            nec_mes = sum(l["quantidade"] for l in linhas if l["mes"] == m)
            meses[m] = dict(comprar=round(q, 6), necessidade=round(nec_mes, 6), ate=p["ate"], pedir_ate=p["comprar"].get("pedir_ate"),
                            urgente=bool(p["comprar"].get("urgente")),
                            # a fila do motor (prioridade/programação) põe pedidos de OUTROS meses na frente: a compra do mês inclui o consumo deles
                            na_frente=round(max(0.0, q - nec_mes), 6) if q - nec_mes > 1e-6 else 0.0)
            if q <= 1e-9:
                continue
            total += q
            if m == "ATRASADO":
                dta = urgente_data
            else:
                pd_ = dia_util(dt.date(int(m[:4]), int(m[5:7]), 1))
                dta = max(pd_, urgente_data)
            entregas.append(dict(mes=m, data=dta.isoformat(), quantidade=round(q, 6), precisa_ate=p["ate"],
                                 abaixo_lead_time=bool(lt and dta < ctx.d_hoje + dt.timedelta(days=lt))))
        if total <= 1e-9 and verificar <= 1e-9:
            continue
        # WEB45: pedido do portal que a carga ainda não traz — desconta da necessidade; só some da lista se cobrir tudo
        pp = pedidos_portal.get(c)
        ja_pp = 0.0
        if pp:
            q_pp = float(pp.get("quantidade") or 0.0)
            if total - q_pp > max(1e-6, total * 1e-6):
                ja_pp, total = q_pp, round(total - q_pp, 6)
                pp = dict(pp, parcial=True, falta=total)
        nf = na_frente_da_fila(ctx, c)
        for m_, x_ in meses.items():
            lst = nf.get(m_, [])
            x_["na_frente"] = round(sum(y["quantidade"] for y in lst), 6)
            x_["na_frente_pedidos"] = lst
        desc = re.sub(r" \[estoque [^\]]*\]$", "", i.get("descricao") or "")
        ind = eh_industrializacao(c, dono)
        f = escolhe_fornecedor(ctx, c, desc, dono, regras_)
        esc = f["escolhido"]
        grupo = ctx.grupo(dono)
        intel, regra_sem_rfa = None, ""
        if ctx.cd.get("tem_rfa") and not ind:
            # WEB44: negociação do RFA (cliente: cadastro mais antigo ativo do grupo; Lipson: Regra de Preço do item)
            ng = ci.negociacoes(ctx.cd, item, dono, grupo, ctx.hoje, i.get("um") or "")
            pref = esc["cod"] if (esc and str(f.get("motivo") or "").startswith("Regra")) else ""
            ec = ci.escolher(ctx.cd, ng["negs"], total, ctx.hoje, licenca=lambda cod, _it=item: cdd.checa_licenca(ctx.cd, _it, cod, ctx.hoje), preferido=pref, um=i.get("um") or "")
            consumo = ci.consumo_medio(ctx.cd, item, grupo, ctx.hoje)
            nego = ec["escolhida"]
            regra_sem_rfa = (f"{f['motivo']} — mas o RFA não tem negociação de {esc['nome']} para este item: sugerida a negociação do RFA "
                             f"(cadastre a negociação no RFA ou desative a regra)") if (pref and nego is not None and nego["cod_forn"] != pref) else ""
            cen = ci.cenario_mais_meses(ctx.cd, ng["negs"], nego, total, consumo, 0.0, ctx.hoje, ctx.p) if nego else None
            intel = dict(origem=ng["origem"], rfa=ng["rfa"], sem_rfa=ng["sem_rfa"], motivo=ec["motivo"], validas=ec["validas"], consumo=consumo,
                         cenario_mais=cen, negociacoes=[_neg_json(n) for n in ng["negs"]], escolhida=_neg_json(nego) if nego else None)
            mb = ec.get("mais_barata")
            if mb and nego:
                cm = float(consumo.get("media_6") or 0.0)
                mb = dict(mb, meses_consumo=round(mb["sobra"] / cm, 1) if cm > 0 else None,
                          meses_consumo_a_mais=round(mb["sobra_a_mais"] / cm, 1) if cm > 0 else None)
                intel["mais_barata"] = mb
            if nego:
                cad = (ctx.cd.get("fornecedores") or {}).get(nego["cod_forn"]) or {}
                hs = [h for h in f["historico"] if h.get("cod_fornecedor") == nego["cod_forn"]]
                esc = dict(cod=nego["cod_forn"], nome=nego.get("nome_forn") or cad.get("nome") or nego["cod_forn"], email=cad.get("email") or nego.get("contato") or "",
                           ativo=cad.get("ativo", True), compras=len(hs), ultima=hs[0]["data"] if hs else None, preco=nego["calc"]["preco_est_moeda"],
                           licenca=nego.get("licenca") or cdd.checa_licenca(ctx.cd, item, nego["cod_forn"], ctx.hoje),
                           pontualidade=cdd.pontualidade(ctx.cd).get(nego["cod_forn"]))
                mot_ = f["motivo"] if (pref and nego["cod_forn"] == pref) else ec["motivo"]
                f = dict(f, escolhido=esc, motivo=f"{mot_} — {ng['origem']}", preco=nego["calc"]["preco_est_moeda"],
                         preco_origem=f"RFA: {_q(nego['preco'])} {nego['calc']['moeda']} por {nego.get('um_compra') or 'unidade de compra'}")
            else:
                esc = None
        if total <= 1e-9:                      # só pedido antigo a verificar: não sugere comprar (nem o mínimo da negociação)
            sug, regra_txt = 0.0, ""
        elif intel and intel["escolhida"]:
            cc = intel["escolhida"]["calc"]
            sug, regra_txt = cc["q_est"], cc["regra"]
        else:
            sug, regra_txt = cd.arredonda_compra(total, lote.get(item))
        sobra = round(sug - total, 6) if total > 1e-9 else 0.0
        neg_ = (intel or {}).get("escolhida")
        if neg_ and (neg_.get("emb") or 0) > 0 and (neg_.get("fator") or 0) > 0:
            lote_ = float(neg_["emb"]) * float(neg_["fator"])
            minimo_ = float(neg_.get("minimo") or 0.0) * float(neg_["fator"])
        else:
            lote_ = float((lote.get(item) or {}).get("multiplo") or 0.0)
            minimo_ = float((lote.get(item) or {}).get("lote_minimo") or 0.0)
        lt_ent = lt
        if neg_ and (neg_.get("lt") or neg_.get("lt_teo")):
            lt_ent = int(neg_.get("lt") or neg_.get("lt_teo"))      # WEB45: o prazo da negociação escolhida vale para a entrega
        if total > 1e-9:
            entregas, por_mes, cobre_mes = plano_entregas(ctx, c, total + ja_pp, sug + ja_pp, lote_, minimo_, ja_pp, urgente_data, lt_ent)
        else:
            entregas, por_mes, cobre_mes = [], {}, {}
        lic = esc["licenca"] if esc else cdd.checa_licenca(ctx.cd, item, "", ctx.hoje)
        revisar = []
        bloqueio_rfa = ""
        if intel is not None and intel["escolhida"] is not None and regra_sem_rfa:
            revisar.append(regra_sem_rfa)
        if intel is not None and intel["escolhida"] is None:
            bloqueio_rfa = intel["sem_rfa"] or intel["motivo"]
        # WEB52: contrato EXCLUSIVO vigente — a compra só pode sair do fornecedor do contrato
        if not hasattr(ctx, "_exclusivo"):
            from . import contratos as _ctr
            _h = ctx.hoje if isinstance(ctx.hoje, dt.date) else dt.date.fromisoformat(str(ctx.hoje)[:10])
            ctx._exclusivo = {x.item: c for c in _ctr.vigentes(ctx.s, _h) if c.exclusivo for x in c.itens}
        ctr_ = ctx._exclusivo.get(item)
        if ctr_ is not None and not bloqueio_rfa:
            cod_sug = (intel["escolhida"] or {}).get("cod_forn") if intel is not None and intel.get("escolhida") else (esc or {}).get("cod")
            if cod_sug and cod_sug != ctr_.cod_fornecedor:
                bloqueio_rfa = (f"contrato EXCLUSIVO com {ctr_.nome_fornecedor or ctr_.cod_fornecedor} (contrato {ctr_.numero}, até "
                                f"{ctr_.fim.strftime('%d/%m/%Y')}), mas a negociação sugerida é de outro fornecedor: cadastre a negociação do "
                                "fornecedor do contrato no RFA")
        if bloqueio_rfa:
            pass
        elif not esc:
            revisar.append("sem fornecedor (nenhuma compra anterior e sem fornecedor padrão no cadastro)")
        elif not esc.get("ativo", True):
            revisar.append("fornecedor inativo no SAP")
        avisos_ = []
        for sp in sumiu_portal.get(c, [])[-2:]:
            avisos_.append(f"o pedido do portal {'PC ' + sp['numero'] if sp['numero'] else 'rascunho nº ' + str(sp['id'])} de {_br(sp['quando'][:10])} "
                           f"({_q(sp['quantidade'] or 0)} {i.get('um') or ''}) não está nos pedidos de compra em aberto desta carga — "
                           f"{'foi recebido ou cancelado no SAP' if sp['numero'] else 'o rascunho não virou PC no SAP'}: confira antes de comprar de novo")
        lt_cad = ((ctx.e or {}).get("lead_time") or {}).get(c)
        if neg_ and lt_cad and (neg_.get("lt") or neg_.get("lt_teo")) and abs(int(neg_.get("lt") or neg_.get("lt_teo")) - int(lt_cad)) > 7:
            avisos_.append(f"o 'pedir até' usa o prazo do RFA ({int(neg_.get('lt') or neg_.get('lt_teo'))} dias, {neg_.get('nome_forn')}); "
                           f"a aba LEAD TIME do SAP tem {int(lt_cad)} dias para este item — vale acertar um dos dois")
        cons6 = float(((intel or {}).get("consumo") or {}).get("media_6") or 0.0)
        if sobra > 1e-6 and sug > 1e-9 and sobra > 0.2 * sug:
            # WEB45: sobra grande por causa do mínimo/embalagem — risco de perder por validade
            if cons6 > 1e-9 and sobra / cons6 > float(ctx.p.get("meses_max_cobertura") or 6):
                avisos_.append(f"a compra mínima deixa {_q(round(sobra, 3))} {i.get('um') or ''} de sobra (~{_q(round(sobra / cons6, 1))} meses de consumo médio): "
                               f"confira a validade e se outro fornecedor vende menos")
            elif cons6 <= 1e-9 and (intel or {}).get("consumo") is not None:
                avisos_.append(f"a compra mínima deixa {_q(round(sobra, 3))} {i.get('um') or ''} de sobra e o item não teve consumo nos últimos 6 meses: "
                               f"risco de perder por validade")
        # WEB45: a compra conta com antecipar PC que chega bem depois da necessidade? (o motor desconta o PC e manda antecipar)
        lim_ant = int(ctx.p.get("antecipar_aviso_dias") or 15)
        ant_ = defaultdict(lambda: [0.0, None, None])
        for p_ in (i.get("plano") or {}).get("passos") or []:
            for a_ in p_.get("antecipar") or []:
                # base = quando uma compra nova conseguiria chegar (nunca antes da data urgente): antecipar 3 dias não é risco
                if not (a_.get("chegada") and p_.get("ate")):
                    continue
                base_ = max(dt.date.fromisoformat(p_["ate"]), urgente_data).isoformat()
                if (dt.date.fromisoformat(a_["chegada"]) - dt.date.fromisoformat(base_)).days > lim_ant:
                    x_ = ant_[a_["numero"]]
                    x_[0] += float(a_.get("antecipar") or 0.0)
                    x_[1] = a_["chegada"]
                    x_[2] = min(x_[2] or base_, base_)
        for n_, (q_, ch_, ate_) in ant_.items():
            avisos_.append(f"a compra conta com antecipar {_q(round(q_, 3))} {i.get('um') or ''} do PC {n_} (chega {_br(ch_)}) para {_br(ate_)} — "
                           f"{(dt.date.fromisoformat(ch_) - dt.date.fromisoformat(ate_)).days} dias antes (o que já está atrasado conta da 1ª data em que uma compra nova chegaria). Confirme com o fornecedor; se ele não antecipar, "
                           f"compre também essa quantidade (e peça para reduzir o PC)")
        if intel and intel["escolhida"]:
            avisos_ += [f"RFA: {a}" for a in intel["escolhida"]["avisos"]]
            mb = intel.get("mais_barata")
            if mb:
                tm = f" (~{_q(mb['meses_consumo_a_mais'])} meses de consumo)" if mb.get("meses_consumo_a_mais") else ""
                avisos_.append(f"opção mais barata: {mb['nome']} sai R$ {ci._q2(mb['economia'])} a menos, mas sobra {_q(round(mb['sobra_a_mais'], 3))} "
                               f"{i.get('um') or ''} a mais{tm} — confira a validade e o consumo antes de trocar")
            # preço do RFA muito longe do que se pagou (erro de cadastro: preço por milheiro numa negociação por unidade, moeda…)
            ult = next((h for h in f["historico"] if h.get("preco")), None)
            pe = (intel["escolhida"]["calc"] or {}).get("preco_est_brl")
            if ult and pe and ult["preco"] > 0 and not (0.5 <= pe / ult["preco"] <= 1.5):
                avisos_.append(f"preço do RFA (R$ {_q(round(pe, 4))} por {i.get('um') or 'unidade'}) {'acima' if pe > ult['preco'] else 'abaixo'} da última compra "
                               f"(R$ {_q(round(ult['preco'], 4))} em {_br(ult.get('data'))}, {ult.get('fornecedor') or ''}): conferir o RFA antes de comprar")
        if intel is None and not f["preco"]:
            if ind:
                # PC de envio da industrialização: o portal MRP da SPS grava R$ 1,00 (ex.: PC 49214, ENT IND ENCOMENDA, CFOP 2901)
                f["preco"], f["preco_origem"] = 1.0, "PC de envio da industrialização: preço simbólico R$ 1,00 (como o portal MRP da SPS grava)"
            else:
                revisar.append("sem preço (nenhuma compra anterior com preço)")
        if 0 < total < 1:
            revisar.append(f"quantidade menor que 1 {i.get('um') or ''}".strip())
        fora = any(item.upper().startswith(x) for x in fora_pref) and (dono == LIPSON or not ctx.p.get("fora_so_lipson", True))
        if fora:
            revisar.append(f"{item[:2]} da Lipson: fica fora da sugestão automática (regra em Regras de fornecedor)")
        if verificar > 1e-9 and total <= 1e-9:
            revisar.append("só há necessidade de pedidos muito antigos: verificar se a OP / o pedido ainda vale")
        status = "BLOQUEADO" if (bloqueio_rfa or (esc and lic["bloqueia"])) else ("CONFERIR ANTES" if revisar else "PODE COMPRAR")
        pode, porque = ctx.compra(dono)
        if intel and intel["escolhida"]:
            valor = intel["escolhida"]["calc"]["total_moeda"]
            valor_brl = intel["escolhida"]["calc"]["total_brl"]
            moeda = intel["escolhida"]["calc"]["moeda"]
        else:
            valor = round(sug * f["preco"], 2) if f["preco"] else None
            valor_brl, moeda = valor, "R$"
        clientes = sorted({l["cliente"] for l in linhas if l["cliente"]})
        dec = max((v for k, v in decs.items() if k.startswith(f"COMPRAR|{c}|")), key=lambda v: v.get("quando") or "", default=None)
        rows.append(dict(
            codigo=c, item=item, descricao=desc, um=i.get("um") or "", dono=dono, tipo="CLIENTE ENVIAR" if ind else "COMPRAR",
            clientes=clientes, meses=meses, atrasado=round(meses.get("ATRASADO", {}).get("comprar", 0.0), 6),
            verificar=verificar, linhas_antigas=len({l["ordem"] for l in antigas}),
            total=round(total, 6), sugerido=round(sug, 6), regra_lote=regra_txt, sobra=sobra if sobra > 1e-9 else 0.0,
            lote_minimo=(lote.get(item) or {}).get("lote_minimo"), multiplo=(lote.get(item) or {}).get("multiplo"),
            disponivel=i.get("disponivel"), pedidos_abertos=i.get("pedidos_abertos"), necessidade_total=i.get("necessidade_total"),
            lead_time=lt, pedir_ate=min((x["pedir_ate"] for x in meses.values() if x.get("pedir_ate") and x["comprar"] > 1e-9), default=None),
            chega_se_pedir_hoje=(ctx.d_hoje + dt.timedelta(days=lt)).isoformat() if lt else None,
            urgente=bool(meses.get("ATRASADO", {}).get("comprar")) or any(x["urgente"] and x["comprar"] > 1e-9 for x in meses.values()),
            entregas=entregas, deposito_recebimento=deposito_recebimento(c), filial=filial_de(c),
            fornecedor=dict(cod=esc["cod"], nome=esc["nome"], email=esc["email"], motivo=f["motivo"], compras=esc["compras"],
                            pontualidade=esc.get("pontualidade")) if esc else None,
            alternativas=len(f["candidatos"]) - (1 if esc else 0), preco=f["preco"], preco_origem=f["preco_origem"], valor=valor,
            licenca=dict(exige=lic["exige"], texto=lic["texto"], bloqueia=bool(esc and lic["bloqueia"])) if lic["exige"] else None,
            status=status, revisar=revisar, avisos=avisos_, pode_comprar=pode, bloqueio=porque, bloqueio_rfa=bloqueio_rfa,
            moeda=moeda, valor_brl=valor_brl, inteligente=intel, grupo=grupo,
            categoria=("IND" if ind else "LIPSON" if dono == LIPSON else "FULL"),
            compra_conjunta=(dono == LIPSON and len(clientes) > 1), por_mes=por_mes, cobre_mes=cobre_mes, lead_time_entrega=lt_ent,
            # demanda por mês e a ENTREGA sugerida para o mês (em embalagens fechadas; 0 = coberto pela sobra)
            demanda_meses=[dict(mes=rot_mes("ATRASADO" if p_["vencido"] else p_["mes"]), necessidade=p_.get("necessidade") or 0,
                                comprar=por_mes.get("ATRASADO" if p_["vencido"] else p_["mes"], 0.0),
                                entrega=cobre_mes.get("ATRASADO" if p_["vencido"] else p_["mes"])) for p_ in ((i.get("plano") or {}).get("passos") or [])],
            quem_pede="" if pode else ("o comprador" if dono == LIPSON else "o planejador do cliente" if ctx.u.perfil in ("COMPRADOR", "PLANEJADOR") else ""),
            no_carrinho=c in meu_carr, em_outro_carrinho=(c in no_carr and c not in meu_carr),
            pedido_portal=None if (pp and pp.get('parcial')) else pp, ja_pedido_portal=pp if (pp and pp.get('parcial')) else None, decisao=dec,
            n_linhas=len({l["ordem"] for l in linhas}), valor_carteira=round(sum(l["valor"] for l in {l["ordem"]: l for l in linhas}.values()), 2)))
    ordem = {"BLOQUEADO": 1, "PODE COMPRAR": 0, "CONFERIR ANTES": 2}
    rows.sort(key=lambda r: (not r["urgente"], ordem.get(r["status"], 3), r["pedir_ate"] or "9999", r["item"]))
    return rows


def _meses_cols(rows) -> list[str]:
    ms = sorted({m for r in rows for m in r["meses"] if m != "ATRASADO"})
    return (["ATRASADO"] if any("ATRASADO" in r["meses"] for r in rows) else []) + ms


@router.get("/api/portal-compras/sugestoes")
def sugestoes(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        return dict(existe=False)
    rows = montar_sugestoes(ctx, s)
    return dict(existe=True, hoje=ctx.hoje, data_carga=ctx.g.data_base.isoformat() if ctx.g.data_base else None,
                criado_em=ctx.g.criado_em.isoformat(timespec="minutes"), sugestoes=rows, meses=_meses_cols(rows),
                rotulos={m: rot_mes(m) for m in _meses_cols(rows)}, motivos=MOTIVOS, pode_comprar=u.perfil in COMPRA,
                sap=sap_gravar.status_criar(s, "PC"), parametros=ctx.p, tem_rfa=bool(ctx.cd.get("tem_rfa")),
                aviso_rfa=("" if ctx.cd.get("tem_rfa") else "A carga do SAP não trouxe o RFA (consulta v11): a quantidade sai do lote do cadastro do item "
                           "e o preço da última compra. Rode a consulta v11 para a sugestão pelas negociações do RFA."),
                motivos_acima=MOTIVOS_ACIMA,
                donos=sorted({r["dono"] for r in rows} | ({LIPSON} if ctx.todos else set()) | {n for n in ctx.nomes if ctx.ve(n) and n != LIPSON and not n.startswith("__")}),
                fornecedores=sorted({r["fornecedor"]["nome"] for r in rows if r["fornecedor"]}))


# ------------------------------------------------------------------ hoje (painel do comprador)
@router.get("/api/portal-compras/hoje")
def hoje(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        return dict(existe=False)
    rows = montar_sugestoes(ctx, s)
    hoje_ = ctx.hoje
    # pedidos de compra atrasados (cobrar) e a antecipar, do plano de cada insumo visível
    cobrar, antecipar = [], []
    for c, i in ctx.ins.items():
        if not ctx.ve(i.get("dono") or ""):
            continue
        for p in (i.get("plano") or {}).get("passos") or []:
            for a in p.get("cobrar") or []:
                cobrar.append(dict(codigo=c, item=c.split("@")[0], descricao=re.sub(r" \[estoque [^\]]*\]$", "", i.get("descricao") or ""),
                                   um=i.get("um") or "", dono=i.get("dono") or "", pc=str(a["numero"]), quantidade=a["quantidade"], data=a["data"],
                                   fornecedor=((ctx.e or {}).get("fornecedores") or {}).get(f"{c}|{a['numero']}", ""),
                                   dias=(ctx.d_hoje - dt.date.fromisoformat(a["data"])).days if a.get("data") else 0))
            for a in p.get("antecipar") or []:
                antecipar.append(dict(codigo=c, item=c.split("@")[0], descricao=re.sub(r" \[estoque [^\]]*\]$", "", i.get("descricao") or ""),
                                      um=i.get("um") or "", dono=i.get("dono") or "", pc=str(a["numero"]), quantidade=a["antecipar"],
                                      chegada=a["chegada"], para=p["ate"], mes=rot_mes("ATRASADO" if p["vencido"] else p["mes"]),
                                      fornecedor=((ctx.e or {}).get("fornecedores") or {}).get(f"{c}|{a['numero']}", "")))
    cobrar.sort(key=lambda x: -x["dias"])
    antecipar.sort(key=lambda x: x["para"] or "")
    meus_pc = [p for p in s.scalars(select(db.PedidoCompraPortal).order_by(db.PedidoCompraPortal.id.desc()).limit(200))
               if ctx.todos or p.usuario_id == u.id]
    hoje_pcs = [p for p in meus_pc if p.criado_em.date().isoformat() == dt.date.today().isoformat()]
    nao_enviados = [p for p in meus_pc if p.situacao == "GRAVADO NO SAP" and not s.scalar(
        select(db.EnvioPedidoCompra).where(db.EnvioPedidoCompra.pedido_id == p.id, db.EnvioPedidoCompra.ok.is_(True)).limit(1))]
    carr = list(s.scalars(select(db.CompraCarrinho).where(db.CompraCarrinho.usuario_id == u.id)))
    dias_carga = (dt.date.today() - ctx.g.criado_em.date()).days
    # cartões = o que ESTE usuário compra (comprador: estoque da Lipson; planejador: os clientes dele); gestor/PCP/admin: tudo
    meus = [r for r in rows if r["pode_comprar"]] if ctx.u.perfil in ("COMPRADOR", "PLANEJADOR") else rows
    abertos = [r for r in meus if not r["pedido_portal"]]
    acao = [r for r in abertos if r["status"] == "PODE COMPRAR"]
    k = dict(comprar=len(acao), urgentes=sum(1 for r in acao if r["urgente"]), atrasados=sum(1 for r in acao if r["atrasado"] > 1e-9), bloqueados=sum(1 for r in abertos if r["status"] == "BLOQUEADO"),
             revisar=sum(1 for r in abertos if r["status"] == "CONFERIR ANTES"), verificar=sum(1 for r in meus if r["verificar"] > 1e-9),
             valor=round(sum((r["valor_brl"] if r.get("valor_brl") is not None else (r["valor"] or 0)) for r in abertos
                             if r["status"] == "PODE COMPRAR" and r.get("tipo") != "CLIENTE ENVIAR"), 2),   # envio da industrialização: R$ 1 simbólico, fora
             cobrar=len(cobrar), antecipar=len(antecipar), carrinho=len(carr), pcs_hoje=len(hoje_pcs), nao_enviados=len(nao_enviados),
             ja_pedidos=sum(1 for r in rows if r["pedido_portal"]))
    faca = [r for r in abertos if r["urgente"] and r["status"] != "CONFERIR ANTES"][:15]     # bloqueado aparece: é preciso ajustar o fornecedor
    return dict(existe=True, hoje=hoje_, kpis=k, faca_hoje=faca, cobrar=cobrar[:40], antecipar=antecipar[:40],
                verificar=[dict(codigo=r["codigo"], item=r["item"], descricao=r["descricao"], um=r["um"], dono=r["dono"], quantidade=r["verificar"],
                                linhas=r["linhas_antigas"]) for r in rows if r["verificar"] > 1e-9][:40],
                nao_enviados=[_json_pc(p, s, curto=True) for p in nao_enviados[:20]],
                carga=dict(data_base=ctx.g.data_base.isoformat() if ctx.g.data_base else None, importada_em=ctx.g.criado_em.isoformat(timespec="minutes"),
                           dias=dias_carga, velha=dias_carga >= int(ctx.p.get("dias_carga_velha") or 2)),
                sap=sap_gravar.status_criar(s, "PC"), parametros=ctx.p)


# ------------------------------------------------------------------ insumo 360
@router.get("/api/portal-compras/insumo")
def insumo(codigo: str, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    i = ctx.ins.get(codigo)
    if i is None or not ctx.ve(i.get("dono") or ""):
        raise HTTPException(404, "Insumo não encontrado (ou de um cliente que não está na sua carteira).")
    item = codigo.split("@")[0]
    desc = re.sub(r" \[estoque [^\]]*\]$", "", i.get("descricao") or "")
    f = escolhe_fornecedor(ctx, codigo, desc, i.get("dono") or "", regras(s))
    dem = ctx.demanda().get(codigo, [])
    pcs = [dict(numero=p["numero"], fornecedor=p.get("fornecedor") or "", quantidade=p.get("quantidade"), entrega=p.get("data"),
                data_original=p.get("data_original"), origem=p.get("origem"), atrasado=bool(p.get("data") and p["data"] < ctx.hoje),
                origem_pc=p.get("origem_pc") or "")          # WEB50: MRP SPS (portal da SPS) × SAP (direto no SAP)
           for p in ctx.out["pedidos"]["todos"] if p["codigo"] == codigo]
    data_ped = {(p["numero"], p["item"]): p.get("data_pedido") for p in ctx.cd.get("pcs") or []}
    for p in pcs:
        p["data_pedido"] = data_ped.get((str(p["numero"]).split("/")[0], item))
    porque = pcs_porque(ctx, s, codigo, pcs)
    dep = codigo.split("@", 1)[1] if "@" in codigo else ""
    base = dep.rsplit("-", 1)[0] if "-" in dep else dep
    lotes = [l for l in (ctx.e or {}).get("estoque_lotes") or [] if l.get("item") == item and (str(l.get("deposito") or "").startswith(base) or l.get("conta") == codigo)]
    passos = []
    for p in (i.get("plano") or {}).get("passos") or []:
        passos.append(dict(mes=rot_mes("ATRASADO" if p["vencido"] else p["mes"]), ate=p["ate"], necessidade=p["necessidade"],
                           comprar=(p.get("comprar") or {}).get("quantidade") or 0, pedir_ate=(p.get("comprar") or {}).get("pedir_ate"),
                           antecipar=sum(a["antecipar"] for a in p.get("antecipar") or []), cobrar=sum(a["quantidade"] for a in p.get("cobrar") or []),
                           mes_chave="ATRASADO" if p["vencido"] else p["mes"]))
    nf = na_frente_da_fila(ctx, codigo)
    for p in passos:
        lst = nf.get(p.pop("mes_chave"), [])
        p["na_frente"] = round(sum(y["quantidade"] for y in lst), 6)
        p["na_frente_pedidos"] = lst
    hist_portal = []
    for pdc in s.scalars(select(db.PedidoCompraPortal).order_by(db.PedidoCompraPortal.id.desc()).limit(500)):
        for l in json.loads(pdc.dados or "{}").get("linhas") or []:
            if l.get("conta") == codigo:
                uu = s.get(db.Usuario, pdc.usuario_id) if pdc.usuario_id else None
                hist_portal.append(dict(id=pdc.id, quando=pdc.criado_em.isoformat(timespec="minutes"), por=uu.nome if uu else "", situacao=pdc.situacao,
                                        numero=pdc.numero_sap, fornecedor=pdc.fornecedor, quantidade=l.get("quantidade"), sugerido=l.get("sugerido"),
                                        motivo=l.get("motivo") or "", status_linha=l.get("status"), erro=l.get("erro") or ""))
    it = (ctx.cd.get("itens") or {}).get(item) or {}
    sug = next((r for r in montar_sugestoes(ctx, s) if r["codigo"] == codigo), None)
    bal = balanco_insumo(ctx, codigo, float(i.get("disponivel") or 0.0), pcs, sug)
    fotos_rec = {f.numero: f for f in s.scalars(select(db.PCFoto).where(db.PCFoto.conta == codigo))}
    hist_sap = [dict(h, foto=_foto_json(fotos_rec.get(str(h.get("numero") or "").split("/")[0]))) for h in f["historico"]]
    return dict(sugestao=sug, balanco=bal, pcs_porque=porque, historico_sap=hist_sap, codigo=codigo, item=item, descricao=desc, um=i.get("um") or "", dono=i.get("dono") or "", controlada=it.get("licencas") or [],
                disponivel=i.get("disponivel"), pedidos_abertos=i.get("pedidos_abertos"), necessidade_total=i.get("necessidade_total"),
                saldo_final=i.get("saldo_final"), lead_time=i.get("lead_time"), situacao=i.get("situacao"), o_que_fazer=i.get("o_que_fazer") or "",
                plano=passos, demanda=dem, pcs=pcs, lotes=[_lote_json(l) for l in lotes[:60]], fornecedores=f["candidatos"], fornecedor_sugerido=(f["escolhido"] or {}).get("cod"),
                motivo_fornecedor=f["motivo"], preco=f["preco"], preco_origem=f["preco_origem"], historico_compras=f["historico"],
                historico_portal=hist_portal[:50], deposito_recebimento=deposito_recebimento(codigo), hoje=ctx.hoje,
                pode_comprar=ctx.compra(i.get("dono") or "")[0])


def _lote_json(l: dict) -> dict:
    """WEB48: o lote para a tela — onde está (nome do depósito, posição, fábrica), sem o código do depósito."""
    w = str(l.get("deposito") or "")
    fab = "Matriz" if re.match(r"^(LA|A)", w) else "Filial" if re.match(r"^(LB|B)", w) else ""
    return dict(lote=l.get("lote") or "(sem lote)", quantidade=l.get("qtd"), validade=l.get("validade"), status=l.get("status") or "",
                situacao=l.get("situacao") or "", local=l.get("deposito_nome") or "", posicao=l.get("posicao") or "", fabrica=fab)


def balanco_insumo(ctx, codigo: str, disponivel: float, pcs: list[dict], sug: dict | None) -> dict:
    """WEB45: a 'conta bancária' do insumo na ordem da fila — estoque inicial, cada consumo (pedido/PA), os pedidos de compra
    que chegam até a data e a compra sugerida — com o saldo sem e com a compra. Serve para conferir a sugestão: o saldo
    com a compra nunca pode ficar negativo numa data em que a compra já devia ter chegado."""
    hoje = ctx.hoje
    pc_ef = [(max(p.get("entrega") or hoje, hoje), float(p.get("quantidade") or 0.0), p.get("numero")) for p in pcs if (p.get("quantidade") or 0) > 0]
    ents = [(e["data"], float(e["quantidade"])) for e in ((sug or {}).get("entregas") or [])]
    ja = float(((sug or {}).get("ja_pedido_portal") or {}).get("quantidade") or 0.0)
    prim = min((d for d, _ in ents), default=None)
    urg = data_urgente(ctx).isoformat()
    linhas, acum, problemas, antecipa = [], 0.0, 0, 0
    for l in fila_insumo(ctx, codigo):
        d = l["precisa_ate"]
        d_ef = max(d, hoje) if d else None
        acum += l["consumo"]
        if d_ef is None:
            linhas.append(dict(l, sem_data=True, acumulado=round(acum, 6)))
            continue
        sup = disponivel + sum(q for de, q, _ in pc_ef if de <= d_ef)
        # o que precisa antes da 1ª data em que uma compra nova chega (atrasado ou urgente) conta a 1ª entrega sugerida
        quando = d_ef if d_ef >= urg else (prim or d_ef)
        compra = sum(q for de, q in ents if de <= quando) + ja
        sem = sup - acum
        com = sem + compra
        depois = [(n, q) for de, q, n in pc_ef if de > d_ef]
        if sem >= -1e-6:
            sit = "ok"
        elif com >= -1e-6:
            sit = "coberto pela compra"
        elif com + sum(q for _, q in depois) >= -1e-6:
            sit = "depende de antecipar o PC " + ", ".join(n for n, _ in depois)
            antecipa += 1
        else:
            sit = "FALTA mesmo com a compra"
            problemas += 1
        linhas.append(dict(l, sem_data=False, atrasado=bool(d and d < hoje), acumulado=round(acum, 6), estoque_pcs=round(sup, 6),
                           saldo_sem=round(sem, 6), compra_ate=round(compra, 6), saldo_com=round(com, 6), situacao=sit,
                           pcs_ate=[n for de, _, n in pc_ef if de <= d_ef]))
    return dict(estoque_inicial=disponivel, linhas=linhas, problemas=problemas, depende_antecipar=antecipa, data_urgente=urg,
                pcs=[dict(numero=n, data=de, quantidade=q) for de, q, n in sorted(pc_ef)], entregas=[dict(data=d, quantidade=q) for d, q in ents],
                ja_pedido_portal=ja)


# ------------------------------------------------------------------ histórico imutável (WEB44)
def foto_insumo(ctx: Ctx, codigo: str, sug: dict | None) -> dict:
    """O contexto do momento da compra: estoque, PCs/plano por mês, a sugestão inteira (com as negociações do RFA, câmbio,
    conversão, cenários e consumo) e a carga usada."""
    i = ctx.ins.get(codigo) or {}
    return dict(carga=dict(id=ctx.g.id, data_base=ctx.g.data_base.isoformat() if ctx.g.data_base else None, hoje=ctx.hoje),
                insumo={k: i.get(k) for k in ("descricao", "um", "dono", "disponivel", "pedidos_abertos", "necessidade_total", "saldo_final",
                                              "lead_time", "situacao", "o_que_fazer")},
                plano=[{k: p_.get(k) for k in ("mes", "ate", "vencido", "necessidade", "comprar", "cobrar", "antecipar", "saldo_inicio", "saldo_fim")}
                       for p_ in ((i.get("plano") or {}).get("passos") or [])],
                sugestao=sug)


def evento(s, u, acao: str, dados: dict, foto: dict | None = None, pedido_id=None, resumo: str = "") -> None:
    """Grava UMA linha no histórico imutável de compras (só INSERT)."""
    s.add(db.CompraEvento(usuario_id=u.id, usuario_nome=u.nome, acao=acao, conta=dados.get("codigo") or dados.get("conta") or "",
                          item=dados.get("item") or "", dono=dados.get("dono") or "", pedido_id=pedido_id, carga_id=dados.get("carga_id"),
                          quantidade=dados.get("quantidade"), sugerido=dados.get("sugerido"), moeda=dados.get("moeda") or "R$",
                          valor=(round(dados["quantidade"] / float(dados.get("fator_compra") or 1) * float(dados["preco_compra"]), 2)
                                 if dados.get("preco_compra") and dados.get("quantidade") is not None
                                 else (round(dados["quantidade"] * dados["preco"], 2) if dados.get("preco") and dados.get("quantidade") is not None else None)),
                          valor_brl=dados.get("valor_brl"), fornecedor=(dados.get("fornecedor") or "")[:200], motivo=(dados.get("motivo") or "")[:120],
                          resumo=resumo[:2000], foto=json.dumps(dict(escolha=dados, **(foto or {})), ensure_ascii=False, default=str)))


@router.get("/api/portal-compras/historico")
def historico(codigo: str | None = None, item: str | None = None, pedido: int | None = None, limite: int = 300,
              u=Depends(usuario_atual), s=Depends(get_db)):
    """Histórico imutável das ações de compra (quem, quando, o quê, quanto, por quê). Planejador vê só os estoques dos clientes
    dele; a foto completa vem em /historico/{id}."""
    _pode(u)
    ctx = Ctx(u, s)
    q = select(db.CompraEvento).order_by(db.CompraEvento.id.desc())
    if codigo:
        q = q.where(db.CompraEvento.conta == codigo)
    if item:
        q = q.where(db.CompraEvento.item == item.strip().upper())
    if pedido:
        q = q.where(db.CompraEvento.pedido_id == pedido)
    out = []
    for e in s.scalars(q.limit(max(1, min(int(limite or 300), 2000)) * 3)):
        if not ctx.ve(e.dono or ""):
            continue
        out.append(dict(id=e.id, quando=e.quando.isoformat(timespec="minutes"), por=e.usuario_nome, acao=e.acao, conta=e.conta, item=e.item, dono=e.dono,
                        pedido_id=e.pedido_id, quantidade=e.quantidade, sugerido=e.sugerido, moeda=e.moeda, valor=e.valor, valor_brl=e.valor_brl,
                        fornecedor=e.fornecedor, motivo=e.motivo, resumo=e.resumo))
        if len(out) >= (limite or 300):
            break
    return dict(eventos=out)


@router.get("/api/portal-compras/historico/{eid}")
def historico_foto(eid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    e = s.get(db.CompraEvento, eid)
    if e is None or not ctx.ve(e.dono or ""):
        raise HTTPException(404, "Registro não encontrado.")
    foto = json.loads(e.foto or "{}")
    if not ctx.todos:                                    # planejador: pedidos de outros clientes só com o nome
        nomes = ctx.nomes
        for k in ("escolha",):
            dd = foto.get(k) or {}
            dd["demanda"] = [l for l in dd.get("demanda") or [] if l.get("cliente") in nomes]
    return dict(id=e.id, quando=e.quando.isoformat(timespec="minutes"), por=e.usuario_nome, acao=e.acao, conta=e.conta, item=e.item, dono=e.dono,
                pedido_id=e.pedido_id, quantidade=e.quantidade, sugerido=e.sugerido, moeda=e.moeda, valor=e.valor, valor_brl=e.valor_brl,
                fornecedor=e.fornecedor, motivo=e.motivo, resumo=e.resumo, foto=foto)


# ------------------------------------------------------------------ carrinho
def _carrinho(s, u) -> list[db.CompraCarrinho]:
    return list(s.scalars(select(db.CompraCarrinho).where(db.CompraCarrinho.usuario_id == u.id).order_by(db.CompraCarrinho.id)))


def _num(v, nome, minimo=0.0, maximo=1e12) -> float:
    try:
        x = float(str(v).replace(",", ".")) if not isinstance(v, (int, float)) else float(v)
    except (TypeError, ValueError):
        raise HTTPException(400, f"{nome}: número inválido.")
    if x != x or x < minimo or x > maximo:
        raise HTTPException(400, f"{nome}: valor fora do permitido.")
    return x


@router.post("/api/portal-compras/carrinho")
def carrinho_por(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{codigo, quantidade?, entregas?:[{data, quantidade}], cod_fornecedor?, preco?, motivo?, observacao?} — põe (ou atualiza) o
    insumo no carrinho. Sem quantidade/fornecedor/preço, usa a sugestão do portal. Quantidade diferente da sugerida exige motivo."""
    _pode(u)
    if u.perfil not in COMPRA:
        raise HTTPException(403, "Seu perfil só consulta o Portal de Compras.")
    from . import saude_carga                    # WEB50: sem a carga do dia (ou com falha) não compra
    saude_carga.checar_compra(s)
    ctx = Ctx(u, s)
    if ctx.g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    codigo = str(d.get("codigo") or "")
    sug = next((r for r in montar_sugestoes(ctx, s) if r["codigo"] == codigo), None)
    i = ctx.ins.get(codigo)
    if i is None or not ctx.ve(i.get("dono") or ""):
        raise HTTPException(404, "Insumo não encontrado (ou de um cliente que não está na sua carteira).")
    pode, porque = ctx.compra(i.get("dono") or "")
    if not pode:
        raise HTTPException(403, porque)
    # WEB52 (robô de carga): a tela podia estar desatualizada e o mesmo insumo era comprado DUAS vezes (o pedido do portal ainda
    # não está na carga do SAP). Agora o servidor barra e só passa se a pessoa confirmar que é para comprar de novo.
    ja_pp_ = (sug or {}).get("pedido_portal")
    if ja_pp_ and not d.get("confirmar_ja_pedido"):
        raise HTTPException(409, f"Já pedido pelo portal: {_q(ja_pp_.get('quantidade') or 0)} {i.get('um') or ''} em {_br(str(ja_pp_.get('quando') or '')[:10])} "
                                 f"({'PC ' + ja_pp_['numero'] if ja_pp_.get('numero') else 'rascunho nº ' + str(ja_pp_.get('id'))}). A necessidade já está coberta "
                                 "— atualize a tela. Para comprar de novo mesmo assim, confirme (fica no histórico).")
    outro_ = s.scalar(select(db.CompraCarrinho).where(db.CompraCarrinho.conta == codigo, db.CompraCarrinho.usuario_id != u.id).limit(1))
    if outro_ is not None and not d.get("confirmar_outro_carrinho"):
        dono_c = s.get(db.Usuario, outro_.usuario_id)
        raise HTTPException(409, f"Este insumo já está no carrinho de {dono_c.nome if dono_c else 'outro usuário'}: combine antes para não comprar duas vezes. "
                                 "Para pôr no seu carrinho mesmo assim, confirme.")
    sugerido = (sug or {}).get("sugerido") or 0.0
    q = _num(d.get("quantidade"), "Quantidade", 0.000001, 1e10) if d.get("quantidade") not in (None, "") else sugerido
    if q <= 0:
        raise HTTPException(400, "Este insumo não tem compra sugerida: informe a quantidade.")
    if isinstance(d.get("quantidade"), bool) or isinstance(d.get("preco"), bool):
        raise HTTPException(400, "Quantidade ou preço inválido.")
    motivo, obs = str(d.get("motivo") or "").strip()[:120], str(d.get("observacao") or "").strip()[:1000]
    if motivo and motivo not in MOTIVOS:
        raise HTTPException(400, "Escolha o motivo da lista.")
    if sugerido and abs(q - sugerido) > 1e-6 * max(1.0, sugerido) and not motivo:
        raise HTTPException(400, f"A quantidade ({_q(q)}) é diferente da sugerida ({_q(sugerido)}): escolha o motivo (fica no histórico da compra).")
    if ctx.cd.get("tem_rfa") and sugerido and q > sugerido * (1 + 1e-6) + 1e-9 and motivo not in MOTIVOS_ACIMA:
        raise HTTPException(400, f"Comprar acima da sugestão ({_q(q)} × {_q(sugerido)}) exige um destes motivos: {', '.join(MOTIVOS_ACIMA)}.")
    if motivo == "Outro" and not obs:
        raise HTTPException(400, "Motivo 'Outro': escreva a explicação na observação.")
    if not sugerido and not motivo:
        raise HTTPException(400, "Compra sem sugestão do portal: escolha o motivo.")
    entregas = d.get("entregas")
    if entregas:
        if not isinstance(entregas, list) or len(entregas) > 24:
            raise HTTPException(400, "Entregas inválidas.")
        ent = []
        for x in entregas:
            from .gravacao import data_ok
            if not isinstance(x, dict) or not x.get("data"):
                raise HTTPException(400, "Cada entrega precisa de data e quantidade.")
            dd = data_ok(x.get("data"), "a data de entrega", atras=0)
            if dd is None:
                raise HTTPException(400, "Data de entrega inválida.")
            ent.append(dict(data=dd.isoformat(), quantidade=_num(x.get("quantidade"), "Quantidade da entrega", 0.000001, 1e10)))
        if abs(sum(x["quantidade"] for x in ent) - q) > 1e-6 * max(1.0, q):
            raise HTTPException(400, f"A soma das entregas ({_q(sum(x['quantidade'] for x in ent))}) tem de fechar com a quantidade do pedido ({_q(q)}).")
    else:
        base = (sug or {}).get("entregas") or []
        if base:
            tot = sum(x["quantidade"] for x in base) or 1.0
            ent = [dict(data=x["data"], quantidade=round(q * x["quantidade"] / tot, 6)) for x in base]
            ent[-1]["quantidade"] = round(q - sum(x["quantidade"] for x in ent[:-1]), 6)
        else:
            ent = [dict(data=soma_dias_uteis(max(ctx.d_hoje, dt.date.today()), int(ctx.p["dias_uteis_urgente"])).isoformat(), quantidade=q)]
    # WEB44: com o RFA na carga, a compra é sempre por uma negociação válida (preço, unidade e embalagem do RFA)
    nego = None
    tipo_ = (sug or {}).get("tipo") or ("CLIENTE ENVIAR" if eh_industrializacao(codigo, i.get("dono") or "") else "COMPRAR")
    if ctx.cd.get("tem_rfa") and tipo_ != "CLIENTE ENVIAR":
        intel = (sug or {}).get("inteligente") or {}
        negs = {n["chave"]: n for n in intel.get("negociacoes") or []}
        if not negs:
            item_ = codigo.split("@")[0]
            ng_ = ci.negociacoes(ctx.cd, item_, i.get("dono") or "", ctx.grupo(i.get("dono") or ""), ctx.hoje, i.get("um") or "")
            ci.escolher(ctx.cd, ng_["negs"], q, ctx.hoje, licenca=lambda cod: cdd.checa_licenca(ctx.cd, item_, cod, ctx.hoje))
            negs = {n["chave"]: _neg_json(n) for n in ng_["negs"]}
        ch = str(d.get("neg") or ((intel.get("escolhida") or {}).get("chave")) or "")
        nego = negs.get(ch)
        if nego is None:
            raise HTTPException(400, "Este insumo não tem negociação válida no RFA: não pode ser comprado. Corrija na Validação do RFA.")
        if nego.get("bloqueada"):          # erro de cadastro do RFA; a licença vencida entra e trava na checagem (igual antes)
            raise HTTPException(400, "Negociação bloqueada no RFA: " + "; ".join(nego.get("erros") or []) + ". Corrija na Validação do RFA.")
        fat_, mn_, emb_ = float(nego["fator"]), float(nego["minimo"]), float(nego["emb"])
        qc_ = q / fat_
        if qc_ < mn_ - 1e-6 or abs(qc_ / emb_ - round(qc_ / emb_)) > 1e-6:
            ok_ = ci.qtd_negociacao(nego, q)
            raise HTTPException(400, f"A quantidade tem de respeitar a negociação de {nego.get('nome_forn')}: mínimo {_q(mn_)} e múltiplos de {_q(emb_)} "
                                     f"{nego.get('um_compra') or ''} (1 {nego.get('um_compra') or ''} = {_q(fat_)} {i.get('um') or ''}). "
                                     f"A quantidade válida mais próxima é {_q(ok_['q_est'])} {i.get('um') or ''} ({_q(ok_['q_compra'])} {nego.get('um_compra') or ''}).")
        d["cod_fornecedor"] = nego["cod_forn"]
        d["preco"] = round(float(nego["preco"]) / fat_, 8)
        # cada entrega em embalagens fechadas (a quantidade a mais / a menos vai na 1ª entrega da sugestão)
        lote_ = emb_ * fat_
        if not entregas and (sug or {}).get("entregas"):
            # WEB45: entregas refeitas pela mesma regra da sugestão (7 dias antes, semana junta) no lote e no mínimo da
            # negociação escolhida (pode ser outro fornecedor que o sugerido); comprou menos, tira das últimas entregas
            ja_ = float(((sug or {}).get("ja_pedido_portal") or {}).get("quantidade") or 0.0)
            ent, _, _ = plano_entregas(ctx, codigo, float(sug.get("total") or 0.0) + ja_, q + ja_, lote_, mn_ * fat_, ja_, data_urgente(ctx),
                                    int(nego.get("lt") or nego.get("lt_teo") or sug.get("lead_time_entrega") or sug.get("lead_time") or 0))
            ent = [dict(data=x["data"], quantidade=x["quantidade"]) for x in ent] or [dict(data=sug["entregas"][0]["data"], quantidade=q)]
            sobra_ = round(sum(x["quantidade"] for x in ent) - q, 6)
            while sobra_ > 1e-6 and len(ent) > 1:
                ult = ent[-1]
                tira = min(ult["quantidade"], sobra_)
                ult["quantidade"] = round(ult["quantidade"] - tira, 6)
                sobra_ = round(sobra_ - tira, 6)
                if ult["quantidade"] <= 1e-9:
                    ent.pop()
            if sobra_ > 1e-6:
                ent[0]["quantidade"] = round(ent[0]["quantidade"] - sobra_, 6)
            elif sobra_ < -1e-6:
                ent[0]["quantidade"] = round(ent[0]["quantidade"] - sobra_, 6)
        ruins = [x for x in ent if abs(x["quantidade"] / lote_ - round(x["quantidade"] / lote_)) > 1e-6]
        if ruins:
            raise HTTPException(400, f"Cada entrega tem de vir em embalagens fechadas de {_q(emb_)} {nego.get('um_compra') or ''} = {_q(lote_)} {i.get('um') or ''} "
                                     f"(ex.: a entrega de {_br(ruins[0]['data'])} tem {_q(ruins[0]['quantidade'])}).")
    cod_f = str(d.get("cod_fornecedor") or ((sug or {}).get("fornecedor") or {}).get("cod") or "")
    from . import contratos as _ctr
    _ctr.checar_compra(s, codigo.split("@")[0], cod_f, ctx.hoje)          # WEB52: contrato exclusivo vigente bloqueia outro fornecedor
    f = escolhe_fornecedor(ctx, codigo, (sug or {}).get("descricao") or i.get("descricao") or "", i.get("dono") or "", regras(s))
    cand = next((c for c in f["candidatos"] if c["cod"] == cod_f), None)
    if cod_f and cand is None and nego is None and cod_f not in (ctx.cd.get("fornecedores") or {}):
        raise HTTPException(400, "Fornecedor não encontrado no cadastro da carga.")
    preco = _num(d.get("preco"), "Preço", 0.0, 1e7) if d.get("preco") not in (None, "") else ((cand or {}).get("preco") or (sug or {}).get("preco"))
    item = codigo.split("@")[0]
    linhas = ctx.demanda().get(codigo, [])
    dados = dict(codigo=codigo, item=item, descricao=(sug or {}).get("descricao") or re.sub(r" \[estoque [^\]]*\]$", "", i.get("descricao") or ""),
                 um=i.get("um") or "", dono=i.get("dono") or "", quantidade=q, sugerido=sugerido, entregas=ent, cod_fornecedor=cod_f,
                 fornecedor=ctx.fornecedor_nome(cod_f) if cod_f else "", motivo_fornecedor=(f["motivo"] if cod_f == ((f["escolhido"] or {}).get("cod")) else "escolhido pelo usuário"),
                 preco=preco, motivo=motivo, observacao=obs, deposito=deposito_recebimento(codigo), filial=filial_de(codigo),
                 tipo=tipo_,
                 demanda=[{k: l[k] for k in ("cliente", "pedido", "pedido_lipson", "po", "pa", "produto", "data_pedido", "entrega", "precisa_ate",
                                             "quantidade", "falta", "mes", "ops")} for l in linhas][:200],
                 meses={m: v["comprar"] for m, v in ((sug or {}).get("meses") or {}).items() if v["comprar"] > 1e-9},
                 carga_id=ctx.g.id, lead_time=(sug or {}).get("lead_time_entrega") or i.get("lead_time"))
    if nego is not None:
        cc_ = ci.calcular(nego, q, ctx.cd, ctx.hoje)
        dados.update(neg=nego["chave"], moeda=cc_["moeda"], fator_compra=float(nego["fator"]), um_compra=nego.get("um_compra") or "",
                     preco_compra=float(nego["preco"]), tipo_taxa=str(nego.get("tipo_taxa") or ""), ref_forn=nego.get("ref_forn") or "",
                     emb_compra=float(nego["emb"]), minimo_compra=float(nego["minimo"]),
                     taxa=cc_["taxa"], taxa_txt=cc_["taxa_txt"], valor_brl=(round(q * dados["preco"] * cc_["taxa"], 2) if cc_["taxa"] else None),
                     origem_rfa=nego.get("origem") or "", cenario=str(d.get("cenario") or "necessario")[:20],
                     motivo_fornecedor=("negociação sugerida" if nego["chave"] == (((sug or {}).get("inteligente") or {}).get("escolhida") or {}).get("chave")
                                        else "negociação escolhida pelo usuário") + f" — {nego.get('origem') or ''}")
    if ja_pp_:
        dados["confirmou_ja_pedido"] = True          # comprar de novo foi confirmado pela pessoa (ao gerar, não barra outra vez)
    c = s.scalar(select(db.CompraCarrinho).where(db.CompraCarrinho.usuario_id == u.id, db.CompraCarrinho.conta == codigo))
    acao_ = "CARRINHO_ALTERAR" if c is not None else "CARRINHO_INCLUIR"
    if c is None:
        c = db.CompraCarrinho(usuario_id=u.id, conta=codigo)
        s.add(c)
    c.dados, c.atualizado_em = json.dumps(dados, ensure_ascii=False, default=str), dt.datetime.now()
    evento(s, u, acao_, dados, foto_insumo(ctx, codigo, sug),
           resumo=f"{_q(q)} {dados['um']} de {dados['fornecedor'] or '(sem fornecedor)'} (sugestão {_q(sugerido or 0)})"
                  + (f" — motivo: {motivo}" if motivo else "")
                  + ({"mais": " — cenário: comprar para mais meses", "necessario": " — cenário: só o necessário"}.get(dados.get("cenario") or "", "")))
    s.add(db.Auditoria(usuario_id=u.id, acao="carrinho_compra", detalhe=f"{codigo}: {q:g} {dados['um']} de {dados['fornecedor'] or '(sem fornecedor)'}"
                                                                    + (f" — motivo: {motivo}" if motivo else "")))
    s.commit()
    return dict(ok=True, item=_json_carr(c))


def _brl(x: dict) -> float:
    """Valor do item em R$ (estimado pela taxa da negociação quando a moeda do RFA não é real) — total do carrinho."""
    if x.get("neg") and x.get("valor_brl") is not None:
        return float(x["valor_brl"])
    return float(x.get("valor") or 0)


def _json_carr(c: db.CompraCarrinho) -> dict:
    d = json.loads(c.dados or "{}")
    d["id"], d["atualizado_em"] = c.id, (c.atualizado_em or c.criado_em).isoformat(timespec="minutes")
    if d.get("preco_compra") and d.get("fator_compra"):
        d["valor"] = round(d["quantidade"] / float(d["fator_compra"]) * float(d["preco_compra"]), 2)
        d["quantidade_compra"] = round(d["quantidade"] / float(d["fator_compra"]), 6)
    else:
        d["valor"] = round(d["quantidade"] * d["preco"], 2) if d.get("preco") else None
    return d


@router.delete("/api/portal-compras/carrinho/{cid}")
def carrinho_tirar(cid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    c = s.get(db.CompraCarrinho, cid)
    if c is None or c.usuario_id != u.id:
        raise HTTPException(404, "Item não está no seu carrinho.")
    s.add(db.Auditoria(usuario_id=u.id, acao="carrinho_compra", detalhe=f"tirou {c.conta} do carrinho"))
    evento(s, u, "CARRINHO_TIRAR", json.loads(c.dados or "{}"), resumo=f"tirou {c.conta} do carrinho")
    s.delete(c)
    s.commit()
    return dict(ok=True)


def _checar(ctx: Ctx, s, itens: list[dict]) -> list[dict]:
    """Checagens de cada item antes de gravar. erro = não vai para o SAP (fica no carrinho); aviso = vai, mas atenção."""
    sug = {r["codigo"]: r for r in montar_sugestoes(ctx, s)}
    ja = _ja_pedido(s, ctx)
    ja.pop("_sumiu", None)
    for x in itens:
        erros, avisos = [], []
        i = ctx.ins.get(x["codigo"])
        if i is None:
            erros.append("o insumo não está mais na carga (atualize a tela)")
        else:
            pode, porque = ctx.compra(i.get("dono") or "")
            if not pode:
                erros.append(porque)
        if not x.get("cod_fornecedor"):
            erros.append("escolha o fornecedor")
        else:
            f = (ctx.cd.get("fornecedores") or {}).get(x["cod_fornecedor"]) or {}
            if f and not f.get("ativo", True):
                erros.append("fornecedor inativo no SAP")
            lic = cdd.checa_licenca(ctx.cd, x["item"], x["cod_fornecedor"], ctx.hoje)
            x["licenca"] = lic["texto"] if lic["exige"] else ""
            if lic["bloqueia"]:
                erros.append("licença: " + "; ".join(lic["detalhes"]))
            if not f.get("email"):
                avisos.append("fornecedor sem e-mail no cadastro (o envio do PDF vai pedir o e-mail)")
        if not x.get("preco") or x["preco"] <= 0:
            erros.append("informe o preço (R$ 0 não é aceito)")
        if ctx.cd.get("tem_rfa") and x.get("tipo") != "CLIENTE ENVIAR" and i is not None:
            # WEB44: a negociação do RFA ainda vale na carga atual?
            ng_ = ci.negociacoes(ctx.cd, x["item"], i.get("dono") or "", ctx.grupo(i.get("dono") or ""), ctx.hoje, i.get("um") or "")
            atual = next((n for n in ng_["negs"] if n["chave"] == x.get("neg")), None)
            if not x.get("neg"):
                erros.append("item sem negociação do RFA (tire do carrinho e escolha de novo)")
            elif atual is None:
                erros.append("a negociação escolhida não está mais no RFA da carga atual (escolha de novo)")
            elif atual["bloqueada"]:
                erros.append("negociação bloqueada no RFA: " + "; ".join(atual["erros"]))
            else:
                mud = [nome for nome, a, b in (("preço", atual["preco"], x.get("preco_compra")), ("itens por unidade", atual["fator"], x.get("fator_compra")),
                                               ("embalagem", atual["emb"], x.get("emb_compra", atual["emb"])), ("mínimo", atual["minimo"], x.get("minimo_compra", atual["minimo"])))
                       if abs(float(a or 0) - float(b or 0)) > 1e-6]
                mud += [nome for nome, a, b in (("moeda", ci.moeda_norm(atual.get("moeda")), ci.moeda_norm(x.get("moeda") or "R$").replace("R$", "R$")),
                                                ("tipo de taxa", str(atual.get("tipo_taxa") or ""), str(x.get("tipo_taxa") or "")),
                                                ("referência do fornecedor", atual.get("ref_forn") or "", x.get("ref_forn") or "")) if a != b]
                if mud:
                    erros.append(f"o RFA mudou desde que o item entrou no carrinho ({', '.join(mud)}; preço {_q(x.get('preco_compra'))} → {_q(atual['preco'])}): tire e ponha de novo")
        if not x.get("deposito"):
            erros.append("não deu para achar o depósito de recebimento do dono do estoque")
        if not x.get("filial"):
            erros.append("não deu para achar a fábrica (A Matriz / B Filial) pelo depósito")
        if any(e_["data"] < max(ctx.hoje, dt.date.today().isoformat()) for e_ in x.get("entregas") or []):
            erros.append("entrega com data já passada")
        s_ = sug.get(x["codigo"])
        if s_ is None and i is not None:
            avisos.append("o portal não sugere compra deste insumo agora (compra além da necessidade)")
        elif s_ is not None and abs((s_["sugerido"] or 0) - (x.get("sugerido") or 0)) > 1e-6 * max(1, s_["sugerido"] or 0):
            avisos.append(f"a sugestão mudou desde que entrou no carrinho ({_q(x.get('sugerido') or 0)} → {_q(s_['sugerido'])})")
        if x["codigo"] in ja and (s_ is None or s_.get("pedido_portal")) and not x.get("confirmou_ja_pedido"):
            # WEB52: outro pedido do portal (de qualquer pessoa) cobriu a necessidade DEPOIS que o item entrou no carrinho
            p = ja[x["codigo"]]
            erros.append(f"outro pedido do portal já cobre a necessidade ({'PC ' + p['numero'] if p['numero'] else 'rascunho nº ' + str(p['id'])}, "
                         f"{_br(p['quando'][:10])}, {_q(p['quantidade'])} {(i or {}).get('um') or ''}): tire do carrinho ou ponha de novo confirmando")
        elif x["codigo"] in ja:
            p = ja[x["codigo"]]
            avisos.append(f"já há pedido do portal para este insumo ({'PC ' + p['numero'] if p['numero'] else 'rascunho nº ' + str(p['id'])}, {_br(p['quando'][:10])}"
                          f"{', ' + str(p['pedidos']) + ' pedidos' if p.get('pedidos', 1) > 1 else ''}, {_q(p['quantidade'])} {(i or {}).get('um') or ''}) — confira se não está comprando de novo")
        lt = x.get("lead_time") or 0
        if lt and any(dt.date.fromisoformat(e_["data"]) < ctx.d_hoje + dt.timedelta(days=int(lt)) for e_ in x.get("entregas") or []):
            avisos.append(f"entrega antes do lead time ({int(lt)} dias): confirmar com o fornecedor")
        x["erros"], x["avisos"] = erros, avisos
    return itens


def _grupos(itens: list[dict]) -> dict:
    g = defaultdict(list)
    for x in itens:
        g[(x.get("cod_fornecedor") or "", x.get("filial") or "")].append(x)
    return g


def corpo_pc(s, u, ctx: Ctx, forn: str, filial: str, itens: list[dict], ref: str) -> dict:
    """POST PurchaseOrders do Service Layer: um PC por fornecedor × fábrica. Quantidade e preço na unidade de COMPRA (o
    portal calcula na de estoque: ÷ fator de compra e ÷ 1.000 para milheiro). Uma linha por entrega (ShipDate)."""
    c = sap_conector.config(s)
    bpl = c.get("filiais_bpl") or {"A": 1, "B": 3}
    linhas = []
    for x in itens:
        it = (ctx.cd.get("itens") or {}).get(x["item"]) or {}
        fator = float(x.get("fator_compra") or 0) or (it.get("fator") or 1.0) * (1000.0 if it.get("mil") else 1.0)
        for e_ in x["entregas"]:
            ln = dict(ItemCode=x["item"], Quantity=round(e_["quantidade"] / fator, 6), ShipDate=e_["data"],
                      UnitPrice=round(float(x.get("preco_compra") or 0) or (x["preco"] or 0) * fator, 6), WarehouseCode=x["deposito"])
            if x.get("neg"):                     # WEB44: negociação do RFA — moeda, tipo de taxa (POR1.U_SPS_PTAX) e referência do fornecedor
                if not ci.eh_real(x.get("moeda") or ""):
                    ln["Currency"] = x["moeda"]
                if str(x.get("tipo_taxa") or "") != "":
                    ln["U_SPS_PTAX"] = str(x["tipo_taxa"])
                if x.get("ref_forn"):
                    ln["SupplierCatNum"] = x["ref_forn"]
            if c.get("pc_campos_mrp"):
                mes = next((l["precisa_ate"] for l in x.get("demanda") or [] if l.get("precisa_ate")), None)
                ln.update(U_SPS_DATUM=mes, U_SPS_QtdNecess=round(e_["quantidade"] / fator, 6), U_SPS_DtBase=ctx.hoje)
            linhas.append(ln)
    corpo = dict(CardCode=forn, DocDate=dt.date.today().isoformat(), DocDueDate=min(l["ShipDate"] for l in linhas), BPL_IDAssignedToInvoice=bpl.get(filial),
                 Comments=f"Portal de Compras — {u.nome}", DocumentLines=linhas)
    if c.get("pc_titular_usuario", True) and str(u.codigo_sap or "").strip().isdigit():
        corpo["DocumentsOwner"] = int(str(u.codigo_sap).strip())
    return corpo


@router.get("/api/portal-compras/carrinho")
def carrinho(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    itens = [_json_carr(c) for c in _carrinho(s, u)]
    if ctx.g is not None and itens:
        itens = _checar(ctx, s, itens)
    grupos = []
    for (cod, fil), xs in sorted(_grupos(itens).items()):
        grupos.append(dict(cod_fornecedor=cod, fornecedor=(xs[0].get("fornecedor") or cod) if cod else "(sem fornecedor)", filial=fil,
                           filial_nome={"A": "Matriz (A)", "B": "Filial (B)"}.get(fil, fil or "?"),
                           email=((ctx.cd.get("fornecedores") or {}).get(cod) or {}).get("email", "") if ctx.g is not None else "",
                           itens=xs, total=round(sum(_brl(x) for x in xs), 2), com_erro=sum(1 for x in xs if x.get("erros"))))
    return dict(itens=itens, grupos=grupos, total=round(sum(_brl(x) for x in itens), 2), sap=sap_gravar.status_criar(s, "PC"),
                motivos=MOTIVOS, pode_gerar=u.perfil in COMPRA)


@router.post("/api/portal-compras/carrinho/previa")
def previa(u=Depends(usuario_atual), s=Depends(get_db)):
    """O que vai para o SAP (POST PurchaseOrders), por fornecedor × fábrica — sem gravar nada."""
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    itens = _checar(ctx, s, [_json_carr(c) for c in _carrinho(s, u)])
    docs = []
    for (cod, fil), xs in sorted(_grupos(itens).items()):
        ok = [x for x in xs if not x["erros"]]
        docs.append(dict(fornecedor=cod, filial=fil, itens_com_erro=[dict(item=x["item"], erros=x["erros"]) for x in xs if x["erros"]],
                         documento=corpo_pc(s, u, ctx, cod, fil, ok, "PREVIA") if ok else None))
    pend = ["Quantidade e preço vão na unidade de COMPRA do item (fator de compra da aba ITENS); conferir no 1º pedido da base de teste.",
            "Comprador do PC, condição de pagamento, imposto e moeda: o SAP preenche pelo fornecedor e pelo item.",
            f"Referência do portal no campo {sap_gravar.campo_ref(s)}: antes de criar, o portal procura no SAP e não cria em dobro.",
            "Travas do SAP (licença, MP homologada etc.) valem também pelo Service Layer: o item recusado aparece como erro e os outros seguem."]
    return dict(documentos=docs, pendencias=pend, sap=sap_gravar.status_criar(s, "PC"))


@router.post("/api/portal-compras/carrinho/gerar")
def gerar(d: dict = Body(default={}), u=Depends(usuario_atual), s=Depends(get_db)):
    """Gera os pedidos de compra do carrinho: um por fornecedor × fábrica. Item com erro de checagem fica no carrinho.
    Gravação no SAP ligada → cria no SAP (item recusado pelo SAP volta para o carrinho com a mensagem). Desligada → o
    pedido fica salvo no portal como RASCUNHO (com o PDF), para digitar no SAP e comparar com o portal da SPS."""
    _pode(u)
    if u.perfil not in COMPRA:
        raise HTTPException(403, "Seu perfil só consulta o Portal de Compras.")
    from . import saude_carga                    # WEB50: sem a carga do dia (ou com falha) não compra
    saude_carga.checar_compra(s)
    ctx = Ctx(u, s)
    if ctx.g is None:
        raise HTTPException(404, "Ainda não há carga SAP.")
    carr = {c.id: c for c in _carrinho(s, u)}
    ids = d.get("ids") if isinstance(d, dict) else None
    if ids is None:
        sel = set(carr.keys())
    elif isinstance(ids, list) and all(isinstance(x, int) and not isinstance(x, bool) for x in ids):
        sel = set(ids)
    else:
        raise HTTPException(400, "Seleção inválida (lista de itens do carrinho).")
    escolhidos = [c for cid, c in carr.items() if cid in sel]
    if not escolhidos:
        raise HTTPException(400, "Nada selecionado: o carrinho está vazio.")
    # TRAVA contra clique duplo / duas abas: cada item sai do carrinho numa operação só; quem não conseguiu tirar não gera
    from sqlalchemy import delete as _del
    snap = {c.id: (c.conta, c.dados) for c in escolhidos}
    # WEB52: contrato exclusivo vigente — conferido de novo ao gerar (o contrato pode ter entrado depois do carrinho)
    from . import contratos as _ctr
    for _cid, (conta_, dados_c) in snap.items():
        try:
            _dc = json.loads(dados_c) if isinstance(dados_c, str) else (dados_c or {})
        except ValueError:
            _dc = {}
        _ctr.checar_compra(s, conta_.split("@")[0], str(_dc.get("cod_fornecedor") or ""), s.info.get("hoje_carga") or dt.date.today())
    meus = []
    for cid, (conta, dados_) in snap.items():
        if s.execute(_del(db.CompraCarrinho).where(db.CompraCarrinho.id == cid, db.CompraCarrinho.usuario_id == u.id)).rowcount == 1:
            meus.append((cid, conta, dados_))
    s.commit()
    if not meus:
        raise HTTPException(409, "Estes itens já estão sendo gerados (clique duplo ou outra aba). Atualize a tela.")

    def volta(conta, dados_, erro=""):                 # item com erro volta para o carrinho
        dd = json.loads(dados_ or "{}")
        if erro:
            dd["erro_sap"] = erro
        s.add(db.CompraCarrinho(usuario_id=u.id, conta=conta, dados=json.dumps(dd, ensure_ascii=False, default=str)))

    itens = []
    for cid, conta, dados_ in meus:
        x = json.loads(dados_ or "{}")
        x["id"], x["valor"] = cid, (round(x["quantidade"] * x["preco"], 2) if x.get("preco") else None)
        x["_dados"] = dados_
        itens.append(x)
    itens = _checar(ctx, s, itens)
    sug_agora = {r["codigo"]: r for r in montar_sugestoes(ctx, s)}
    st = sap_gravar.status_criar(s, "PC")
    resultado = []
    for (cod, fil), xs in sorted(_grupos(itens).items()):
        ok = [x for x in xs if not x["erros"]]
        r = dict(fornecedor=ctx.fornecedor_nome(cod) if cod else "(sem fornecedor)", cod_fornecedor=cod, filial=fil,
                 erros=[dict(item=x["item"], descricao=x["descricao"], mensagem="Erro ao adicionar este item: " + "; ".join(x["erros"])) for x in xs if x["erros"]])
        for x in xs:
            if x["erros"]:
                volta(x["codigo"], x["_dados"])
        if not ok:
            s.commit()
            r.update(situacao="NADA GERADO", mensagem="Todos os itens deste fornecedor têm erro de checagem.")
            resultado.append(r)
            continue
        pdc = db.PedidoCompraPortal(usuario_id=u.id, cod_fornecedor=cod, fornecedor=ctx.fornecedor_nome(cod), filial=fil, carga_id=ctx.g.id)
        s.add(pdc)
        s.flush()
        ref = f"PORTAL-PC-{_instalacao(s)}-{pdc.id}"
        corpo = corpo_pc(s, u, ctx, cod, fil, ok, ref)
        linhas_doc = []          # índice da linha do documento -> item do carrinho
        for x in ok:
            for _e in x["entregas"]:
                linhas_doc.append(x)
        if st["ativo"]:
            sap = sap_gravar.criar_documento(s, u, "PC", corpo, ref, por_item=True)
            recusados_itens = {linhas_doc[rr["indice"]]["codigo"]: rr["mensagem"] for rr in sap.get("recusados") or []}
            if sap["ok"]:
                pdc.situacao, pdc.numero_sap, pdc.doc_entry = "GRAVADO NO SAP", sap["numero"], sap["doc_entry"]
            else:
                pdc.situacao = "ERRO NO SAP"
            pdc.mensagem = sap["mensagem"][:2000]
        else:
            sap, recusados_itens = dict(ok=False, mensagem=st["motivo"]), {}
            pdc.situacao, pdc.mensagem = "RASCUNHO", "Gravação no SAP desligada: pedido salvo no portal (rascunho). " + st["motivo"]
        linhas = []
        for x in ok:
            erro = erro_sap_claro(recusados_itens[x["codigo"]]) if x["codigo"] in recusados_itens else ("" if pdc.situacao in ("GRAVADO NO SAP", "RASCUNHO") else (sap.get("mensagem") or ""))
            status = "recusada" if erro else ("gravada" if pdc.situacao == "GRAVADO NO SAP" else "rascunho")
            it_ = (ctx.cd.get("itens") or {}).get(x["item"]) or {}
            fator_ = float(x.get("fator_compra") or 0) or (it_.get("fator") or 1.0) * (1000.0 if it_.get("mil") else 1.0)
            linhas.append(dict(conta=x["codigo"], item=x["item"], descricao=x["descricao"], um=x["um"], dono=x["dono"], quantidade=x["quantidade"],
                               fator_compra=fator_, um_compra=(x.get("um_compra") or it_.get("um_compra") or ("MI" if it_.get("mil") else x["um"])),
                               moeda=x.get("moeda") or "R$", preco_compra=x.get("preco_compra"), tipo_taxa=x.get("tipo_taxa") or "",
                               ref_forn=x.get("ref_forn") or "", neg=x.get("neg") or "", taxa=x.get("taxa"), taxa_txt=x.get("taxa_txt") or "",
                               valor_brl=x.get("valor_brl"), origem_rfa=x.get("origem_rfa") or "", cenario=x.get("cenario") or "",
                               sugerido=x.get("sugerido"), entregas=x["entregas"], preco=x["preco"], valor=x.get("valor"), deposito=x["deposito"],
                               motivo=x.get("motivo") or "", observacao=x.get("observacao") or "", motivo_fornecedor=x.get("motivo_fornecedor") or "",
                               licenca=x.get("licenca") or "", avisos=x.get("avisos") or [], demanda=x.get("demanda") or [], meses=x.get("meses") or {},
                               tipo=x.get("tipo"), status=status, erro=erro))
        pdc.total = round(sum((l["valor_brl"] if l.get("valor_brl") is not None else (l["valor"] or 0)) for l in linhas if l["status"] != "recusada"), 2)
        pdc.dados = json.dumps(dict(linhas=linhas, documento=corpo, referencia=ref, erros_checagem=r["erros"]), ensure_ascii=False, default=str)
        # histórico da decisão (mesma tabela das Ações de compra): o que o portal sugeriu, o que foi pedido, motivo e demanda
        for l in linhas:
            if l["status"] == "recusada":
                continue
            dif = l["sugerido"] and abs(l["quantidade"] - l["sugerido"]) > 1e-6 * max(1.0, l["sugerido"])
            s.add(db.CompraDecisao(usuario_id=u.id, chave=f"COMPRAR|{l['conta']}|PORTAL-{pdc.id}", carga_id=ctx.g.id, tipo="COMPRAR", item=l["item"],
                                   conta=l["conta"], sugerido=l["sugerido"], decidido=l["quantidade"],
                                   decisao="COMPRAR OUTRA QUANTIDADE" if dif else "COMPRAR COMO SUGERIDO", motivo=l["motivo"][:120],
                                   observacao=l["observacao"][:1000], fornecedor=pdc.fornecedor[:200], pc=(pdc.numero_sap or f"rascunho {pdc.id}")[:40],
                                   demanda=json.dumps(l["demanda"], ensure_ascii=False, default=str)))
        for x, l in zip(ok, linhas):
            dd = {k: v for k, v in x.items() if not k.startswith("_")}
            evento(s, u, "PC_" + {"GRAVADO NO SAP": "GRAVADO_SAP", "RASCUNHO": "RASCUNHO", "ERRO NO SAP": "ERRO_SAP"}.get(pdc.situacao, "GERADO")
                   + ("_ITEM_RECUSADO" if l["status"] == "recusada" else ""), dd, foto_insumo(ctx, x["codigo"], sug_agora.get(x["codigo"])), pedido_id=pdc.id,
                   resumo=f"{pdc.situacao} — pedido do portal nº {pdc.id}{(' / SAP ' + pdc.numero_sap) if pdc.numero_sap else ''}: {_q(l['quantidade'])} {l['um']} "
                          f"de {pdc.fornecedor}" + (f" — recusado: {l['erro']}" if l.get("erro") else ""))
        # o que virou pedido (gravado ou rascunho) já saiu do carrinho; volta com a mensagem o que o SAP recusou
        for x in ok:
            if x["codigo"] in recusados_itens or pdc.situacao == "ERRO NO SAP":
                volta(x["codigo"], x["_dados"], erro_sap_claro(recusados_itens.get(x["codigo"]) or pdc.mensagem))
        s.add(db.Auditoria(usuario_id=u.id, acao="pc_portal", detalhe=f"{pdc.situacao} PC portal {pdc.id} {pdc.fornecedor} ({fil}) "
                                                                     f"{len(linhas)} item(ns) R$ {pdc.total:.2f} {pdc.numero_sap or ''} {pdc.mensagem[:200]}"))
        s.commit()
        r.update(situacao=pdc.situacao, id=pdc.id, numero=pdc.numero_sap, mensagem=pdc.mensagem, total=pdc.total,
                 recusados=[dict(item=k.split("@")[0], mensagem="Erro ao adicionar este item. " + erro_sap_claro(v)) for k, v in recusados_itens.items()])
        resultado.append(r)
    return dict(ok=True, resultado=resultado, sap=st)


# ------------------------------------------------------------------ pedidos do portal (acompanhar), PDF e e-mail
def _instalacao(s) -> str:
    """Identificador desta instalação do portal (gerado uma vez): entra na referência do pedido no SAP, para a base de teste e a
    de produção (ou um backup restaurado) nunca confundirem os pedidos uma da outra."""
    v = db.ler_config(s, "instalacao_id", None)
    if not v:
        import secrets
        v = secrets.token_hex(3).upper()
        db.gravar_config(s, "instalacao_id", v, None)
        s.commit()
    return v


def erro_sap_claro(m: str) -> str:
    """Mensagem do SAP em português de comprador (sem 'Service Layer respondeu 400 em…')."""
    m = re.sub(r"^(O SAP recusou:\s*)?Service Layer respondeu \d+( em [^:]+)?:\s*", "", str(m or "")).strip()
    return ("O SAP recusou este item: " + m) if m else "O SAP recusou este item."


def _json_pc(p: db.PedidoCompraPortal, s, curto=False) -> dict:
    uu = s.get(db.Usuario, p.usuario_id) if p.usuario_id else None
    envios = [dict(quando=e.quando.isoformat(timespec="minutes"), por=(s.get(db.Usuario, e.usuario_id).nome if e.usuario_id else ""), para=e.para,
                   copia=e.copia, ok=e.ok, mensagem=e.mensagem)
              for e in s.scalars(select(db.EnvioPedidoCompra).where(db.EnvioPedidoCompra.pedido_id == p.id).order_by(db.EnvioPedidoCompra.id.desc()))]
    d = json.loads(p.dados or "{}")
    out = dict(id=p.id, criado_em=p.criado_em.isoformat(timespec="minutes"), por=uu.nome if uu else "", fornecedor=p.fornecedor,
               cod_fornecedor=p.cod_fornecedor, filial=p.filial, situacao=p.situacao, numero=p.numero_sap, total=p.total, mensagem=p.mensagem,
               n_itens=len(d.get("linhas") or []), n_recusados=sum(1 for l in d.get("linhas") or [] if l.get("status") == "recusada"), enviado=next((e for e in envios if e["ok"]), None), envios=envios)
    if not curto:
        out.update(linhas=d.get("linhas") or [], referencia=d.get("referencia"), erros_checagem=d.get("erros_checagem") or [])
    return out


def _pc_visivel(p: db.PedidoCompraPortal, u, s) -> bool:
    if u.perfil in ("ADMIN", "GESTOR", "PCP", "COMPRADOR"):
        return True
    # planejador: só a carteira dele (mesmo com acesso geral) — igual ao resto do Portal de Compras
    nomes = {c.nome for c in (u.clientes or []) if c.ativo} if u.perfil == "PLANEJADOR" else {c.nome for c in clientes_permitidos(u, s)}
    nomes.discard(LIPSON)
    donos = {l.get("dono") for l in json.loads(p.dados or "{}").get("linhas") or []}
    return bool(donos) and donos <= nomes


@router.get("/api/portal-compras/pedidos")
def pedidos(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    lst = [_json_pc(p, s) for p in s.scalars(select(db.PedidoCompraPortal).order_by(db.PedidoCompraPortal.id.desc()).limit(500)) if _pc_visivel(p, u, s)]
    ctx = Ctx(u, s)
    cal = []
    if ctx.g is not None:                 # calendário de entregas das próximas 8 semanas (todos os PCs em aberto visíveis)
        ini = ctx.d_hoje - dt.timedelta(days=ctx.d_hoje.weekday())
        sem = defaultdict(lambda: dict(pcs=set(), itens=0, atrasados=0))
        for p in ctx.out["pedidos"]["todos"]:
            dono = (ctx.ins.get(p["codigo"]) or {}).get("dono") or ""
            if not ctx.ve(dono) or not p.get("data"):
                continue
            dd = dt.date.fromisoformat(p["data"])
            k = max(0, (dd - ini).days // 7)
            if k > 8:
                continue
            sem[k]["pcs"].add(str(p["numero"]))
            sem[k]["itens"] += 1
            sem[k]["atrasados"] += 1 if dd < ctx.d_hoje else 0
        for k in range(9):
            x = sem.get(k) or dict(pcs=set(), itens=0, atrasados=0)
            ini_k = ini + dt.timedelta(days=7 * k)
            cal.append(dict(semana=ini_k.isoformat(), rotulo=("Atrasados e esta semana" if k == 0 else f"{_br(ini_k.isoformat())[:5]} a {_br((ini_k + dt.timedelta(days=6)).isoformat())[:5]}"),
                            pcs=len(x["pcs"]), itens=x["itens"], atrasados=x["atrasados"]))
    return dict(pedidos=lst, calendario=cal, email=_email_status(s), sap=sap_gravar.status_criar(s, "PC"))


def _email_status(s) -> dict:
    from . import emailer
    c = emailer.config(s)
    ok = bool(c.get("ativo") and c.get("servidor"))
    return dict(ativo=ok, motivo="" if ok else "O envio de e-mail está desligado (Conexão SAP e E-mail → E-mail). O PDF pode ser baixado e enviado pelo Outlook.")


def pdf_pc(p: db.PedidoCompraPortal, s) -> bytes:
    from . import pdf_simples as P
    d = json.loads(p.dados or "{}")
    uu = s.get(db.Usuario, p.usuario_id) if p.usuario_id else None
    pdf = P.Pdf()
    W, H = P.A4
    rasc = p.situacao != "GRAVADO NO SAP"

    def topo(pag):
        pdf.retangulo(0, H - 8, W, 8, P.VINHO)
        pdf.logo(40, H - 66, 130)
        pdf.texto(W - 40, H - 40, "PEDIDO DE COMPRA", 15, True, P.VINHO, fonte="F3", alinhar="dir")
        pdf.texto(W - 40, H - 56, (f"Nº {p.numero_sap} (SAP)" if p.numero_sap else f"RASCUNHO Nº {p.id} — NÃO GRAVADO NO SAP"), 10, True,
                  P.CINZA if not rasc else (0.69, 0.23, 0.18), alinhar="dir")
        pdf.linha(40, H - 72, W - 40, H - 72, P.VINHO, 1)
        pdf.texto(40, 28, "Lipson Indústria Cosmética · Portal de Compras", 7.5, cor=P.CLARO)
        pdf.texto(W - 40, 28, f"página {pag}", 7.5, cor=P.CLARO, alinhar="dir")

    topo(1)
    y = H - 92
    fil = {"A": "Lipson Matriz (fábrica A)", "B": "Lipson Filial (fábrica B)"}.get(p.filial, p.filial or "")
    blocos = [("Fornecedor", f"{p.fornecedor} ({p.cod_fornecedor})"), ("Entregar em", fil),
              ("Data do pedido", _br(p.criado_em.date().isoformat())), ("Comprador", (uu.nome if uu else "") + (f" · {uu.email}" if uu and uu.email else ""))]
    for k, v in blocos:
        pdf.texto(40, y, k, 8, True, P.CINZA)
        pdf.texto(140, y, v, 9)
        y -= 14
    y -= 6
    cols = [("Item", 40, 70), ("Descrição", 110, 190), ("Entrega", 300, 55), ("Qtd", 355, 60), ("UM", 415, 30), ("Preço un.", 445, 55), ("Total", 500, 55)]

    def cab_tab(y):
        pdf.retangulo(40, y - 4, W - 80, 15, P.VINHO)
        for t, x, w in cols:
            pdf.texto(x + 2 if t not in ("Qtd", "Preço un.", "Total") else x + w - 2, y + 1, t, 8, True, P.BRANCO,
                      alinhar="dir" if t in ("Qtd", "Preço un.", "Total") else "esq")
        return y - 16

    def n(v, c=2):
        return f"{v:,.{c}f}".replace(",", "X").replace(".", ",").replace("X", ".") if isinstance(v, (int, float)) else ""

    y = cab_tab(y)
    pag, zebra, total = 1, False, 0.0
    totais: dict = {}
    for l in d.get("linhas") or []:
        if l.get("status") == "recusada":
            continue
        for e_ in l.get("entregas") or []:
            desc = P.quebra(l.get("descricao") or "", 7.5, 186)
            alt = 11 * max(1, len(desc[:3]))
            if y - alt < 120:
                pdf.nova_pagina()
                pag += 1
                topo(pag)
                y = cab_tab(H - 92)
            if zebra:
                pdf.retangulo(40, y - alt + 8, W - 80, alt, P.FUNDO)
            zebra = not zebra
            fat = float(l.get("fator_compra") or 1.0)          # o PDF mostra o que foi para o SAP: unidade de COMPRA
            v = (e_["quantidade"] or 0) * (l.get("preco") or 0)
            moe = l.get("moeda") or "R$"
            totais[moe] = totais.get(moe, 0.0) + v
            total += v
            if l.get("ref_forn"):
                desc = (desc[:2] + [f"Ref. fornecedor: {l['ref_forn']}"])
                alt = 11 * max(1, len(desc[:3]))
            pdf.texto(42, y, l["item"], 7.5)
            for k, t in enumerate(desc[:3]):
                pdf.texto(112, y - 11 * k, t, 7.5)
            pdf.texto(302, y, _br(e_["data"]), 7.5)
            pdf.texto(413, y, n((e_["quantidade"] or 0) / fat, 3).rstrip("0").rstrip(","), 7.5, alinhar="dir")
            pdf.texto(417, y, (l.get("um_compra") or l.get("um") or "")[:6], 7.5)
            pdf.texto(498, y, ("" if moe == "R$" else moe + " ") + n(float(l.get("preco_compra") or 0) or (l.get("preco") or 0) * fat, 4), 7.5, alinhar="dir")
            pdf.texto(553, y, n(v), 7.5, alinhar="dir")
            y -= alt
    pdf.linha(40, y + 4, W - 40, y + 4, P.VINHO, 0.8)
    for k_, (moe, tv) in enumerate(sorted(totais.items()) or [("R$", 0.0)]):
        pdf.texto(470, y - 10 - 14 * k_, "Total do pedido" + ("" if len(totais) <= 1 else f" ({moe})"), 9, True, P.CINZA, alinhar="dir")
        pdf.texto(553, y - 10 - 14 * k_, f"{moe} " + n(tv), 10, True, P.VINHO, alinhar="dir")
    y -= 34 + 14 * max(0, len(totais) - 1)
    taxas_ = sorted({(l.get("moeda"), l.get("tipo_taxa")) for l in d.get("linhas") or [] if l.get("moeda") and not ci.eh_real(l.get("moeda"))})
    for moe, tt in taxas_:
        for ln in P.quebra(f"Preço em {moe}: conversão pela {ci.NOME_TAXA.get(str(tt or ''), 'taxa combinada')} (tipo de taxa {tt or '—'}).", 8, W - 80):
            pdf.texto(40, y, ln, 8, cor=P.CINZA)
            y -= 11
    obs = [l.get("observacao") for l in d.get("linhas") or [] if l.get("observacao")]
    textos = ["Entregar no endereço da fábrica indicada acima, com nota fiscal citando o número deste pedido.",
              "Insumo controlado: enviar junto a documentação exigida pela licença (Polícia Federal / Polícia Civil / Exército)." if any(
                  l.get("licenca") for l in d.get("linhas") or []) else "",
              "Dúvidas sobre este pedido: responder a este e-mail ou falar com o comprador."] + [f"Observação: {o}" for o in obs[:4]]
    for t in [t for t in textos if t]:
        for ln in P.quebra(t, 8, W - 80):
            if y < 60:
                pdf.nova_pagina()
                pag += 1
                topo(pag)
                y = H - 92
            pdf.texto(40, y, ln, 8, cor=P.CINZA)
            y -= 11
    if rasc:
        pdf.texto(W / 2, 80, "RASCUNHO — este pedido ainda não foi gravado no SAP. Não enviar ao fornecedor.", 9, True, (0.69, 0.23, 0.18), alinhar="centro")
    return pdf.gerar()


@router.get("/api/portal-compras/pedidos/{pid}")
def pedido(pid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    p = s.get(db.PedidoCompraPortal, pid)
    if p is None or not _pc_visivel(p, u, s):
        raise HTTPException(404, "Pedido não encontrado.")
    return _json_pc(p, s)


@router.get("/api/portal-compras/pedidos/{pid}/pdf")
def pedido_pdf(pid: int, u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    p = s.get(db.PedidoCompraPortal, pid)
    if p is None or not _pc_visivel(p, u, s):
        raise HTTPException(404, "Pedido não encontrado.")
    nome = f"Pedido_de_compra_{p.numero_sap or 'rascunho_' + str(p.id)}_{re.sub(r'[^A-Za-z0-9]+', '_', _norm(p.fornecedor))[:30]}.pdf"
    return Response(pdf_pc(p, s), media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (nome, quote(nome))})


_EMAIL = re.compile(r"^[^@\s,;]+@[^@\s,;]+\.[^@\s,;]+$")


def _pode_mexer_pc(p: db.PedidoCompraPortal, u, s):
    ctx_ = Ctx(u, s)
    for dono in {l.get("dono") or "" for l in json.loads(p.dados or "{}").get("linhas") or []}:
        pode, porque = ctx_.compra(dono)
        if not pode:
            raise HTTPException(403, porque)


@router.post("/api/portal-compras/pedidos/{pid}/email")
def pedido_email(pid: int, d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{para, copia?, mensagem?} — envia o PDF do PC ao fornecedor e grava quem enviou, para quem, dia e hora. Só PC
    gravado no SAP (rascunho não vai para o fornecedor)."""
    from . import emailer
    _pode(u)
    if u.perfil not in COMPRA:
        raise HTTPException(403, "Seu perfil só consulta o Portal de Compras.")
    p = s.get(db.PedidoCompraPortal, pid)
    if p is None or not _pc_visivel(p, u, s):
        raise HTTPException(404, "Pedido não encontrado.")
    _pode_mexer_pc(p, u, s)
    if p.situacao != "GRAVADO NO SAP":
        raise HTTPException(400, "Só o pedido gravado no SAP vai para o fornecedor (este é " + p.situacao.lower() + ").")
    para = [x.strip() for x in re.split(r"[;,]", str(d.get("para") or "")) if x.strip()]
    copia = [x.strip() for x in re.split(r"[;,]", str(d.get("copia") or "")) if x.strip()]
    if not para:
        raise HTTPException(400, "Informe o e-mail do fornecedor.")
    from email.utils import parseaddr
    if len(para) + len(copia) > 10 or not all(_EMAIL.match(x) and parseaddr(x)[1] == x and '"' not in x and "'" not in x and "[" not in x for x in para + copia):
        raise HTTPException(400, "E-mail inválido (use vírgula ou ponto e vírgula entre os endereços; até 10).")
    st = _email_status(s)
    assunto = f"Pedido de compra Lipson nº {p.numero_sap} — {p.fornecedor}"[:300]
    env = db.EnvioPedidoCompra(pedido_id=p.id, usuario_id=u.id, para=", ".join(para), copia=", ".join(copia), assunto=assunto)
    s.add(env)
    if not st["ativo"]:
        env.ok, env.mensagem = False, st["motivo"]
        s.commit()
        raise HTTPException(400, st["motivo"])
    c = emailer.config(s, com_senha=True)
    msg = str(d.get("mensagem") or "").strip()[:3000]
    import html as _h
    corpo = (f'<div style="font-family:Arial,sans-serif;color:#2E2A2A;max-width:720px">'
             f'<div style="background:#7E3331;color:#FFF8F5;padding:10px 14px;font-size:16px">Lipson Indústria Cosmética · Pedido de compra</div>'
             f'<p>Prezados,</p><p>Segue anexo o pedido de compra nº <b>{_h.escape(p.numero_sap)}</b>. Por favor, confirmem o recebimento e as datas de entrega.</p>'
             + (f'<p>{_h.escape(msg).replace(chr(10), "<br>")}</p>' if msg else "")
             + f'<p>Atenciosamente,<br>{_h.escape(u.nome)}<br>Lipson Indústria Cosmética</p></div>')
    txt = f"Prezados,\n\nSegue anexo o pedido de compra nº {p.numero_sap}. Por favor, confirmem o recebimento e as datas de entrega.\n\n{msg}\n\nAtenciosamente,\n{u.nome}\nLipson Indústria Cosmética"
    try:
        emailer.enviar(c, para, assunto, corpo, txt, copia=copia + ([u.email] if u.email and u.email not in copia else []),
                       anexos=[(f"Pedido_de_compra_{p.numero_sap}.pdf", pdf_pc(p, s), "application/pdf")], responder_para=u.email or None)
        env.ok, env.mensagem = True, "enviado"
    except Exception as e:                           # noqa: BLE001
        env.ok, env.mensagem = False, str(e)[:500]
    s.add(db.Auditoria(usuario_id=u.id, acao="pc_email", detalhe=f"{'OK' if env.ok else 'ERRO'} PC {p.numero_sap} para {env.para} {env.mensagem[:200]}"))
    for l in json.loads(p.dados or "{}").get("linhas") or []:
        evento(s, u, "PC_EMAIL" if env.ok else "PC_EMAIL_ERRO", dict(l, codigo=l.get("conta"), fornecedor=p.fornecedor), pedido_id=p.id,
               resumo=f"PC {p.numero_sap} enviado para {env.para}" if env.ok else f"envio do PC {p.numero_sap} falhou: {env.mensagem[:200]}")
    s.commit()
    if not env.ok:
        raise HTTPException(502, "Não consegui enviar o e-mail: " + env.mensagem)
    return dict(ok=True, envio=dict(quando=env.quando.isoformat(timespec="minutes"), por=u.nome, para=env.para, copia=env.copia))


@router.post("/api/portal-compras/pedidos/{pid}/cancelar")
def pedido_cancelar(pid: int, d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """Cancela um RASCUNHO do portal (o PC gravado no SAP se cancela no SAP). Motivo obrigatório; nada é apagado."""
    _pode(u)
    p = s.get(db.PedidoCompraPortal, pid)
    if p is None or not _pc_visivel(p, u, s):
        raise HTTPException(404, "Pedido não encontrado.")
    if p.usuario_id != u.id and u.perfil != "ADMIN":
        raise HTTPException(403, "Só quem gerou o rascunho (ou o Administrador) cancela.")
    _pode_mexer_pc(p, u, s)
    if p.situacao != "RASCUNHO":
        raise HTTPException(400, "Só rascunho se cancela pelo portal. Pedido gravado no SAP: cancelar no SAP (a próxima carga traz a mudança).")
    motivo = str(d.get("motivo") or "").strip()
    if not motivo:
        raise HTTPException(400, "Informe o motivo do cancelamento.")
    p.situacao, p.mensagem = "CANCELADO", f"Cancelado por {u.nome} em {dt.datetime.now():%d/%m/%Y %H:%M}: {motivo[:300]}"
    for dcs in s.scalars(select(db.CompraDecisao).where(db.CompraDecisao.pc == f"rascunho {p.id}")):
        dcs.pc = f"rascunho {p.id} (cancelado)"[:40]
        dcs.observacao = ((dcs.observacao or "") + f" — rascunho cancelado: {motivo[:200]}")[:1000]
    s.add(db.Auditoria(usuario_id=u.id, acao="pc_portal", detalhe=f"cancelou rascunho {p.id}: {motivo[:200]}"))
    for l in json.loads(p.dados or "{}").get("linhas") or []:
        evento(s, u, "PC_CANCELADO", dict(l, codigo=l.get("conta"), fornecedor=p.fornecedor, motivo=motivo[:120]), pedido_id=p.id,
               resumo=f"rascunho nº {p.id} cancelado: {motivo[:300]}")
    s.commit()
    return _json_pc(p, s)


# ------------------------------------------------------------------ fornecedores (desempenho, licenças, contato)
@router.get("/api/portal-compras/fornecedores")
def fornecedores(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    ctx = Ctx(u, s)
    if ctx.g is None:
        return dict(existe=False)
    pont = cdd.pontualidade(ctx.cd)
    abertos = defaultdict(lambda: dict(pcs=set(), atrasados=set(), valor=0.0, itens=set()))
    precos = (ctx.e or {}).get("precos_pc") or {}
    nome_cod = {}
    for p in ctx.cd.get("pcs") or []:
        if p.get("cod_fornecedor"):
            nome_cod.setdefault(p["fornecedor"], p["cod_fornecedor"])
    for p in ctx.out["pedidos"]["todos"]:
        dono = (ctx.ins.get(p["codigo"]) or {}).get("dono") or ""
        if not ctx.ve(dono):
            continue
        cod = nome_cod.get(p.get("fornecedor") or "") or p.get("fornecedor") or "?"
        a = abertos[cod]
        a["pcs"].add(str(p["numero"]).split("/")[0])
        a["itens"].add(p["codigo"].split("@")[0])
        if p.get("data") and p["data"] < ctx.hoje:
            a["atrasados"].add(str(p["numero"]).split("/")[0])
        pr = precos.get(f"{p['codigo']}|{p['numero']}")
        if pr:
            a["valor"] += pr * (p.get("quantidade") or 0)
    rows = []
    for cod, f in (ctx.cd.get("fornecedores") or {}).items():
        a = abertos.get(cod) or dict(pcs=set(), atrasados=set(), valor=0.0, itens=set())
        pt = pont.get(cod) or pont.get(f["nome"]) or {}
        lic = []
        for l in cdd.LICENCAS:
            v = (f.get("licencas") or {}).get(l)
            if v:
                lic.append(dict(licenca=l, vence=v, vencida=v < ctx.hoje, vence_30=ctx.hoje <= v <= (ctx.d_hoje + dt.timedelta(days=30)).isoformat()))
        if not ctx.todos and not a["pcs"]:
            continue
        rows.append(dict(cod=cod, nome=f["nome"], email=f.get("email") or "", ativo=f.get("ativo", True), cliente_fornecedor=bool(f.get("grupo")),
                         pcs_abertos=len(a["pcs"]), pcs_atrasados=len(a["atrasados"]), itens=len(a["itens"]), valor_aberto=round(a["valor"], 2),
                         recebimentos=pt.get("recebimentos", 0), no_prazo_pct=pt.get("no_prazo_pct"), atraso_medio=pt.get("atraso_medio"),
                         licencas=lic, sem_cadastro=bool(f.get("sem_cadastro"))))
    rows.sort(key=lambda r: (-r["pcs_atrasados"], -r["pcs_abertos"], r["nome"]))
    return dict(existe=True, hoje=ctx.hoje, fornecedores=rows, tem_cadastro=ctx.cd.get("tem_fornecedores"), tem_homologada=ctx.cd.get("tem_homologada"))


# ------------------------------------------------------------------ regras de fornecedor e parâmetros
@router.get("/api/portal-compras/regras")
def regras_ler(u=Depends(usuario_atual), s=Depends(get_db)):
    _pode(u)
    return dict(regras=regras(s), parametros=params(s), edita=u.perfil in EDITA_REGRAS, padrao_parametros=PARAM_PADRAO)


@router.put("/api/portal-compras/regras")
def regras_gravar(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{regras:[...], parametros:{...}} — só Administrador e Gestor. Cada mudança fica na auditoria."""
    if u.perfil not in EDITA_REGRAS:
        raise HTTPException(403, "Só o Gestor ou o Administrador alteram as regras de fornecedor.")
    if not isinstance(d, dict) or not isinstance(d.get("regras"), list):
        raise HTTPException(400, "Envie a lista completa de regras (campo 'regras') — nada foi alterado.")
    if len(d["regras"]) > 200:
        raise HTTPException(400, "No máximo 200 regras.")
    if not isinstance(d.get("parametros", {}), dict):
        raise HTTPException(400, "Parâmetros inválidos.")
    novas = []
    for k, r in enumerate(d["regras"]):
        if not isinstance(r, dict):
            raise HTTPException(400, f"Regra {k + 1} inválida.")
        if not isinstance(r.get("itens") or [], list):
            raise HTTPException(400, f"Regra {k + 1}: itens deve ser uma lista de códigos.")
        nome = str(r.get("nome") or "").strip()[:80]
        forn = str(r.get("fornecedor") or "").strip()[:80]
        if not nome or not forn:
            raise HTTPException(400, f"Regra {k + 1}: informe o nome e o fornecedor.")
        tipo = str(r.get("tipo") or "SEMPRE").upper()
        if tipo not in ("SEMPRE", "PODE"):
            raise HTTPException(400, f"Regra {k + 1}: tipo deve ser SEMPRE ou PODE.")
        itens = [str(x).strip().upper()[:40] for x in (r.get("itens") or []) if str(x).strip()][:200]
        at = r.get("ativo", True)
        x = dict(id=k + 1, ativo=(at is True or str(at).strip().lower() in ("true", "1", "sim", "s")), nome=nome, tipo=tipo, itens=itens, descricao=str(r.get("descricao") or "").strip()[:200],
                 fornecedor_atual=str(r.get("fornecedor_atual") or "").strip()[:80], fornecedor_atual_nao=str(r.get("fornecedor_atual_nao") or "").strip()[:80],
                 fornecedor=forn, observacao=str(r.get("observacao") or "").strip()[:300])
        if not (x["itens"] or x["descricao"] or x["fornecedor_atual"]):
            raise HTTPException(400, f"Regra {k + 1}: diga quando ela vale (itens, palavras da descrição ou fornecedor atual).")
        novas.append(x)
    p = params(s)
    pd_ = d.get("parametros") or {}
    from .gravacao import num
    if "dias_uteis_urgente" in pd_:
        p["dias_uteis_urgente"] = int(num(pd_["dias_uteis_urgente"], "dias úteis da compra urgente", 1, 60))
    if "dias_op_antiga" in pd_:
        p["dias_op_antiga"] = int(num(pd_["dias_op_antiga"], "dias para pedido/OP antigo", 7, 720))
    if "dias_carga_velha" in pd_:
        p["dias_carga_velha"] = int(num(pd_["dias_carga_velha"], "dias para avisar carga velha", 1, 30))
    if "fora_prefixos" in pd_:
        if not isinstance(pd_["fora_prefixos"], list):
            raise HTTPException(400, "Fora da sugestão: lista de começos de código (ex.: [\"EM\"]).")
        p["fora_prefixos"] = [str(x).strip().upper()[:6] for x in (pd_["fora_prefixos"] or []) if str(x).strip()][:10]
    if "feriados" in pd_:
        if not isinstance(pd_["feriados"], list):
            raise HTTPException(400, "Feriados: lista de datas.")
        fs = []
        for x in (pd_["feriados"] or [])[:60]:
            from .gravacao import data_ok
            fs.append(data_ok(x, "o feriado", atras=400).isoformat())
        p["feriados"] = sorted(set(fs))
    if "fora_so_lipson" in pd_:
        p["fora_so_lipson"] = bool(pd_["fora_so_lipson"])
    if "meses_max_cobertura" in pd_:
        p["meses_max_cobertura"] = int(num(pd_["meses_max_cobertura"], "meses de consumo para comprar a mais", 1, 24))
    if "economia_min_valor" in pd_:
        p["economia_min_valor"] = float(num(pd_["economia_min_valor"], "economia mínima (R$)", 0, 10_000_000))
    if "economia_min_pct" in pd_:
        p["economia_min_pct"] = float(num(pd_["economia_min_pct"], "economia mínima (%)", 0, 90))
    if "folga_entrega_dias" in pd_:
        p["folga_entrega_dias"] = int(num(pd_["folga_entrega_dias"], "dias antes da necessidade para a entrega", 0, 60))
    if "antecipar_aviso_dias" in pd_:
        p["antecipar_aviso_dias"] = int(num(pd_["antecipar_aviso_dias"], "dias de antecipação de PC para avisar", 0, 365))
    if "janela_entrega_dias" in pd_:
        p["janela_entrega_dias"] = int(num(pd_["janela_entrega_dias"], "janela para juntar entregas (dias)", 1, 31))
    db.gravar_config(s, "compras_regras", novas, u.id)
    db.gravar_config(s, "compras_param", p, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="compras_regras", detalhe=json.dumps(dict(regras=novas, parametros=p), ensure_ascii=False)[:4000]))
    s.commit()
    return dict(ok=True, regras=novas, parametros=p)
