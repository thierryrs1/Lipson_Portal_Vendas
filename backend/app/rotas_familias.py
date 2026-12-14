"""WEB52 — cadastro do PA vindo do SAP: código do PA no cliente (ao lado de todo código de PA) e família do PA.

* GET  /api/pas/cadastro              — PA -> código no cliente e família (só PAs dos clientes que a pessoa vê)
* GET  /api/familias                  — tela "Famílias de produto" (Admin, Gestor, PCP): valores do SAP, padronização,
                                         sugestões de juntar, PAs sem família no cadastro do SAP
* POST /api/familias/equivalencias    — Admin aprova "valor do SAP = valor padrão" (fica na auditoria)
* DELETE /api/familias/equivalencias/{id}
"""
from __future__ import annotations

import json
from collections import defaultdict

from fastapi import APIRouter, Body, Depends, HTTPException
from sqlalchemy import select

from . import db, servico, tipos_produto
from .auth import VEEM_TODOS, clientes_permitidos, exige_admin, get_db, usuario_atual

router = APIRouter()
VE_FAMILIAS = ("ADMIN", "GESTOR", "PCP")


def _carga(s):
    tec = s.scalar(select(db.Cliente).where(db.Cliente.nome == servico.CARGA_GLOBAL))
    return s.scalar(select(db.Importacao).where(db.Importacao.cliente_id == tec.id).order_by(db.Importacao.id.desc()).limit(1)) if tec else None


def cadastro_e_familias(s, g=None) -> tuple[dict, dict]:
    """(cadastro_pa da carga, PA -> família) — usado pelas telas que mostram família (Faturamento, Gerencial…)."""
    g = g or _carga(s)
    e = g.get_entradas() if g is not None else {}
    cad = (e or {}).get("cadastro_pa") or {}
    eq = tipos_produto.equivalencias(s)
    kw = tipos_produto.regras(s)
    fam = {pa: tipos_produto.familia(c, c.get("nome") or "", kw, eq) for pa, c in cad.items()}
    return cad, fam


def familia_de(pa: str, descricao: str, cad: dict, fam: dict, kw: list, eq: dict) -> dict:
    return fam.get(pa) or tipos_produto.familia(cad.get(pa), descricao, kw, eq)


@router.get("/api/pas/cadastro")
def pas_cadastro(u=Depends(usuario_atual), s=Depends(get_db)):
    g = _carga(s)
    if g is None:
        return dict(pas={})
    cad, fam = cadastro_e_familias(s, g)
    todos = u.perfil in VEEM_TODOS or getattr(u, "acesso_geral", False) or u.perfil in ("PCP", "GESTOR", "COMPRADOR", "CUSTOS")
    pas = set(cad)
    if not todos:
        # de outro cliente o planejador só vê o nome: só PAs dos clientes dele (carteira e notas); PA que não é de cliente nenhum fica
        vis = {c.nome for c in clientes_permitidos(u, s)}
        out = servico.calculo_global(g, s)
        dono = defaultdict(set)
        for p in out.get("painel") or []:
            dono[p["pa"]].add(p.get("cliente") or "")
        for n in (g.get_entradas() or {}).get("faturados_nf") or []:
            if n.get("pa"):
                dono[n["pa"]].add(n.get("cliente") or "")
        pas = {pa for pa in cad if not dono.get(pa) or dono[pa] & vis}
    return dict(pas={pa: dict(ref=cad[pa].get("ref") or "", familia=fam[pa]["rotulo"], area=fam[pa]["area"], formato=fam[pa]["formato"],
                              origem=fam[pa]["origem"]) for pa in sorted(pas)})


