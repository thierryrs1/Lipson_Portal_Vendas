SELECT E."ItemCode", E."Deposito", W."WhsName" "NomeDeposito", E."Posicao", E."Lote", BT."ExpDate" "Validade",
       E."Quantidade", BT."InDate" "DataEntrada",
       CASE BT."Status" WHEN '2' THEN 'Bloqueado' WHEN '1' THEN 'Pendente' ELSE 'Liberado' END "StatusLote",
       CAST(OPL."OP" AS NVARCHAR(30)) "OrdemdeFabricacao", R."U_ASPS_PO" "PO"
FROM (
    SELECT IT."ItemCode", IT."WhsCode" "Deposito", CAST('' AS NVARCHAR(228)) "Posicao",
           CAST(IT."BatchNum" AS NVARCHAR(100)) "Lote", IT."Quantity" "Quantidade"
    FROM OIBT IT INNER JOIN OWHS W1 ON W1."WhsCode" = IT."WhsCode"
    WHERE IT."Quantity" > 0 AND IFNULL(W1."BinActivat", 'N') = 'N'
    UNION ALL
    SELECT Q."ItemCode", Q."WhsCode", CAST(B."BinCode" AS NVARCHAR(228)), CAST(BN."DistNumber" AS NVARCHAR(100)), Q."OnHandQty"
    FROM OBBQ Q
        INNER JOIN OBTN BN ON BN."AbsEntry" = Q."SnBMDAbs"
        INNER JOIN OBIN B ON B."AbsEntry" = Q."BinAbs"
    WHERE Q."OnHandQty" > 0
    UNION ALL
    SELECT IW."ItemCode", IW."WhsCode", CAST('' AS NVARCHAR(228)), CAST('' AS NVARCHAR(100)), IW."OnHand"
    FROM OITW IW
        INNER JOIN OITM I ON I."ItemCode" = IW."ItemCode"
        INNER JOIN OWHS W2 ON W2."WhsCode" = IW."WhsCode"
    WHERE IW."OnHand" > 0 AND IFNULL(I."ManBtchNum", 'N') = 'N' AND IFNULL(W2."BinActivat", 'N') = 'N'
    UNION ALL
    SELECT IQ."ItemCode", IQ."WhsCode", CAST(B2."BinCode" AS NVARCHAR(228)), CAST('' AS NVARCHAR(100)), IQ."OnHandQty"
    FROM OIBQ IQ
        INNER JOIN OITM I2 ON I2."ItemCode" = IQ."ItemCode"
        INNER JOIN OBIN B2 ON B2."AbsEntry" = IQ."BinAbs"
    WHERE IQ."OnHandQty" > 0 AND IFNULL(I2."ManBtchNum", 'N') = 'N'
) E
    INNER JOIN OWHS W ON W."WhsCode" = E."Deposito"
    LEFT JOIN OBTN BT ON BT."ItemCode" = E."ItemCode" AND BT."DistNumber" = E."Lote" AND E."Lote" <> ''
    LEFT JOIN (
        SELECT L."ItemCode", T1."SysNumber", MAX(G."U_beas_belnrid") "OP"
        FROM OITL L
            INNER JOIN ITL1 T1 ON T1."LogEntry" = L."LogEntry"
            INNER JOIN IGN1 G ON G."DocEntry" = L."DocEntry" AND G."LineNum" = L."DocLine"
        WHERE L."DocType" = 59 AND G."U_beas_belnrid" IS NOT NULL
        GROUP BY L."ItemCode", T1."SysNumber"
    ) OPL ON OPL."ItemCode" = BT."ItemCode" AND OPL."SysNumber" = BT."SysNumber"
    LEFT JOIN BEAS_FTPOS FP ON FP."BELNR_ID" = OPL."OP" AND FP."BELPOS_ID" = 10
    LEFT JOIN RDR1 R ON R."DocEntry" = FP."DocEntry" AND R."LineNum" = FP."AUFTRAGPOS"
ORDER BY 1, 2, 4, 5
