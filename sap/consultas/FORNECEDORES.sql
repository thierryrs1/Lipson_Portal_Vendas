SELECT
    PN."CardCode"                                   "CodFornecedor",
    PN."CardName"                                   "NomeFornecedor",
    PN."E_Mail"                                     "Email",
    (SELECT MIN(C."E_MailL") FROM OCPR C WHERE C."CardCode" = PN."CardCode" AND IFNULL(C."E_MailL", '') <> '')   "EmailCopia",
    PN."U_SPS_ContPF"                               "LicencaPF",
    PN."U_SPS_ContPC"                               "LicencaPC",
    PN."U_SPS_ContEX"                               "LicencaEX",
    PN."U_SPS_GrpEcon"                              "GrupoEconomico",
    CASE WHEN PN."frozenFor" = 'Y' THEN 'N' ELSE 'S' END   "Ativo"
FROM OCRD PN
WHERE PN."CardType" = 'S'
ORDER BY PN."CardCode"
