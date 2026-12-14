SELECT
    C."ItemCode"                                    "ItemCode",
    C."CardCode"                                    "CodCliente",
    C."Substitute"                                  "CodigoNoCliente"
FROM OSCN C
    INNER JOIN OCRD PN ON PN."CardCode" = C."CardCode"
WHERE PN."CardType" = 'C'
ORDER BY C."ItemCode", C."CardCode"
