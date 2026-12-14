SELECT
    PN."CardCode"                                   "CardCode",
    PN."CardName"                                   "NomeCliente",
    PN."U_SPS_GrpEcon"                              "GrupoEconomico",
    PN."U_SPS_COMPRADOR"                            "CodPlanejador",
    (SELECT MAX(E."firstName" || ' ' || E."lastName") FROM OHEM E
        WHERE CAST(E."empID" AS NVARCHAR(20)) = CAST(PN."U_SPS_COMPRADOR" AS NVARCHAR(20)))   "NomePlanejador",
    PN."CreditLine"                                 "LimiteCredito",
    IFNULL(PN."Balance", 0) + IFNULL(PN."DNotesBal", 0) + IFNULL(PN."OrdersBal", 0)   "SaldoAberto",
    PN."U_SPS_ContPF"                               "LicencaPF",
    PN."U_SPS_ContPC"                               "LicencaPC",
    PN."U_SPS_ContEX"                               "LicencaEX",
    (SELECT MAX(T7."TaxId0") FROM CRD7 T7 WHERE T7."CardCode" = PN."CardCode")   "CNPJ",
    (SELECT MAX(A."State") FROM CRD1 A WHERE A."CardCode" = PN."CardCode"
        AND A."AdresType" = 'S' AND A."Address" = PN."ShipToDef")               "UF",
    (SELECT MAX(A."State") FROM CRD1 A WHERE A."CardCode" = PN."CardCode"
        AND A."AdresType" = 'B' AND A."Address" = PN."BillToDef")               "UFCobranca"
FROM OCRD PN
    LEFT JOIN OSLP SP ON SP."SlpCode" = PN."SlpCode"
WHERE PN."CardType" = 'C'
  AND PN."frozenFor" = 'N'
  AND IFNULL(PN."U_SPS_GrpEcon", '') <> ''
ORDER BY PN."CardCode"
