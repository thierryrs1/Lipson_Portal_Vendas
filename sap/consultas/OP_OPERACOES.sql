SELECT
    AP."BELNR_ID"                                   "OP",
    AP."BELPOS_ID"                                  "Posicao",
    AP."BEZ"                                        "Operacao",
    AP."APLATZ_ID"                                  "Recurso",
    (IFNULL(AP."TRAPLATZ", 0) + IFNULL(AP."TEAPLATZ", 0) * (FP."MENGE" - IFNULL(FP."GEL_MENGE", 0))) / 60
                                                    "HorasPrevistas",
    IFNULL((SELECT SUM(Z."ZEIT") FROM BEAS_ARBZEIT Z
            WHERE Z."BELNR_ID" = AP."BELNR_ID" AND Z."BELPOS_ID" = AP."BELPOS_ID"
              AND Z."POS_ID" = AP."POS_ID" AND IFNULL(Z."CANCELD", 'N') IN ('N', '0')), 0) / 60
                                                    "HorasApontadas",
    AP."ANFZEIT"                                    "DataInicio",
    AP."ENDZEIT"                                    "DataFim",
    AP."ABGKZ"                                      "Status"
FROM BEAS_FTAPL AP
    INNER JOIN BEAS_FTPOS FP ON FP."BELNR_ID" = AP."BELNR_ID" AND FP."BELPOS_ID" = AP."BELPOS_ID"
WHERE FP."ABGKZ" = 'N'
  AND IFNULL(AP."ABGKZ", 'N') = 'N'
ORDER BY AP."BELNR_ID", AP."BELPOS_ID", AP."POS_ID"
