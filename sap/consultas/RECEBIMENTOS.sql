SELECT
    PC."DocNum"                                     "PedCompra",
    PL."LineNum"                                    "Linha",
    T0."CardCode"                                   "CodFornecedor",
    T0."CardName"                                   "Fornecedor",
    T1."ItemCode"                                   "ItemCode",
    T1."Dscription"                                 "Descricao",
    PL."ShipDate"                                   "DataPrevista",
    T0."DocDate"                                    "DataRecebimento",
    T1."InvQty"                                     "Quantidade",
    T1."LineTotal" / NULLIF(T1."InvQty", 0)         "PrecoUnitario"
FROM OPDN T0
    INNER JOIN PDN1 T1 ON T1."DocEntry" = T0."DocEntry"
    INNER JOIN POR1 PL ON T1."BaseType" = 22 AND PL."DocEntry" = T1."BaseEntry" AND PL."LineNum" = T1."BaseLine"
    INNER JOIN OPOR PC ON PC."DocEntry" = PL."DocEntry"
WHERE T0."CANCELED" = 'N'
  AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -12)
ORDER BY T0."DocDate"
