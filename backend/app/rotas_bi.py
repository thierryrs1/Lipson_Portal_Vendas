"""DASHBOARD GERENCIAL (BI) e INSUMOS LIPSON.

* /api/bi/dados — uma linha por linha da carteira (todos os clientes que o usuário vê) com tudo o que o dashboard
  filtra e soma: cliente, tipo de produto, mês, valor, situação do material, programação, faturado e metas.
  Os filtros e somas são feitos na tela (rápido, como um BI).
* /api/bi/metas — meta de faturamento (padrão + por mês), editável pela diretoria/gestores.
* /api/bi/tipos — palavras-chave do tipo de produto (quando o cadastro do item no SAP não traz o tipo).
* /api/bi/exportar — devolve em Excel as tabelas que estão na tela.
* /api/insumos-lipson — carteira de insumos da Lipson (estoque cujo dono é a Lipson) somando todos os clientes,
  com o R$ de faturamento que cada insumo trava e o material que cada cliente precisa enviar.
"""
from __future__ import annotations

import datetime as dt
import io
import re
import unicodedata
from collections import defaultdict
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, HTTPException
from fastapi.responses import Response
from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter
from openpyxl.worksheet.table import Table, TableStyleInfo
from sqlalchemy import delete, select

from . import db, limpa, servico, tipos_produto
from .auth import get_db, usuario_atual
from .rotas_gestor import classe_mes, dia_corte, grupo_pa
from .rotas_pcp import _linhas, historico, status_programacao

router = APIRouter()
EDITA_METAS = ("ADMIN", "GESTOR")
EDITA_CORTE = ("ADMIN", "GESTOR", "PCP")
VE_INSUMOS_LIPSON = ("ADMIN", "PCP", "GESTOR", "COMPRADOR", "PLANEJADOR", "COMERCIAL")
VINHO = "7E3331"


def _limpa_prod(p: str) -> str:
    return re.sub(r"^\[[^\]]*\] ", "", p or "")


def _limpa_ped(p: str) -> str:
    return p.split(" · ", 1)[1] if " · " in (p or "") else (p or "")


def _metas(s) -> dict:
    m = {x.mes: x.valor for x in s.scalars(select(db.Meta))}
    return dict(padrao=m.pop("PADRAO", 0.0), meses=m)


@router.get("/api/bi/dados")
def dados(u=Depends(usuario_atual), s=Depends(get_db)):
    linhas = _linhas(u, s)
    hoje = dt.date.fromisoformat(linhas[0]["hoje"]) if linhas else dt.date.today()
    regras = tipos_produto.regras(s)
    from .rotas_familias import cadastro_e_familias
    _cad, fam_pa = cadastro_e_familias(s)                     # WEB52: família pelo cadastro do item no SAP
    hist = historico({l["cliente_id"] for l in linhas}, s)
    corte = dia_corte(s)
    out = []
    for l in linhas:
        prod = _limpa_prod(l.get("produto"))
        tipo, origem = tipos_produto.classificar(l.get("descricao_pa") or prod, l.get("tipo_produto_sap") or "", regras)
        if (fam_pa.get(l["pa"]) or {}).get("origem") == "CADASTRO":
            tipo, origem = fam_pa[l["pa"]]["rotulo"], "SAP"
        st, dias = status_programacao(l, hoje)
        classe, motivo = classe_mes(l, corte)
        chave = (l["cliente_id"], l["pa"], l["pedido_cliente"] or "", dt.date.fromisoformat(l["entrega_pdv"]) if l["entrega_pdv"] else None, l["ocorrencia"])
        out.append(dict(cid=l["cliente_id"], iid=l["importacao_id"], ordem=l["ordem_pa"], cliente=l["cliente_nome"], pa=l["pa"], produto=prod,
                        tipo=tipo, tipo_origem=origem, pedido=_limpa_ped(l.get("pedido_cliente")), entrega=l.get("entrega_considerada"),
                        # carteira ATRASADA (entrega em mês anterior, sem nota) conta no mês atual (Guilherme, 04/12/2026)
                        mes=max((l.get("entrega_considerada") or "")[:7], hoje.strftime("%Y-%m")) if l.get("entrega_considerada") else "",
                        mes_entrega=(l.get("entrega_considerada") or "")[:7],
                        atrasada=bool(l.get("entrega_considerada")) and (l.get("entrega_considerada") or "")[:7] < hoje.strftime("%Y-%m"),
                        previsao=l.get("previsao"), valor=l.get("valor") or 0.0,
                        quantidade=l.get("quantidade") or 0, material=grupo_pa(l), classe=classe, risco_motivo=motivo, situacao=l.get("situacao"), pcp=l.get("pcp"),
                        material_completo_em=l.get("material_completo_em"), material_em_casa=l.get("material_em_casa"),
                        pc_atrasado=bool(l.get("material_pc_atrasado")), atraso=l.get("atraso") or 0,
                        data_programada=l.get("data_programada"), prog_status=st, prog_dias_atraso=dias,
                        reprogramacoes=sum(1 for x in hist.get(chave, []) if x["acao"] == "REPROGRAMADO"),
                        status_producao=l.get("status_producao") or "", insumos_falta=len(l.get("insumos_falta") or [])))
    # faturado: histórico por cliente (aba FATURADOS da carga SAP), sem repetir o mesmo cliente
    fat, vistos = defaultdict(float), set()
    from .auth import clientes_permitidos
    for c in clientes_permitidos(u, s):
        imp = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == c.id).order_by(db.Importacao.id.desc()).limit(1))
        if imp is None or c.id in vistos:
            continue
        vistos.add(c.id)
        for f in servico.resultado(imp, s).get("faturados") or []:
            fat[(f["mes"], c.nome)] += f["valor"]
    return dict(hoje=hoje.isoformat(), linhas=out, faturados=[dict(mes=m, cliente=c, valor=round(v, 2)) for (m, c), v in sorted(fat.items())],
                metas=_metas(s), edita_metas=u.perfil in EDITA_METAS, dia_corte_risco=corte, edita_corte=u.perfil in EDITA_CORTE)


