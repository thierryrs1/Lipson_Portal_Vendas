DO (IN usuario NVARCHAR(50) => ?)
BEGIN

    IF EXISTS (
        SELECT 1
        FROM "OUSR"
        WHERE UPPER("USER_CODE") = UPPER(:usuario)
          AND "SUPERUSER" = 'Y'
    ) THEN

        SELECT
            T1."Code" AS "U_SPS_GrpEcon",
            T1."Name"
        FROM
            "OUSR" T0
        CROSS JOIN
            "@SPS_GRUPOECONOMICO" T1
        WHERE
            UPPER(T0."USER_CODE") = UPPER(:usuario)
            AND LENGTH(T0."USER_CODE") <= 20
        ORDER BY
            2;

    ELSE

        SELECT
            T1."U_SPS_GrpEcon",
            T2."Name"
        FROM
            "OUSR" T0
        INNER JOIN
            "@SPS_MATPLAN_CLIENTE" T1 ON T0."USERID" = T1."U_SPS_Usuario"
        INNER JOIN
            "@SPS_GRUPOECONOMICO" T2 ON T1."U_SPS_GrpEcon" = T2."Code"
        WHERE
            UPPER(T0."USER_CODE") = UPPER(:usuario)
            AND LENGTH(T0."USER_CODE") <= 20
        ORDER BY
            2;

    END IF;

END;
