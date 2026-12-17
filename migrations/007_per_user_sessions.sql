BEGIN;

GRANT SELECT ON cobranzas.app_user_entity
    TO rol_analista, rol_supervisor;

GRANT EXECUTE ON FUNCTION cobranzas.create_app_login(text, text, text)
    TO rol_administrador;

GRANT EXECUTE ON FUNCTION cobranzas.manage_app_login(text, text, text, text, boolean)
    TO rol_administrador;

COMMIT;
