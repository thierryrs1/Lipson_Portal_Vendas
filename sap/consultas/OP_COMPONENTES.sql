SELECT
    FS."BELNR_ID"                                   "OP",
    FS."BELPOS_ID"                                  "Posicao",
    FP."ItemCode"                                   "ItemDaPosicao",
    FS."ART1_ID"                                    "Componente",
    FS."WhsCode"                                    "Deposito",
    FS."ME_VERBRAUCH"                               "UMConsumo",
    FP."MENGE"                                      "QtdPlanejadaPosicao",
    FP."GEL_MENGE"                                  "QtdProduzidaPosicao",
    IFNULL(FP."UDF2", '')                           "UDF2Posicao",
    SUM(FS."TOTALQUANTITY_WHUNIT")                  "QtdTotal",
    IFNULL(MAX(BX."BaixadoSaida"), 0)               "BaixadoSaida",
    IFNULL(MAX(BX."BaixadoTransf"), 0)              "BaixadoTransf",
    GREATEST(SUM(FS."TOTALQUANTITY_WHUNIT") - IFNULL(MAX(BX."BaixadoSaida"), 0), 0)  "SaldoABaixar",
    SUM(FS."TOTALQUANTITY_WHUNIT")
        * (FP."MENGE" - FP."GEL_MENGE") / NULLIF(FP."MENGE", 0)                     "SaldoProporcional"
FROM BEAS_FTSTL FS
    INNER JOIN BEAS_FTPOS FP ON FP."BELNR_ID" = FS."BELNR_ID"
                            AND FP."BELPOS_ID" = FS."BELPOS_ID"
    LEFT JOIN (
        SELECT M."OP", M."Posicao", M."ItemCode",
               SUM(CASE WHEN M."Tipo" = 'S' THEN M."Qtd" ELSE 0 END) "BaixadoSaida",
               SUM(CASE WHEN M."Tipo" = 'T' THEN M."Qtd" ELSE 0 END) "BaixadoTransf"
        FROM (
            SELECT G."U_beas_belnrid" "OP", G."U_beas_belposid" "Posicao", G."ItemCode",
                   'S' "Tipo", G."Quantity" "Qtd"
            FROM IGE1 G WHERE G."U_beas_posid" <> 0
            UNION ALL
            SELECT N."U_beas_belnrid", N."U_beas_belposid", N."ItemCode", 'S', -N."Quantity"
            FROM IGN1 N WHERE N."U_beas_posid" <> 0
            UNION ALL
            SELECT W."U_beas_belnrid", W."U_beas_belposid", W."ItemCode", 'T', W."Quantity"
            FROM WTR1 W INNER JOIN OWTR H ON H."DocEntry" = W."DocEntry"
            WHERE W."U_beas_posid" <> 0 AND H."CANCELED" = 'N' AND W."Quantity" > 0
              AND RIGHT(W."FromWhsCod", 2) IN ('35')
            UNION ALL
            SELECT W."U_beas_belnrid", W."U_beas_belposid", W."ItemCode", 'T', -W."Quantity"
            FROM WTR1 W INNER JOIN OWTR H ON H."DocEntry" = W."DocEntry"
            WHERE W."U_beas_posid" <> 0 AND H."CANCELED" = 'N' AND W."Quantity" > 0
              AND RIGHT(W."FromWhsCod", 2) IN ('36', '37', '38')
        ) M
        GROUP BY M."OP", M."Posicao", M."ItemCode"
    ) BX ON BX."OP" = FS."BELNR_ID" AND BX."Posicao" = FS."BELPOS_ID" AND BX."ItemCode" = FS."ART1_ID"
WHERE FP."ABGKZ" = 'N'
GROUP BY FS."BELNR_ID", FS."BELPOS_ID", FP."ItemCode", FS."ART1_ID",
         FS."WhsCode", FS."ME_VERBRAUCH", FP."MENGE", FP."GEL_MENGE", IFNULL(FP."UDF2", '')
ORDER BY FS."BELNR_ID", FS."BELPOS_ID", FS."ART1_ID"
