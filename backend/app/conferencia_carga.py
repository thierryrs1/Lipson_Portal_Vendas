"""CONFERÊNCIA AUTOMÁTICA DEPOIS DE CADA CARGA SAP (WEB48 — pedido do Guilherme, 08/12/2026).

Contas rápidas, refeitas por fora do cálculo, que têm de fechar em toda carga. Se alguma não fecha, o PCP, o Gestor e o
Administrador recebem um aviso ("Conferência da carga") com o que não bateu. O resultado fica em config
`conferencia_carga` e aparece na Validação da Carga SAP. Só leitura: não muda nada.

Regras:
  1. Pedidos de compra: a soma dos PCs em aberto do insumo = "pedidos em aberto" do insumo.
  2. Saldo final do insumo = disponível + pedidos em aberto − necessidade da carteira.
  3. Compra do insumo: a soma do que cada PA manda comprar = o total do plano de compra do insumo.
  4. PA com o material em casa não pode ter insumo faltando.
  5. Previsão de entrega de PA a produzir não pode ser antes da data-base (menos a linha programada pelo PCP com a data já
     passada: a previsão é a data programada e o PCP recebe o aviso PROGRAMAÇÃO VENCIDA).
  6. Disponível do insumo não pode passar da soma dos lotes disponíveis (estoque sem lote na carga).
  7. Lote com validade antes da data-base não pode contar como disponível.
  8. Valor do PA não pode ser negativo.
  9 a 13 (WEB51). Conferência independente do cálculo (app/confere_calculo.py): total de cada insumo, extrato do insumo
     unidade a unidade na ordem da fila, limites de falta e compra, previsão de entrega e fila pela data.
"""
from __future__ import annotations

import datetime as dt
import json
from collections import defaultdict

TOL = 1e-3
CHAVE = "conferencia_carga"


def conferir(out: dict, e: dict) -> dict:
    achados, n = [], 0
    hoje = str(out.get("hoje") or "")[:10]

    def ach(regra: int, texto: str):
        if len(achados) < 200:
            achados.append(dict(regra=regra, texto=texto))
    ins = [i for i in out.get("insumos") or [] if not i.get("ignorado")]
    pcs = defaultdict(float)
    for p in (out.get("pedidos") or {}).get("todos") or []:
        pcs[p.get("codigo")] += float(p.get("quantidade") or 0)
    comp = defaultdict(float)
    for p in out.get("painel") or []:
        for x in p.get("insumos") or []:
            comp[x["codigo"]] += float(x.get("comprar") or 0)
    lotes = defaultdict(float)
    tem_lotes = bool(e.get("estoque_lotes"))
    for l in e.get("estoque_lotes") or []:
        n += 1
        if l.get("situacao") == "DISPONÍVEL":
            lotes[l["conta"]] += float(l.get("qtd") or 0)
            if l.get("validade") and str(l["validade"])[:10] < hoje:
                ach(7, f"{l['item']} lote {l.get('lote') or '—'} venceu em {_br(l['validade'])} e está contando como disponível")
    for i in ins:
        c = i["codigo"]
        nome = f"{c.split('@')[0]} {(i.get('descricao') or '').split(' [estoque ')[0]}".strip()
        n += 4
        if abs(pcs.get(c, 0.0) - float(i.get("pedidos_abertos") or 0)) > TOL:
            ach(1, f"{nome}: PCs em aberto somam {_q(pcs.get(c, 0.0))}, o insumo mostra {_q(i.get('pedidos_abertos'))}")
        sf = float(i.get("disponivel") or 0) + float(i.get("pedidos_abertos") or 0) - float(i.get("necessidade_total") or 0)
        if abs(sf - float(i.get("saldo_final") or 0)) > TOL:
            ach(2, f"{nome}: saldo final deveria ser {_q(sf)}, está {_q(i.get('saldo_final'))}")
        plano = sum(float(((st.get("comprar") or {}).get("quantidade")) or 0) for st in (i.get("plano") or {}).get("passos") or [])
        if abs(plano - comp.get(c, 0.0)) > max(TOL, 1e-6 * abs(plano)):
            ach(3, f"{nome}: os PAs mandam comprar {_q(comp.get(c, 0.0))}, o plano de compra soma {_q(plano)}")
        if tem_lotes and float(i.get("disponivel") or 0) > lotes.get(c, 0.0) + max(TOL, 1e-6 * lotes.get(c, 0.0)):
            ach(6, f"{nome}: disponível {_q(i.get('disponivel'))} é maior que os lotes disponíveis na carga ({_q(lotes.get(c, 0.0))})")
    for p in out.get("painel") or []:
        if p.get("op_granel"):
            continue
        n += 3
        ped = str(p.get("pedido_cliente") or "").split(" · ")[-1]
        rot = f"{p.get('cliente') or ''} · pedido {ped or '—'} ({p.get('pa')})"
        if p.get("material_em_casa") and any(float(x.get("falta") or 0) > 1e-6 for x in p.get("insumos") or []):
            ach(4, f"{rot}: material em casa, mas há insumo faltando")
        # linha programada pelo PCP: a previsão É a data programada (regra de 03/12) — programação vencida tem aviso próprio
        # (PROGRAMAÇÃO VENCIDA, para o PCP), não é erro da carga
        prog_venc = bool(p.get("data_programada")) and str(p.get("data_programada"))[:10] == str(p.get("previsao"))[:10]
        if p.get("previsao") and str(p["previsao"])[:10] < hoje and not prog_venc and (p.get("situacao") or "") not in ("PRODUZIDO", "PRODUZINDO", "REPROVADO"):
            ach(5, f"{rot}: previsão {_br(p['previsao'])} antes da data-base")
        if float(p.get("valor") or 0) < 0:
            ach(8, f"{rot}: valor negativo")
    try:                                   # WEB51: conferência independente do cálculo (regras 9 a 13)
        from . import confere_calculo
        r = confere_calculo.conferir(out)
        n += r["conferencias"]
        for a in r["achados"]:
            ach(a["regra"], a["texto"])
    except Exception as ex:                # a conferência nunca derruba a carga, mas avisa
        ach(9, f"a conferência do cálculo não rodou: {ex}")
    return dict(conferencias=n, achados=achados, n_achados=len(achados))


def rodar(s, imp) -> dict:
    """Roda depois da carga e grava o resultado (config `conferencia_carga`)."""
    from . import db, servico
    g, e, _c = servico.base_da_carga(imp, s)
    out = servico.calculo_global(imp, s)
    r = conferir(out, e or {})
    r.update(carga_id=g.id if g is not None else imp.id, data_base=(g.data_base.isoformat() if g is not None and g.data_base else None),
             quando=dt.datetime.now().isoformat(timespec="minutes"))
    cfg = s.get(db.Config, CHAVE)
    if cfg is None:
        s.add(db.Config(chave=CHAVE, valor=json.dumps(r, ensure_ascii=False)))
    else:
        cfg.valor = json.dumps(r, ensure_ascii=False)
    s.commit()
    return r


def ultima(s) -> dict | None:
    from . import db
    cfg = s.get(db.Config, CHAVE)
    try:
        return json.loads(cfg.valor) if cfg and cfg.valor else None
    except ValueError:
        return None


def _q(v) -> str:
    t = f"{float(v or 0):,.3f}".rstrip("0").rstrip(".")
    return t.replace(",", "X").replace(".", ",").replace("X", ".")


def _br(v) -> str:
    try:
        return dt.date.fromisoformat(str(v)[:10]).strftime("%d/%m/%Y")
    except ValueError:
        return str(v or "")