@router.get("/api/familias")
def familias(u=Depends(usuario_atual), s=Depends(get_db)):
    if u.perfil not in VE_FAMILIAS:
        raise HTTPException(403, "Famílias de produto: Administrador, Gestor e PCP.")
    g = _carga(s)
    cad, fam = cadastro_e_familias(s, g)
    eq_rows = list(s.scalars(select(db.FamiliaEquivalencia).order_by(db.FamiliaEquivalencia.campo, db.FamiliaEquivalencia.valor_sap)))
    eq = tipos_produto.equivalencias(s)
    valores = {k: defaultdict(int) for k in tipos_produto.CAMPOS_FAMILIA}
    for c in cad.values():
        for k in valores:
            v = c.get("subgrupo_nome") or c.get("subgrupo") if k == "subgrupo" else c.get(k)
            if v:
                valores[k][v] += 1
    tabela = []
    for k, vs in valores.items():
        for v, n in sorted(vs.items(), key=lambda x: (-x[1], x[0])):
            p = eq.get((k, tipos_produto._chave(v)))
            tabela.append(dict(campo=k, nome_campo=tipos_produto.CAMPOS_FAMILIA[k], valor_sap=v, pas=n, padrao=p or tipos_produto._bonito(v), aprovado=bool(p)))
    por_fam = defaultdict(int)
    for f in fam.values():
        por_fam[(f["area"], f["rotulo"], f["formato"], f["origem"])] += 1
    sem = [dict(pa=pa, descricao=cad[pa].get("nome") or "", sugerida=fam[pa]["rotulo"]) for pa in sorted(cad) if fam[pa]["origem"] == "SUGERIDA"]
    return dict(tem_cadastro=any(c.get("a") or c.get("c") or c.get("subgrupo") for c in cad.values()), n_pas=len(cad),
                valores=tabela, sugestoes=tipos_produto.sugerir_juntar({k: dict(v) for k, v in valores.items()}, eq),
                familias=[dict(area=a, familia=r, formato=f, origem=o, pas=n) for (a, r, f, o), n in sorted(por_fam.items(), key=lambda x: (-x[1], x[0]))],
                sem_cadastro=sem[:500], n_sem_cadastro=len(sem),
                equivalencias=[dict(id=e.id, campo=e.campo, nome_campo=tipos_produto.CAMPOS_FAMILIA.get(e.campo, e.campo), valor_sap=e.valor_sap, padrao=e.padrao,
                                    quando=e.criado_em.isoformat(timespec="minutes") if e.criado_em else None) for e in eq_rows],
                pode_editar=u.perfil == "ADMIN")


@router.post("/api/familias/equivalencias")
def equivalencia_nova(d: dict = Body(...), u=Depends(exige_admin), s=Depends(get_db)):
    campo = str(d.get("campo") or "")
    v, p = str(d.get("valor_sap") or "").strip()[:120], str(d.get("padrao") or "").strip()[:120]
    if campo not in tipos_produto.CAMPOS_FAMILIA or not v or not p:
        raise HTTPException(400, "Informe o campo, o valor que vem do SAP e o valor padrão.")
    for e in s.scalars(select(db.FamiliaEquivalencia).where(db.FamiliaEquivalencia.campo == campo)):
        if tipos_produto._chave(e.valor_sap) == tipos_produto._chave(v):
            s.delete(e)
    s.add(db.FamiliaEquivalencia(campo=campo, valor_sap=v, padrao=tipos_produto._bonito(p), usuario_id=u.id))
    s.add(db.Auditoria(usuario_id=u.id, acao="familia_equivalencia", detalhe=json.dumps(dict(campo=campo, valor_sap=v, padrao=p), ensure_ascii=False)))
    s.commit()
    return dict(ok=True)


@router.delete("/api/familias/equivalencias/{eid}")
def equivalencia_tirar(eid: int, u=Depends(exige_admin), s=Depends(get_db)):
    e = s.get(db.FamiliaEquivalencia, eid)
    if e is None:
        raise HTTPException(404, "Equivalência não encontrada.")
    s.add(db.Auditoria(usuario_id=u.id, acao="familia_equivalencia_tirar", detalhe=json.dumps(dict(campo=e.campo, valor_sap=e.valor_sap, padrao=e.padrao), ensure_ascii=False)))
    s.delete(e)
    s.commit()
    return dict(ok=True)
