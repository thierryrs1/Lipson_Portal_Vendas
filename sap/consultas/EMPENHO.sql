SELECT
    E."U_SPS_ItemCode"                              "ItemCode",
    E."U_SPS_DistNumber"                            "Lote",
    E."U_SPS_BELNRID"                               "OP",
    E."U_SPS_BELPOSID"                              "Posicao",
    SUM(E."U_SPS_Quantity")                         "QtdEmpenhada"
FROM "@SPS_WMS_EMPENHO" E
GROUP BY E."U_SPS_ItemCode", E."U_SPS_DistNumber", E."U_SPS_BELNRID", E."U_SPS_BELPOSID"
ORDER BY E."U_SPS_ItemCode", E."U_SPS_DistNumber", E."U_SPS_BELNRID", E."U_SPS_BELPOSID"
