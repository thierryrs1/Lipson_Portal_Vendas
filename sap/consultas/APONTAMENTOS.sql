SELECT
    Z."BELNR_ID"                                    "OP",
    Z."BELPOS_ID"                                   "Posicao",
    AP."BEZ"                                        "Operacao",
    Z."APLATZ_ID"                                   "Recurso",
    FP."ItemCode"                                   "ItemDaOP",
    Z."ANFZEIT"                                     "Inicio",
    Z."ENDZEIT"                                     "Fim",
    IFNULL(Z."ZEIT", 0)                             "Minutos",
    IFNULL(AP."TEAPLATZ", 0) * IFNULL(Z."MENGE_GUT", 0)
                                                    "MinutosPadrao",
    IFNULL(Z."MENGE_GUT", 0)                        "QtdBoa",
    IFNULL(Z."MENGE_SCHLECHT", 0)                   "QtdRefugo",
    Z."GRUND"                                       "MotivoRefugo",
    Z."PERS_ID"                                     "Operador",
    Z."TYP"                                         "TipoTempo",
    Z."ABGKZ"                                       "Fechou"
FROM BEAS_ARBZEIT Z
    INNER JOIN BEAS_FTPOS FP ON FP."BELNR_ID" = Z."BELNR_ID" AND FP."BELPOS_ID" = Z."BELPOS_ID"
    LEFT JOIN BEAS_FTAPL AP ON AP."BELNR_ID" = Z."BELNR_ID" AND AP."BELPOS_ID" = Z."BELPOS_ID" AND AP."POS_ID" = Z."POS_ID"
WHERE Z."ANFZEIT" >= ADD_DAYS(CURRENT_DATE, -90)
  AND IFNULL(Z."CANCELD", 'N') IN ('N', '0')
ORDER BY Z."ANFZEIT"
