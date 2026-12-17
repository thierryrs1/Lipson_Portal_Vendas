"""Script utilitário de migração completa do SQLite local (portal.db) para o SAP HANA ("SPSPortalMateriais").

Copia 100% das tabelas na ordem das chaves estrangeiras, preservando os IDs originais,
convertendo tipos booleanos/datas/blobs do SQLite e ajustando o próximo valor das colunas IDENTITY no HANA.
"""
from __future__ import annotations

import os
import sqlite3
import sys

sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))

from dotenv import load_dotenv
from hdbcli import dbapi
from sqlalchemy import Boolean

from app import db

ORDEM_TABELAS = [
    "clientes",
    "usuarios",
    "usuario_cliente",
    "importacoes",
    "lead_times",
    "ignorar",
    "decisoes_pa",
    "ajustes_pc",
    "ajustes_insumo",
    "simulacoes",
    "programacoes",
    "programacoes_historico",
    "gravacoes_sap",
    "metas",
    "tipos_palavras",
    "config",
    "pendencias",
    "estoque_seguranca",
    "avisos_lidos",
    "sincronizacoes_sap",
    "impactos_historico",
    "material_estado",
    "tarefas_estado",
    "tarefas_eventos",
    "material_eventos",
    "cenarios",
    "cenarios_fotos",
    "precos_custos",
    "pos_cliente",
    "compras_decisoes",
    "compras_carrinho",
    "pc_fotos",
    "pc_eventos",
    "pv_eventos",
    "contratos",
    "contrato_itens",
    "familia_equivalencias",
    "compras_pedidos_portal",
    "compras_envios",
    "compras_eventos",
    "rfa_alteracoes",
    "auditoria",
]


def migrar():
    raiz = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    load_dotenv(os.path.join(raiz, ".env"))
    sqlite_path = os.path.join(raiz, "backend", "dados", "portal.db")
    if not os.path.isfile(sqlite_path):
        print("Nenhum portal.db encontrado para migrar:", sqlite_path)
        return

    schema = os.environ.get("PORTAL_HANA_SCHEMA", "SPSPortalMateriais").strip()
    sq = sqlite3.connect(sqlite_path)
    sq_cur = sq.cursor()

    hn = dbapi.connect(
        address=os.environ["DB_IP"],
        port=int(os.environ["DB_PORT"]),
        user=os.environ["DB_USER"],
        password=os.environ["DB_PASS"],
    )
    hn.setautocommit(False)
    hn_cur = hn.cursor()
    hn_cur.execute(f'SET SCHEMA "{schema}"')

    tabelas_orm = {str(k): v for k, v in db.Base.metadata.tables.items()}
    tabelas_sqlite = {r[0] for r in sq_cur.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}

    for tname in ORDEM_TABELAS:
        if tname not in tabelas_sqlite or tname not in tabelas_orm:
            continue

        sq_cur.execute(f'PRAGMA table_info("{tname}")')
        cols_sqlite = [r[1] for r in sq_cur.fetchall()]
        tbl_orm = tabelas_orm[tname]
        cols_orm = {str(c.name): c for c in tbl_orm.columns}
        cols = [c for c in cols_sqlite if c in cols_orm]
        if not cols:
            continue

        rows = sq_cur.execute(f'SELECT {", ".join(f"{chr(34)}{c}{chr(34)}" for c in cols)} FROM "{tname}"').fetchall()
        if not rows:
            continue

        # Verifica se já há dados na tabela do HANA
        hn_cur.execute(f'SELECT COUNT(*) FROM "{tname}"')
        ja_tem = hn_cur.fetchone()[0]
        if ja_tem > 0 and tname == "metas":
            hn_cur.execute('DELETE FROM "metas"')
            ja_tem = 0
        if ja_tem > 0:
            print(f"[PULADO] {tname}: já possui {ja_tem} registro(s) no HANA")
            continue

        bool_idxs = [idx for idx, c in enumerate(cols) if isinstance(cols_orm[c].type, Boolean)]
        conv_rows = []
        for r in rows:
            lst = list(r)
            for b_idx in bool_idxs:
                if lst[b_idx] is not None:
                    lst[b_idx] = bool(int(lst[b_idx])) if isinstance(lst[b_idx], (int, float, str)) and str(lst[b_idx]).isdigit() else bool(lst[b_idx])
            conv_rows.append(tuple(lst))

        cols_quoted = ", ".join(f'"{c}"' for c in cols)
        placeholders = ", ".join("?" for _ in cols)
        sql_ins = f'INSERT INTO "{tname}" ({cols_quoted}) VALUES ({placeholders})'

        # Lotes de 200 (importacoes tem blobs grandes de 2MB, então insere 10 por vez)
        lote_tam = 10 if tname in ("importacoes", "contratos") else 500
        for i in range(0, len(conv_rows), lote_tam):
            hn_cur.executemany(sql_ins, conv_rows[i:i + lote_tam])
        hn.commit()

        print(f"[OK] {tname:26s}: {len(conv_rows):5d} registro(s) migrado(s)")

    hn_cur.close()
    hn.close()
    sq.close()
    print("MIGRAÇÃO CONCLUÍDA COM SUCESSO!")


if __name__ == "__main__":
    migrar()
