SELECT
    I1."ItemCode"                                   "ItemCode",
    B."DistNumber"                                  "Lote",
    I1."LocCode"                                    "Deposito",
    I1."DocDate"                                    "Data",
    I1."DocType"                                    "TipoDocumento",
    I1."DocNum"                                     "NumeroDocumento",
    SUM(I2."Quantity")                              "Quantidade",
    MAX(G."U_beas_belnrid")                         "OP"
FROM OITL I1
    INNER JOIN ITL1 I2 ON I2."LogEntry" = I1."LogEntry"
    INNER JOIN OBTN B ON B."ItemCode" = I2."ItemCode" AND B."SysNumber" = I2."SysNumber"
    LEFT JOIN IGE1 G ON I1."DocType" = 60 AND G."DocEntry" = I1."DocEntry" AND G."LineNum" = I1."DocLine"
WHERE I1."DocDate" >= ADD_MONTHS(CURRENT_DATE, -24)
GROUP BY I1."ItemCode", B."DistNumber", I1."LocCode", I1."DocDate", I1."DocType", I1."DocNum"
ORDER BY 1, 2, 4