@router.put("/api/bi/corte-risco")
def gravar_corte(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{dia: 15} — a partir desse dia do mês, PA que só completa o material é RISCO."""
    if u.perfil not in EDITA_CORTE:
        raise HTTPException(403, "Só Administrador, Gestor ou PCP alteram o dia de corte do risco.")
    try:
        dia = int(d.get("dia"))
    except (TypeError, ValueError):
        raise HTTPException(400, "Informe o dia (1 a 28).")
    if not 1 <= dia <= 28:
        raise HTTPException(400, "O dia de corte deve ficar entre 1 e 28.")
    db.gravar_config(s, "dia_corte_risco", dia, u.id)
    s.add(db.Auditoria(usuario_id=u.id, acao="dia_corte_risco", detalhe=f"risco a partir do dia {dia}"))
    s.commit()
    return dict(dia_corte_risco=dia)


@router.get("/api/bi/metas")
def metas(u=Depends(usuario_atual), s=Depends(get_db)):
    return dict(_metas(s), edita=u.perfil in EDITA_METAS)


@router.put("/api/bi/metas")
def gravar_metas(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    """{padrao: 45000000, meses: {"2027-01": 50000000, ...}} — mês sem valor usa o padrão."""
    if u.perfil not in EDITA_METAS:
        raise HTTPException(403, "Só a diretoria/gestores (perfil Gestor) ou o Administrador alteram a meta.")
    padrao = float(d.get("padrao") or 0)
    if padrao <= 0:
        raise HTTPException(400, "Informe a meta padrão (R$ por mês).")
    meses = {k: float(v) for k, v in (d.get("meses") or {}).items() if re.fullmatch(r"\d{4}-\d{2}", k) and v not in (None, "")}
    s.execute(delete(db.Meta))
    s.add(db.Meta(mes="PADRAO", valor=padrao, atualizado_por=u.id))
    for k, v in meses.items():
        s.add(db.Meta(mes=k, valor=v, atualizado_por=u.id))
    s.add(db.Auditoria(usuario_id=u.id, acao="metas", detalhe=f"padrão {padrao:,.0f}; {len(meses)} mês(es) com meta própria"))
    s.commit()
    return _metas(s)


@router.get("/api/bi/tipos")
def tipos(u=Depends(usuario_atual), s=Depends(get_db)):
    return dict(palavras=[dict(prioridade=r.prioridade, palavra=r.palavra, tipo=r.tipo)
                          for r in s.scalars(select(db.TipoPalavra).order_by(db.TipoPalavra.prioridade, db.TipoPalavra.id))],
                edita=u.perfil in EDITA_METAS)


@router.put("/api/bi/tipos")
def gravar_tipos(d: dict = Body(...), u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in EDITA_METAS:
        raise HTTPException(403, "Só o perfil Gestor ou o Administrador altera as palavras-chave.")
    lst = [x for x in d.get("palavras") or [] if str(x.get("palavra") or "").strip() and str(x.get("tipo") or "").strip()]
    if not lst:
        raise HTTPException(400, "A lista não pode ficar vazia.")
    s.execute(delete(db.TipoPalavra))
    for i, x in enumerate(lst, start=1):
        s.add(db.TipoPalavra(prioridade=i, palavra=str(x["palavra"]).upper(), tipo=str(x["tipo"]).strip().upper()))
    s.add(db.Auditoria(usuario_id=u.id, acao="tipos_produto", detalhe=f"{len(lst)} palavra(s)-chave"))
    s.commit()
    return tipos(u, s)


@router.post("/api/bi/exportar")
def exportar(d: dict = Body(...), u=Depends(usuario_atual)):
    """{titulo, como_ler: [texto], abas: [{nome, colunas: [..], linhas: [[..]], formatos: {coluna: 'R$'|'%'|'data'|'num'}}]}"""
    wb = Workbook()
    ler = wb.active
    ler.title = "COMO LER"
    ler["A1"] = d.get("titulo") or "Painel Gerencial"
    ler["A1"].font = Font(bold=True, size=14, color=VINHO)
    ler["A2"] = f"Gerado em {dt.datetime.now():%d/%m/%Y %H:%M} por {u.nome}"
    for i, t in enumerate(d.get("como_ler") or [], start=4):
        ler.cell(i, 1, t).alignment = Alignment(wrap_text=True)
    ler.column_dimensions["A"].width = 140
    fmt = {"R$": '"R$" #,##0.00', "%": "0.0%", "data": "dd/mm/yyyy", "num": "#,##0.###"}
    usados = set()
    rcli = limpa.re_clientes()
    for a in d.get("abas") or []:
        nome = re.sub(r"[\[\]:*?/\\]", " ", str(a.get("nome") or "DADOS"))[:31]
        ws = wb.create_sheet(nome)
        cols = a.get("colunas") or []
        ws.append(cols)
        for c in ws[1]:
            c.font = Font(bold=True, color="FFFFFF")
            c.fill = PatternFill("solid", fgColor=VINHO)
            c.alignment = Alignment(wrap_text=True, vertical="center")
        for l in a.get("linhas") or []:
            row = []
            for j, v in enumerate(l):
                f = (a.get("formatos") or {}).get(cols[j]) if j < len(cols) else None
                if f == "data" and isinstance(v, str) and len(v) >= 10:
                    try:
                        v = dt.date.fromisoformat(v[:10])
                    except ValueError:
                        pass
                row.append(limpa.texto(v, rcli) if isinstance(v, str) else v)
            ws.append(row)
            for c in ws[ws.max_row]:                 # texto que começa com = + - @ é texto, nunca fórmula (injeção no Excel)
                if isinstance(c.value, str) and c.value[:1] in "=+-@":
                    c.data_type = "s"
        for j, cnome in enumerate(cols, start=1):
            ws.column_dimensions[get_column_letter(j)].width = max(12, min(45, len(str(cnome)) + 4))
            f = (a.get("formatos") or {}).get(cnome)
            if f:
                for r in ws.iter_rows(min_row=2, min_col=j, max_col=j):
                    for c in r:
                        c.number_format = fmt.get(f, f)
        if ws.max_row > 1 and cols:
            tn = unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode()
            tn = re.sub(r"\W", "_", tn) or "T"
            while tn in usados:
                tn += "_"
            usados.add(tn)
            t = Table(displayName=("T_" + tn)[:250], ref=f"A1:{get_column_letter(len(cols))}{ws.max_row}")
            t.tableStyleInfo = TableStyleInfo(name="TableStyleMedium9", showRowStripes=True)
            ws.add_table(t)
        ws.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    nome = f"{d.get('arquivo') or 'Painel_Gerencial'}_{dt.date.today():%Y-%m-%d}.xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": "attachment; filename=\"%s\"; filename*=UTF-8''%s" % (
                        unicodedata.normalize("NFKD", nome).encode("ascii", "ignore").decode(), quote(nome))})


# ------------------------------------------------------------------ INSUMOS LIPSON
@router.get("/api/insumos-lipson")
def insumos_lipson(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VE_INSUMOS_LIPSON:
        raise HTTPException(403, "Tela da Lipson: Comprador, Planejador, Comercial (só leitura), PCP, Gestor e Administrador.")
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    g = s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None
    if g is None:
        return dict(existe=False)
    out = servico.calculo_global(g, s)
    hoje = out["hoje"]
    # por insumo: R$ travado (linhas em que o insumo falta), clientes/PAs que consomem e necessidade por mês
    trava, consumo, nec_mes, linhas_falta = defaultdict(float), defaultdict(set), defaultdict(lambda: defaultdict(float)), defaultdict(list)
    for p in out["painel"]:
        mes = (p.get("entrega_considerada") or "")[:7] or "sem data"
        for x in p["insumos"]:
            if not x.get("necessidade"):
                continue
            consumo[x["codigo"]].add(p.get("cliente") or "")
            nec_mes[x["codigo"]][mes] += x["necessidade"]
            if x.get("falta", 0) > 1e-9:
                trava[x["codigo"]] += p.get("valor") or 0.0
                linhas_falta[x["codigo"]].append(dict(cliente=p.get("cliente"), pedido=_limpa_ped(p["pedido_cliente"]), pa=p["pa"],
                                                      produto=_limpa_prod(p["produto"]), entrega=p.get("entrega_considerada"),
                                                      falta=x["falta"], valor=p.get("valor") or 0.0))
    pcs = defaultdict(list)
    for x in out["pedidos"]["todos"]:
        pcs[x["codigo"]].append(dict(numero=x["numero"], fornecedor=x.get("fornecedor", ""), quantidade=x["quantidade"], data=x["data"],
                                     atrasado=bool(x["data"] and x["data"] < hoje)))
    def item(i):
        c = i["codigo"]
        return dict(codigo=c, item=c.split("@")[0], descricao=re.sub(r" \[estoque [^\]]*\]$", "", i["descricao"]), um=i["um"],
                    dono=i.get("dono") or "", necessidade=i["necessidade_total"], disponivel=i["disponivel"], pedidos=i["pedidos_abertos"],
                    comprar=i["comprar_total"], saldo_final=i["saldo_final"], lead_time=i.get("lead_time"), pedir_ate=i.get("pedir_ate"),
                    precisa_ate=i.get("precisa_ate"), situacao=i["situacao"], o_que_fazer=i.get("o_que_fazer") or "",
                    alerta_excesso=i.get("alerta_excesso") or "", ignorado=i.get("ignorado"),
                    clientes=sorted(x for x in consumo.get(c, ()) if x), valor_travado=round(trava.get(c, 0.0), 2),
                    necessidade_mes=dict(sorted(nec_mes.get(c, {}).items())), pcs=sorted(pcs.get(c, []), key=lambda x: x["data"] or ""),
                    pcs_atrasados=sum(1 for x in pcs.get(c, []) if x["atrasado"]), linhas_falta=linhas_falta.get(c, []))
    lip = [item(i) for i in out["insumos"] if (i.get("dono") or "") == "LIPSON" and not i.get("ignorado")]
    cli = [item(i) for i in out["insumos"] if (i.get("dono") or "LIPSON") != "LIPSON" and not i.get("ignorado") and i["comprar_total"] > 1e-9]
    from .auth import VEEM_TODOS, clientes_permitidos
    if u.perfil not in VEEM_TODOS and not u.acesso_geral:        # material de cliente: só dos clientes do usuário
        vis = {c.nome for c in clientes_permitidos(u, s)}
        cli = [x for x in cli if x["dono"] in vis or set(x["clientes"]) & vis]
    for x in cli:                                                  # material do cliente: quem compra é o cliente — cobrar o envio
        if x["o_que_fazer"].lower().startswith("comprar"):
            x["o_que_fazer"] = f"Cobrar de {x['dono']} o envio" + x["o_que_fazer"][len("Comprar"):]
    lip.sort(key=lambda x: (-x["valor_travado"], -x["comprar"]))
    cli.sort(key=lambda x: (x["dono"], -x["valor_travado"]))
    forn = defaultdict(lambda: dict(pcs=0, atrasados=0, insumos=set()))
    for i in lip:
        for p in i["pcs"]:
            f = forn[p["fornecedor"] or "(sem fornecedor)"]
            f["pcs"] += 1
            f["atrasados"] += p["atrasado"]
            f["insumos"].add(i["item"])
    return dict(existe=True, hoje=hoje, lipson=lip, cliente=cli,
                fornecedores=sorted([dict(fornecedor=k, pcs=v["pcs"], atrasados=v["atrasados"], insumos=sorted(v["insumos"])) for k, v in forn.items()],
                                    key=lambda x: (-x["atrasados"], -x["pcs"])))
