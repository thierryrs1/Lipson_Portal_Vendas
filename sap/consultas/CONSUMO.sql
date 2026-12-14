SELECT X."ItemCode" "ItemCode", X."Deposito" "Deposito", X."Mes" "Mes", SUM(X."Quantidade") "Quantidade"
FROM (
    SELECT G."ItemCode" "ItemCode", G."WhsCode" "Deposito", TO_VARCHAR(H."DocDate", 'YYYY-MM') "Mes",
           G."Quantity" * IFNULL(NULLIF(G."NumPerMsr", 0), 1) "Quantidade"
    FROM OIGE H
        INNER JOIN IGE1 G ON G."DocEntry" = H."DocEntry"
    WHERE H."DocDate" >= ADD_MONTHS(CURRENT_DATE, -12)
      AND H."CANCELED" = 'N'
      AND IFNULL(G."U_beas_belnrid", 0) <> 0
    UNION ALL
    SELECT G."ItemCode", G."WhsCode", TO_VARCHAR(H."DocDate", 'YYYY-MM'),
           -1 * G."Quantity" * IFNULL(NULLIF(G."NumPerMsr", 0), 1)
    FROM OIGN H
        INNER JOIN IGN1 G ON G."DocEntry" = H."DocEntry"
    WHERE H."DocDate" >= ADD_MONTHS(CURRENT_DATE, -12)
      AND H."CANCELED" = 'N'
      AND IFNULL(G."U_beas_belnrid", 0) <> 0
      AND NOT EXISTS (SELECT 1 FROM "BEAS_FTPOS" P
                      WHERE P."BELNR_ID" = G."U_beas_belnrid" AND P."BELPOS_ID" = G."U_beas_belposid"
                        AND RTRIM(P."ItemCode") = RTRIM(G."ItemCode"))
    UNION ALL
    SELECT T."ItemCode", T."WhsCode", TO_VARCHAR(H."DocDate", 'YYYY-MM'),
           T."Quantity" * IFNULL(NULLIF(T."NumPerMsr", 0), 1)
    FROM OWTR H
        INNER JOIN WTR1 T ON T."DocEntry" = H."DocEntry"
    WHERE H."DocDate" >= ADD_MONTHS(CURRENT_DATE, -12)
      AND H."CANCELED" = 'N'
      AND IFNULL(T."U_beas_belnrid", 0) <> 0
      AND T."WhsCode" LIKE '%-36'
) X
GROUP BY X."ItemCode", X."Deposito", X."Mes"
ORDER BY 1, 2, 3
