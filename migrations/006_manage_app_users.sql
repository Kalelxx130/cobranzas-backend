BEGIN;

CREATE OR REPLACE FUNCTION cobranzas.manage_app_login(
    p_username text,
    p_new_username text,
    p_password text,
    p_app_role text,
    p_enabled boolean
)
RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = pg_catalog, cobranzas
AS $function$
DECLARE
    v_is_admin boolean;
    v_is_analyst boolean;
    v_is_supervisor boolean;
    v_role_exists boolean;
BEGIN
    IF p_username IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'La cuenta es obligatoria.';
    END IF;

    IF p_new_username IS NULL OR p_new_username !~ '^[a-z][a-z0-9_]{0,62}$' THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'El usuario debe contener solo letras minúsculas, números y guion bajo.';
    END IF;

    IF p_app_role IS NULL OR p_app_role NOT IN ('rol_analista', 'rol_supervisor') THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'Solo se permiten los roles de analista o supervisor.';
    END IF;

    IF p_enabled IS NULL THEN
        RAISE EXCEPTION USING ERRCODE = '22023', MESSAGE = 'El estado de la cuenta es obligatorio.';
    END IF;

    IF p_password IS NOT NULL
       AND (char_length(p_password) < 12 OR char_length(p_password) > 128) THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'La contraseña debe tener entre 12 y 128 caracteres.';
    END IF;

    SELECT pg_catalog.pg_has_role(p_username, 'rol_administrador', 'MEMBER'),
           pg_catalog.pg_has_role(p_username, 'rol_analista', 'MEMBER'),
           pg_catalog.pg_has_role(p_username, 'rol_supervisor', 'MEMBER')
      INTO v_is_admin, v_is_analyst, v_is_supervisor
      FROM pg_catalog.pg_roles
     WHERE rolname = p_username;

    IF NOT FOUND THEN
        RAISE EXCEPTION USING ERRCODE = '42704', MESSAGE = 'No se encontró la cuenta.';
    END IF;

    IF p_username = SESSION_USER OR v_is_admin THEN
        RAISE EXCEPTION USING
            ERRCODE = '42501',
            MESSAGE = 'No se puede modificar una cuenta administradora o de servicio.';
    END IF;

    IF NOT COALESCE(v_is_analyst, false) AND NOT COALESCE(v_is_supervisor, false) THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'La cuenta no tiene un rol de aplicación asignado.';
    END IF;

    SELECT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_roles
         WHERE rolname = p_app_role
           AND NOT rolcanlogin
    )
      INTO v_role_exists;

    IF NOT v_role_exists THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'El grupo de permisos de la aplicación no existe.';
    END IF;

    IF p_new_username <> p_username
       AND EXISTS (
           SELECT 1
             FROM pg_catalog.pg_roles
            WHERE rolname = p_new_username
       ) THEN
        RAISE EXCEPTION USING
            ERRCODE = '42710',
            MESSAGE = 'Ya existe una cuenta PostgreSQL con ese usuario.';
    END IF;

    IF p_new_username <> p_username THEN
        EXECUTE pg_catalog.format(
            'ALTER ROLE %I RENAME TO %I',
            p_username,
            p_new_username
        );
        UPDATE cobranzas.app_user_entity
           SET username = p_new_username
         WHERE username = p_username;
    END IF;

    EXECUTE pg_catalog.format('REVOKE %I FROM %I', 'rol_analista', p_new_username);
    EXECUTE pg_catalog.format('REVOKE %I FROM %I', 'rol_supervisor', p_new_username);
    EXECUTE pg_catalog.format('GRANT %I TO %I', p_app_role, p_new_username);

    IF p_password IS NOT NULL THEN
        EXECUTE pg_catalog.format(
            'ALTER ROLE %I PASSWORD %L',
            p_new_username,
            p_password
        );
    END IF;

    IF p_enabled THEN
        EXECUTE pg_catalog.format('ALTER ROLE %I LOGIN', p_new_username);
    ELSE
        EXECUTE pg_catalog.format('ALTER ROLE %I NOLOGIN', p_new_username);
    END IF;
END;
$function$;

REVOKE ALL ON FUNCTION cobranzas.manage_app_login(text, text, text, text, boolean)
    FROM PUBLIC;

GRANT EXECUTE ON FUNCTION cobranzas.manage_app_login(text, text, text, text, boolean)
    TO rol_administrador;

COMMIT;
