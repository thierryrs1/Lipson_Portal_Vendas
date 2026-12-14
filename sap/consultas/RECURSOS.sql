SELECT
    R."APLATZ_ID"                                   "Recurso",
    R."BEZ"                                         "NomeRecurso",
    IFNULL(R."SOLLKAPSTDTAG", 8)                    "HorasPorDia",
    CAST(5 AS DECIMAL(10,2))                        "DiasPorSemana",
    R."GRUPPE"                                      "Grupo"
FROM BEAS_APLATZ R
ORDER BY R."APLATZ_ID"
