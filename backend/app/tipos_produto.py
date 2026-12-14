"""Tipo de produto (stick, perfumaria, sabonete…): vem do cadastro do item no SAP (coluna TipoProduto da aba ITENS);
se não vier, é classificado pela 1ª palavra-chave que aparece na descrição, na ordem de prioridade
(mesma regra da planilha PAINEL_CARTEIRA: maiúsculas não importam e espaços contam)."""
from __future__ import annotations

import json
import os
import unicodedata

from sqlalchemy import select

from . import db

_PADRAO = os.path.join(os.path.dirname(__file__), "tipos_produto_padrao.json")


def _n(s: str) -> str:
    return unicodedata.normalize("NFKD", str(s or "")).encode("ascii", "ignore").decode().upper()


def garantir_padrao(s):
    """Na 1ª vez, carrega a lista de palavras-chave da planilha PAINEL_CARTEIRA (aba TIPOS DE PRODUTO)."""
    if s.scalar(select(db.TipoPalavra).limit(1)) is None and os.path.exists(_PADRAO):
        d = json.load(open(_PADRAO, encoding="utf-8"))
        for x in d["palavras"]:
            s.add(db.TipoPalavra(prioridade=int(x["prioridade"]), palavra=x["palavra"], tipo=x["tipo"]))
        s.commit()


def regras(s) -> list[tuple[str, str]]:
    return [(_n(r.palavra), r.tipo) for r in s.scalars(select(db.TipoPalavra).order_by(db.TipoPalavra.prioridade, db.TipoPalavra.id))]


def classificar(descricao: str, tipo_sap: str, lista: list[tuple[str, str]]) -> tuple[str, str]:
    """-> (tipo, origem) — origem 'SAP' (cadastro do item) ou 'palavra-chave'."""
    if tipo_sap:
        return tipo_sap.upper(), "SAP"
    d = " " + _n(descricao) + " "
    for palavra, tipo in lista:
        if palavra and palavra in d:
            return tipo, "palavra-chave"
    return "OUTROS", "palavra-chave"


# ---------------------------------------------------------------- WEB52: família do PA pelo cadastro do item
# Pedido do Guilherme (09/12): "a família do PA tem de vir do cadastro do item, mas o portal precisa fazer uma
# classificação inteligente para não ficar bagunçado". Níveis: Área (SubGrupo) › Categoria (Descrição A) › Formato
# (Descrição C). Público (B), atributo (D, ex. FPS) e cor/tom (E, F, Livre) são etiquetas, não família.
# Padronização: sem acento, maiúsculas, espaços, barras e plural simples; tabela de equivalências aprovada pelo
# Administrador (ex.: "BASTAO" = "STICK/BASTÃO"). Cadastro vazio: sugestão pela descrição (palavra-chave), marcada.
import difflib  # noqa: E402
import re  # noqa: E402

CAMPOS_FAMILIA = {"subgrupo": "Área (SubGrupo)", "a": "Categoria (Descrição A)", "c": "Formato (Descrição C)"}


def _chave(v: str) -> str:
    t = _n(v).replace("\\", "/")
    t = re.sub(r"\s*/\s*", "/", t)
    t = re.sub(r"\s+", " ", t).strip(" -./")
    partes = []
    for w in t.split(" "):
        partes.append(w[:-1] if len(w) > 4 and w.endswith("S") and not w.endswith("SS") else w)   # plural simples
    return " ".join(partes)


def equivalencias(s) -> dict:
    """(campo, chave) -> valor padronizado (tabela db.FamiliaEquivalencia)."""
    return {(e.campo, _chave(e.valor_sap)): e.padrao for e in s.scalars(select(db.FamiliaEquivalencia))}


def _bonito(v: str) -> str:
    return re.sub(r"\s*/\s*", "/", re.sub(r"\s+", " ", str(v or "").strip())).upper()


def familia(cad: dict | None, descricao: str, regras_kw: list, eq: dict) -> dict:
    """cad = cadastro do PA na carga (a..f, livre, subgrupo, subgrupo_nome, grupo, ref). Devolve área, categoria, formato,
    rótulo (o que aparece como "Família"), etiquetas e a origem (CADASTRO ou SUGERIDA — palavra-chave da descrição)."""
    cad = cad or {}

    def pad(campo, valor):
        if not valor:
            return ""
        return eq.get((campo, _chave(valor))) or _bonito(valor)
    area = pad("subgrupo", cad.get("subgrupo_nome") or cad.get("subgrupo") or "")
    cat = pad("a", cad.get("a") or "")
    fmt = pad("c", cad.get("c") or "")
    etiquetas = [x for x in (_bonito(cad.get("b") or ""), _bonito(cad.get("d") or "")) if x]
    cor = " · ".join(x for x in (_bonito(cad.get("e") or ""), _bonito(cad.get("f") or ""), _bonito(cad.get("livre") or "")) if x)
    if cat:
        return dict(area=area, categoria=cat, formato=fmt, rotulo=cat, etiquetas=etiquetas, cor=cor, origem="CADASTRO")
    sug = classificar(descricao, "", regras_kw)[0]
    return dict(area=area, categoria=sug, formato=fmt, rotulo=sug, etiquetas=etiquetas, cor=cor, origem="SUGERIDA")


def sugerir_juntar(valores: dict, eq: dict) -> list[dict]:
    """Valores parecidos do mesmo campo que provavelmente são a mesma coisa (o Administrador aprova; nada é juntado
    sozinho). valores = campo -> {valor: n_pas}."""
    out = []
    for campo, vs in valores.items():
        pad = {}
        for v, n in vs.items():
            p = eq.get((campo, _chave(v))) or _bonito(v)
            pad[p] = pad.get(p, 0) + n
        ks = sorted(pad)
        for i, a in enumerate(ks):
            for b in ks[i + 1:]:
                ka, kb = _chave(a).replace("/", " "), _chave(b).replace("/", " ")
                r = difflib.SequenceMatcher(None, ka, kb).ratio()
                contem = bool(set(ka.split()) & set(kb.split())) and (ka in kb or kb in ka)
                if r >= 0.82 or contem:
                    mais, menos = (a, b) if pad[a] >= pad[b] else (b, a)
                    out.append(dict(campo=campo, nome_campo=CAMPOS_FAMILIA.get(campo, campo), juntar=menos, em=mais,
                                    n_juntar=pad[menos], n_em=pad[mais], parecido=round(r, 2)))
    return sorted(out, key=lambda x: (-x["parecido"], x["campo"]))
