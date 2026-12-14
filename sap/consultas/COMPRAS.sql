SELECT
    T0."DocNum"                                     "PedCompra",
    T0."DocEntry"                                   "DocEntryPC",
    T0."BPLId"                                      "Filial",
    T1."LineNum"                                    "Linha",
    T0."CardCode"                                   "CodFornecedor",
    T0."CardName"                                   "Fornecedor",
    T1."ItemCode"                                   "ItemCode",
    T1."Dscription"                                 "Descricao",
    T1."WhsCode"                                    "Deposito",
    T1."ShipDate"                                   "DataEntrega",
    T1."Quantity"                                   "QtdPedidaUMCompra",
    T1."OpenQty"                                    "QtdAbertaUMCompra",
    T1."unitMsr"                                    "UMCompra",
    T1."InvQty" * (T1."OpenQty" / NULLIF(T1."Quantity", 0))   "QtdAbertaUMEstoque",
    T1."LineTotal" / NULLIF(T1."Quantity", 0)        "PrecoUnitario",
    T0."DocDate"                                    "DataPedido",
    CASE WHEN IFNULL(T0."U_SPS_UID", '') <> '' THEN 'MRP SPS' ELSE 'SAP' END   "OrigemPC"
FROM OPOR T0
    INNER JOIN POR1 T1 ON T1."DocEntry" = T0."DocEntry"
WHERE T1."LineStatus" = 'O'
  AND T0."CANCELED"   = 'N'
  AND T1."OpenQty"    > 0
ORDER BY T1."ItemCode", T1."ShipDate", T0."DocEntry", T1."LineNum"
