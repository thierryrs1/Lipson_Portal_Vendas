SELECT
    WH."WhsCode"                                    "Deposito",
    WH."WhsName"                                    "NomeDeposito",
    WH."U_SPS_CardCode"                             "CodParceiro",
    IFNULL(PN."U_SPS_GrpEcon", '00000073')          "GrupoEconomico",
    GE."Name"                                       "NomeGrupo"
FROM OWHS WH
    LEFT JOIN OCRD PN ON PN."CardCode" = WH."U_SPS_CardCode"
    LEFT JOIN "@SPS_GRUPOECONOMICO" GE ON GE."Code" = IFNULL(PN."U_SPS_GrpEcon", '00000073')
ORDER BY WH."WhsCode"
