SELECT
    PN."CardCode"                                   "CardCode",
    PN."MainUsage"                                  "UsoPrincipal",
    U."Usage"                                       "NomeUsoPrincipal"
FROM OCRD PN
    LEFT JOIN OUSG U ON U."ID" = PN."MainUsage"
WHERE PN."CardType" = 'C'
  AND PN."frozenFor" = 'N'
ORDER BY PN."CardCode"
