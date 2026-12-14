SELECT
    W."ItemCode", W."WhsCode" "Deposito", IFNULL(W."Locked", 'N') "Bloqueado"
FROM OITW W
WHERE RIGHT(W."WhsCode", 3) IN ('-05', '-35')
ORDER BY W."ItemCode", W."WhsCode"
