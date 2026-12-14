SELECT
    T0."ItemCode"                                   "Pai",
    T0."ART1_ID"                                    "Componente",
    T0."INPUT_QTY"                                  "QtdEntrada",
    T0."INPUT_FACTOR"                               "FatorEntrada",
    IFNULL(T0."ScrapPercent", 0)                    "PerdaPct",
    T0."MENGE_JE"                                   "LoteReceita",
    (T0."INPUT_QTY" * (1 + IFNULL(T0."ScrapPercent", 0) / 100)
        / NULLIF(T0."INPUT_FACTOR", 0))
        / NULLIF(T0."MENGE_JE", 0)                  "QtdPorUnidadePai",
    T0."INPUT_UNIT"                                 "UMEntrada",
    T0."UDF2"                                       "UDF2",
    IFNULL(T0."EXPANDID", 'N')                      "ExpandId",
    T2."PrcrmntMtd"                                 "TipoCompraCadastro",
    T2."U_beas_dispo"                               "DisposicaoBeas",
    CASE WHEN T2."U_beas_dispo" = 'B'
              AND IFNULL(T0."EXPANDID", 'N') IN ('N', 'W')
              AND T2."PrcrmntMtd" = 'M'
              AND T0."ART1_ID" LIKE 'PI%'
         THEN 'B' ELSE T2."PrcrmntMtd" END          "TipoCompraEfetivo",
    T2."U_SPS_WMS_NAOEMPENHAR"                      "NaoEmpenhar"
FROM BEAS_STL T0
    INNER JOIN OITM T2 ON T2."ItemCode" = T0."ART1_ID"
    INNER JOIN OITM T3 ON T3."ItemCode" = T0."ItemCode"
WHERE (T3."U_beas_ver" BETWEEN T0."VersionFrom" AND T0."VersionTo"
       OR T0."VersionArea" LIKE ('%''' || T3."U_beas_ver" || '''%')
       OR T3."U_beas_ver" IS NULL)
ORDER BY T0."ItemCode", T0."ART1_ID"
