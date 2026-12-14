SELECT
    PD."DocEntry"                                   "DocEntry",
    PD."DocNum"                                     "PedLipson",
    LP."LineNum"                                    "Linha",
    PD."NumAtCard"                                  "PedCliente",
    LP."U_ASPS_PO"                                  "POCliente",
    LP."U_ASPS_Vol"                                 "VolumePO",
    LP."U_ASPS_VOL_Pen"                             "SaldoPO",
    PD."CardCode"                                   "CodCliente",
    PN."CardName"                                   "NomeCliente",
    PN."U_SPS_GrpEcon"                              "GrupoEconomico",
    LP."ItemCode"                                   "PA",
    LP."Dscription"                                 "Descricao",
    CI."U_SPS_Referencia"                           "RefCliente",
    LP."Quantity"                                   "Quantidade",
    LP."OpenQty"                                    "QtdAberta",
    LP."ShipDate"                                   "DataEntregaLinha",
    PD."DocDueDate"                                 "DataEntregaCabecalho",
    PD."DocDate"                                    "DataPedido",
    LP."WhsCode"                                    "Deposito",
    LP."Price"                                      "Preco",
    LP."LineTotal" + IFNULL((SELECT SUM(I4."TaxSum") FROM RDR4 I4
                             WHERE I4."DocEntry" = LP."DocEntry" AND I4."LineNum" = LP."LineNum"
                               AND I4."staType" IN (16,17,18)),0)  "TotalComIPI",
    LP."LineTotal" + IFNULL((SELECT SUM(I4."TaxSum") FROM RDR4 I4
                             WHERE I4."DocEntry" = LP."DocEntry" AND I4."LineNum" = LP."LineNum"
                               AND I4."staType" IN (13,14,15)),0)  "TotalComST",
    VD."SlpName"                                    "Vendedor",
    LP."U_ASPS_PO" || PN."U_SPS_GrpEcon"            "LinkOP"
FROM ORDR PD
    INNER JOIN RDR1 LP ON LP."DocEntry" = PD."DocEntry"
    INNER JOIN OCRD PN ON PN."CardCode" = PD."CardCode"
    INNER JOIN OITM CI ON CI."ItemCode" = LP."ItemCode"
    LEFT  JOIN OSLP VD ON VD."SlpCode"  = PD."SlpCode"
WHERE LP."LineStatus" = 'O'
  AND LP."OpenQty"    > 0
  AND PD."CANCELED"   = 'N'
ORDER BY LP."ShipDate", PD."DocNum", PD."DocEntry", LP."LineNum"
