BEGIN;

ALTER TABLE cobranzas.base4_registro
    ADD COLUMN IF NOT EXISTS datos_corregidos jsonb,
    ADD COLUMN IF NOT EXISTS correccion_pendiente_admin boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS cobranzas.base4_revision_permiso (
    username       text PRIMARY KEY,
    habilitado     boolean NOT NULL DEFAULT false,
    actualizado_por text NOT NULL,
    actualizado_en timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cobranzas.base4_revision_historial (
    id_cambio          bigserial PRIMARY KEY,
    id_base4_registro  bigint NOT NULL REFERENCES cobranzas.base4_registro(id_base4_registro),
    usuario            text NOT NULL,
    accion             text NOT NULL CHECK (accion IN ('CORRECCION_ENVIADA', 'CORRECCION_APROBADA')),
    cambios            jsonb NOT NULL,
    creado_en          timestamptz NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_base4_revision_historial_registro
    ON cobranzas.base4_revision_historial (id_base4_registro, creado_en DESC);

CREATE OR REPLACE FUNCTION cobranzas.can_edit_base4_review(p_username text)
RETURNS boolean
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'cobranzas', 'pg_catalog'
AS $function$
BEGIN
    IF p_username IS DISTINCT FROM SESSION_USER THEN
        RETURN false;
    END IF;
    IF pg_catalog.pg_has_role(SESSION_USER, 'rol_administrador', 'MEMBER') THEN
        RETURN true;
    END IF;
    IF NOT (
        pg_catalog.pg_has_role(SESSION_USER, 'rol_analista', 'MEMBER')
        OR pg_catalog.pg_has_role(SESSION_USER, 'rol_supervisor', 'MEMBER')
    ) THEN
        RETURN false;
    END IF;
    RETURN EXISTS (
        SELECT 1
          FROM cobranzas.base4_revision_permiso p
         WHERE p.username = SESSION_USER
           AND p.habilitado
    );
END
$function$;

CREATE OR REPLACE FUNCTION cobranzas.save_base4_correction(
    p_id_base4_registro bigint,
    p_changes jsonb
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path TO 'cobranzas', 'pg_catalog'
AS $function$
DECLARE
    v_username text := SESSION_USER;
    v_assigned_username text;
    v_source jsonb;
    v_values jsonb;
    v_field text;
    v_index integer;
    v_indices jsonb := '{
        "contract": 8,
        "contract_date": 9,
        "paternal_surname": 11,
        "maternal_surname": 12,
        "names": 13,
        "worker_code": 15,
        "dni": 17,
        "entity": 31,
        "installments": 32,
        "installment_amount": 33,
        "credit_total": 34,
        "condition": 37,
        "sale_type": 40,
        "saldo_pendiente": 263,
        "operation_state": 266
    }'::jsonb;
BEGIN
    IF p_changes IS NULL
       OR jsonb_typeof(p_changes) IS DISTINCT FROM 'object' THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Correcciones BASE4 no válidas.';
    END IF;
    IF jsonb_object_length(p_changes) = 0
       OR jsonb_object_length(p_changes) > 15 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Correcciones BASE4 no válidas.';
    END IF;
    IF NOT cobranzas.can_edit_base4_review(v_username) THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'No tienes permiso para corregir alertas BASE4.';
    END IF;

    SELECT i.usuario_asignado,
           COALESCE(b.datos_corregidos, b.datos_origen)
      INTO v_assigned_username, v_source
      FROM cobranzas.base4_registro b
      JOIN cobranzas.base4_importacion i
        ON i.id_base4_importacion = b.id_base4_importacion
     WHERE b.id_base4_registro = p_id_base4_registro
       AND b.estado_migracion = 'PENDIENTE_REVISION'
     FOR UPDATE OF b;
    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = 'P0002', MESSAGE = 'La alerta BASE4 ya no está pendiente.';
    END IF;
    IF NOT pg_catalog.pg_has_role(v_username, 'rol_administrador', 'MEMBER')
       AND v_assigned_username IS DISTINCT FROM v_username THEN
        RAISE EXCEPTION USING ERRCODE = '42501', MESSAGE = 'La alerta no está asignada a tu usuario.';
    END IF;

    v_values := v_source -> 'values';
    IF jsonb_typeof(v_values) IS DISTINCT FROM 'array' THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'No se pudieron leer los datos BASE4 originales.';
    END IF;
    IF jsonb_array_length(v_values) <= 266 THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'No se pudieron leer los datos BASE4 originales.';
    END IF;
    FOR v_field IN SELECT jsonb_object_keys(p_changes)
    LOOP
        IF NOT (v_indices ? v_field) THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Campo de corrección BASE4 no permitido.';
        END IF;
        IF jsonb_typeof(p_changes -> v_field) NOT IN ('string', 'null') THEN
            RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'Los valores de corrección deben ser texto.';
        END IF;
        v_index := (v_indices ->> v_field)::integer;
        v_values := jsonb_set(v_values, ARRAY[v_index::text], p_changes -> v_field, true);
    END LOOP;

    v_source := jsonb_set(v_source, '{values}', v_values, false);
    UPDATE cobranzas.base4_registro
       SET datos_corregidos = v_source,
           correccion_pendiente_admin = true
     WHERE id_base4_registro = p_id_base4_registro;

    INSERT INTO cobranzas.base4_revision_historial
        (id_base4_registro, usuario, accion, cambios)
    VALUES
        (p_id_base4_registro, v_username, 'CORRECCION_ENVIADA', p_changes);
END
$function$;

REVOKE ALL ON FUNCTION cobranzas.can_edit_base4_review(text) FROM PUBLIC;
REVOKE ALL ON FUNCTION cobranzas.save_base4_correction(bigint, jsonb) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION cobranzas.can_edit_base4_review(text)
    TO rol_administrador, rol_supervisor, rol_analista;
GRANT EXECUTE ON FUNCTION cobranzas.save_base4_correction(bigint, jsonb)
    TO rol_administrador, rol_supervisor, rol_analista;

GRANT SELECT, INSERT, UPDATE, DELETE
    ON cobranzas.base4_revision_permiso
    TO rol_administrador;
GRANT SELECT, INSERT
    ON cobranzas.base4_revision_historial
    TO rol_administrador;
GRANT USAGE, SELECT
    ON SEQUENCE cobranzas.base4_revision_historial_id_cambio_seq
    TO rol_administrador;

COMMIT;
