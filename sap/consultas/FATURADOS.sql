SELECT
    T0."DocDate"                                    "DataNF",
    T0."Serial"                                     "NumeroNF",
    'NF'                                            "Tipo",
    T0."CardCode"                                   "CodCliente",
    PN."CardName"                                   "NomeCliente",
    PN."U_SPS_GrpEcon"                              "GrupoEconomico",
    T1."ItemCode"                                   "PA",
    T1."Dscription"                                 "Descricao",
    T1."Quantity"                                   "Quantidade",
    T1."LineTotal"                                  "ValorSemImpostos",
    T1."LineTotal" + IFNULL((SELECT SUM(I4."TaxSum") FROM INV4 I4
                             WHERE I4."DocEntry" = T1."DocEntry" AND I4."LineNum" = T1."LineNum"
                               AND I4."staType" IN (16,17,18)), 0)  "ValorComIPI",
    IFNULL(PV."DocNum", T1."BaseRef")              "PedLipson",
    RL."LineNum"                                    "LinhaPedido",
    RL."ShipDate"                                   "DataEntregaPedido",
    RL."Quantity"                                   "QtdPedida",
    T1."Price"                                      "PrecoUnitario",
    E12."StateS"                                    "UF",
    RL."U_ASPS_PO"                                  "POCliente"
FROM OINV T0
    LEFT  JOIN INV12 E12 ON E12."DocEntry" = T0."DocEntry"
    INNER JOIN INV1 T1 ON T1."DocEntry" = T0."DocEntry"
    INNER JOIN OCRD PN ON PN."CardCode" = T0."CardCode"
    LEFT  JOIN DLN1 DL ON T1."BaseType" = 15 AND DL."DocEntry" = T1."BaseEntry" AND DL."LineNum" = T1."BaseLine"
    LEFT  JOIN RDR1 RL ON (T1."BaseType" = 17 AND RL."DocEntry" = T1."BaseEntry" AND RL."LineNum" = T1."BaseLine")
                       OR (DL."BaseType" = 17 AND RL."DocEntry" = DL."BaseEntry" AND RL."LineNum" = DL."BaseLine")
    LEFT  JOIN ORDR PV ON PV."DocEntry" = RL."DocEntry"
WHERE T0."CANCELED" = 'N'
  AND T1."ItemCode" LIKE 'PA%'
  AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -13)
UNION ALL
SELECT
    T0."DocDate", T0."Serial", 'DEVOLUÇÃO', T0."CardCode", PN."CardName", PN."U_SPS_GrpEcon",
    T1."ItemCode", T1."Dscription", -T1."Quantity", -T1."LineTotal",
    -(T1."LineTotal" + IFNULL((SELECT SUM(R4."TaxSum") FROM RIN4 R4
                               WHERE R4."DocEntry" = T1."DocEntry" AND R4."LineNum" = T1."LineNum"
                                 AND R4."staType" IN (16,17,18)), 0)),
    T1."BaseRef", NULL, NULL, NULL, T1."Price", E12."StateS", NULL
FROM ORIN T0
    LEFT  JOIN RIN12 E12 ON E12."DocEntry" = T0."DocEntry"
    INNER JOIN RIN1 T1 ON T1."DocEntry" = T0."DocEntry"
    INNER JOIN OCRD PN ON PN."CardCode" = T0."CardCode"
WHERE T0."CANCELED" = 'N'
  AND T1."ItemCode" LIKE 'PA%'
  AND T0."DocDate" >= ADD_MONTHS(CURRENT_DATE, -13)
ORDER BY 1
