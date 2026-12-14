SELECT
    H."Code"                                        "Codigo",
    H."Name"                                        "GrupoEconomico",
    L."U_SPS_ItemCode"                              "PA",
    L."U_SPS_VOLUME"                                "LoteMinimo"
FROM "@SPS_CUSTOS_CFGE" H
    INNER JOIN "@SPS_CUSTOS_CFITM" L ON L."Code" = H."Code"
WHERE IFNULL(L."U_SPS_VOLUME", 0) > 0
