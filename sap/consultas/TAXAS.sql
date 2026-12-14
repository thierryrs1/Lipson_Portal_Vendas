SELECT
    T."Currency"                                    "Moeda",
    T."RateDate"                                    "Data",
    T."Rate"                                        "Taxa"
FROM ORTT T
WHERE T."RateDate" >= ADD_DAYS(CURRENT_DATE, -120)
ORDER BY T."Currency", T."RateDate"
