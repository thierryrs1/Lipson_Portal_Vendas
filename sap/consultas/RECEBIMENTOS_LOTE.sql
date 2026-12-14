SELECT
    T1."ItemCode"                                   "ItemCode",
    T1."WhsCode"                                    "Deposito",
    B."DistNumber"                                  "Lote",
    T0."DocDate"                                    "DataEntrada",
    T0."DocNum"                                     "NumeroEntrada",
    T0."CardCode"                                   "CodFornecedor",
    T0."CardName"                                   "NomeFornecedor",
    T1."BaseEntry"                                  "PCDocEntry",
    (SELECT P."DocNum" FROM OPOR P WHERE P."DocEntry" = T1."BaseEntry" AND T1."BaseType" = 22) "NumeroPC",
    SUM(I2."Quantity")                              "Quantidade",
    T1."Price"                                      "Preco",
    T1."Currency"                                   "Moeda"
FROM OPDN T0
    INNER JOIN PDN1 T1 ON T1."DocEntry" = T0."DocEntry"
    INNER JOIN OITL I1 ON I1."DocEntry" = T1."DocEntry" AND I1."DocLine" = T1."LineNum" AND I1."DocType" = 20
    INNER JOIN ITL1 I2 ON I2."LogEntry" = I1."LogEntry"
    INNER JOIN OBTN B ON B."ItemCode" = I2."ItemCode" AND B."SysNumber" = I2."SysNumber"
WHERE T0."CANCELED" = 'N' AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -24)
GROUP BY T1."ItemCode", T1."WhsCode", B."DistNumber", T0."DocDate", T0."DocNum", T0."CardCode", T0."CardName",
         T1."BaseEntry", T1."BaseType", T1."Price", T1."Currency"
ORDER BY 1, 4
