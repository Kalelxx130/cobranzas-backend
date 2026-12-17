BEGIN;

CREATE TABLE IF NOT EXISTS cobranzas.app_user_entity (
    username    text NOT NULL,
    id_ue       integer NOT NULL
                REFERENCES cobranzas.unidad_ejecutora(id_ue) ON DELETE CASCADE,
    assigned_by text NOT NULL,
    assigned_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (username, id_ue)
);

CREATE INDEX IF NOT EXISTS ix_app_user_entity_id_ue
    ON cobranzas.app_user_entity (id_ue);

GRANT SELECT, INSERT, UPDATE, DELETE
    ON cobranzas.app_user_entity
    TO rol_administrador;

CREATE OR REPLACE FUNCTION cobranzas.create_app_login(
    p_username text,
    p_password text,
    p_app_role text
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog
AS $function$
BEGIN
    IF p_username IS NULL OR p_username !~ '^[a-z][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'El usuario debe contener solo letras minúsculas, números y guion bajo.';
    END IF;

    IF p_password IS NULL OR char_length(p_password) < 12 OR char_length(p_password) > 128 THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'La contraseña debe tener entre 12 y 128 caracteres.';
    END IF;

    IF p_app_role IS NULL OR p_app_role NOT IN ('rol_analista', 'rol_supervisor') THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'Solo se pueden crear cuentas de analista o supervisor.';
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_roles
         WHERE rolname = p_app_role
           AND NOT rolcanlogin
    ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'El grupo de permisos de la aplicación no existe.';
    END IF;

    EXECUTE pg_catalog.format(
        'CREATE ROLE %I LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD %L IN ROLE %I',
        p_username,
        p_password,
        p_app_role
    );
END;
$function$;

REVOKE ALL ON FUNCTION cobranzas.create_app_login(text, text, text) FROM PUBLIC;

GRANT EXECUTE ON FUNCTION cobranzas.create_app_login(text, text, text)
    TO rol_administrador;

COMMIT;
