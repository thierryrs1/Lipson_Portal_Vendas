SELECT
    FP."BELNR_ID"                                   "OP",
    FP."BELPOS_ID"                                  "Posicao",
    FH."ItemCode"                                   "ItemDaOP",
    FH."UDF1"                                       "LinkPedido",
    FP."ItemCode"                                   "ItemDaPosicao",
    FP."MENGE"                                      "QtdPlanejada",
    FP."GEL_MENGE"                                  "QtdProduzida",
    FP."MENGE" - FP."GEL_MENGE"                     "SaldoAProduzir",
    FP."LIEFERDATUM"                                "DataEntregaOP",
    FP."UDF13"                                      "DataProgramada",
    FP."UDF1"                                       "StatusPosicao",
    FP."UDF2"                                       "UDF2Posicao",
    FP."WhsCode"                                    "Deposito",
    FH."ANFZEIT"                                    "InicioBeas",
    FH."ENDZEIT"                                    "FimBeas",
    FH."APSSTATUS"                                  "ApsStatus",
    FH."SPERRUNG"                                   "Bloqueada"
FROM BEAS_FTPOS FP
    INNER JOIN BEAS_FTHAUPT FH ON FH."BELNR_ID" = FP."BELNR_ID"
WHERE FP."ABGKZ" = 'N'
  AND IFNULL(FH."ABGKZ", 'N') = 'N'
ORDER BY FP."BELNR_ID", FP."BELPOS_ID"
