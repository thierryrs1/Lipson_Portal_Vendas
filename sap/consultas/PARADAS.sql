SELECT
    S."APLATZ_ID"                                   "Recurso",
    S."DATUM_VON"                                   "Inicio",
    S."DATUM_BIS"                                   "Fim",
    CASE WHEN S."DATUM_BIS" < '2049-01-01'
         THEN SECONDS_BETWEEN(S."DATUM_VON", S."DATUM_BIS") / 60 ELSE 0 END
                                                    "Minutos",
    IFNULL(S."GRUNDINFO", S."GRUNDID")              "Motivo",
    S."GRUNDID"                                     "GrupoMotivo",
    S."PERS_ID"                                     "Operador"
FROM BEAS_APLATZ_STILLSTAND S
WHERE S."DATUM_VON" >= ADD_DAYS(CURRENT_DATE, -90)
ORDER BY S."DATUM_VON"
