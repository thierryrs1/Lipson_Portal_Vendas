SELECT
    'LIPSON'                                        "Tabela",
    CAST('00000073' AS NVARCHAR(50))                "GrupoEconomico",
    CAST(NULL AS NVARCHAR(50))                      "CodCliente",
    L."Code"                                        "ItemCode",
    L."U_LeadTime"                                  "LeadTime",
    L."U_LeadTime1"                                 "LeadTimeTeorico",
    L."U_ValidFrom"                                 "ValidFrom"
FROM "@ASPS_PLS_LIN" L
UNION ALL
SELECT
    'CLIENTE',
    CAST(C."U_SPS_GrpEcon" AS NVARCHAR(50)),
    CAST(H."U_CardCode" AS NVARCHAR(50)),
    L."U_ItemCode",
    L."U_LeadTime",
    L."U_LeadTime1",
    L."U_ValidFrom"
FROM "@ASPS_PLC_CAB" H
    INNER JOIN OCRD C ON C."CardCode" = H."U_CardCode"
    INNER JOIN "@ASPS_PLC_LIN" L ON L."Code" = H."Code"
