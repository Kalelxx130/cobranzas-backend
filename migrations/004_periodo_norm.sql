BEGIN;

CREATE OR REPLACE FUNCTION cobranzas.periodo_norm(periodo_value text)
RETURNS text
LANGUAGE sql
IMMUTABLE
STRICT
PARALLEL SAFE
AS $function$
    SELECT CASE
        WHEN btrim(periodo_value) ~ '^[0-9]{4}(0[1-9]|1[0-2])$'
            THEN substring(btrim(periodo_value) FROM 1 FOR 4)
                 || '-' || substring(btrim(periodo_value) FROM 5 FOR 2)
        WHEN btrim(periodo_value) ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'
            THEN btrim(periodo_value)
        ELSE NULL
    END
$function$;

GRANT EXECUTE ON FUNCTION cobranzas.periodo_norm(text)
    TO rol_administrador, rol_supervisor, rol_analista;

COMMIT;
