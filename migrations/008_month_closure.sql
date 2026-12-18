BEGIN;

CREATE TABLE IF NOT EXISTS cobranzas.mes_cobranza (
    periodo     text PRIMARY KEY,
    estado      text NOT NULL DEFAULT 'ABIERTO',
    cerrado_en  timestamptz,
    cerrado_por text
);

ALTER TABLE cobranzas.mes_cobranza
    ADD COLUMN IF NOT EXISTS estado text NOT NULL DEFAULT 'ABIERTO';
ALTER TABLE cobranzas.mes_cobranza
    ADD COLUMN IF NOT EXISTS cerrado_en timestamptz;
ALTER TABLE cobranzas.mes_cobranza
    ADD COLUMN IF NOT EXISTS cerrado_por text;
ALTER TABLE cobranzas.mes_cobranza
    ALTER COLUMN estado SET DEFAULT 'ABIERTO';

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
         WHERE conrelid = 'cobranzas.mes_cobranza'::regclass
           AND conname = 'ck_mes_cobranza_estado'
    ) THEN
        ALTER TABLE cobranzas.mes_cobranza
            ADD CONSTRAINT ck_mes_cobranza_estado
            CHECK (estado IN ('ABIERTO', 'CERRADO'));
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
         WHERE conrelid = 'cobranzas.mes_cobranza'::regclass
           AND conname = 'ck_mes_cobranza_periodo'
    ) THEN
        ALTER TABLE cobranzas.mes_cobranza
            ADD CONSTRAINT ck_mes_cobranza_periodo
            CHECK (periodo ~ '^[0-9]{6}$');
    END IF;
END
$migration$;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_index i
          JOIN pg_catalog.pg_attribute a
            ON a.attrelid = i.indrelid
           AND a.attnum = i.indkey[0]
         WHERE i.indrelid = 'cobranzas.mes_cobranza'::regclass
           AND i.indisunique
           AND i.indnkeyatts = 1
           AND a.attname = 'periodo'
    ) THEN
        CREATE UNIQUE INDEX ux_mes_cobranza_periodo
            ON cobranzas.mes_cobranza (periodo);
    END IF;
END
$migration$;

ALTER TABLE cobranzas.seguimiento
    ADD COLUMN IF NOT EXISTS fecha_cobranza date;
ALTER TABLE cobranzas.recaudacion
    ADD COLUMN IF NOT EXISTS banco text;
ALTER TABLE cobranzas.recaudacion
    ADD COLUMN IF NOT EXISTS codigo_oficina text;
ALTER TABLE cobranzas.envio_detalle
    ADD COLUMN IF NOT EXISTS estado_mensual text,
    ADD COLUMN IF NOT EXISTS mes_detalle text;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
         WHERE conrelid = 'cobranzas.envio_detalle'::regclass
           AND conname = 'ck_envio_detalle_estado_mensual'
    ) THEN
        ALTER TABLE cobranzas.envio_detalle
            ADD CONSTRAINT ck_envio_detalle_estado_mensual
            CHECK (
                estado_mensual IS NULL
                OR estado_mensual IN (
                    'PLANILLA_VISO',
                    'PLANILLA_REITERATIVO',
                    'CONTADO',
                    'SEMI_CONTADO',
                    'PAGO_DIRECTO_OBSERVADO',
                    'PAGO_DIRECTO',
                    'SUSPENDIDO_RECLAMO',
                    'SUSPENDIDO_VISO',
                    'SUSPENDIDO_CONVENIO',
                    'CANCELADO',
                    'ANULADO',
                    'POTENCIAL_CANCELACION',
                    'PROCESO_ANULACION'
                )
            );
    END IF;
    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_constraint
         WHERE conrelid = 'cobranzas.envio_detalle'::regclass
           AND conname = 'ck_envio_detalle_mes_detalle'
    ) THEN
        ALTER TABLE cobranzas.envio_detalle
            ADD CONSTRAINT ck_envio_detalle_mes_detalle
            CHECK (
                mes_detalle IS NULL
                OR mes_detalle IN (
                    'SOBREGIRADO',
                    'SIN_DSCTO_MOTIVO',
                    'SIN_DSCTO_USUARIO_NO_LABORA',
                    'SIN_DSCTO_LSGH_MATERNIDAD',
                    'SIN_DSCTO_LSGH_SALUD',
                    'SIN_DSCTO_PERSONAL_NOMBRADO_CAS',
                    'SIN_DSCTO_RECLAMO_ENTIDAD',
                    'SIN_DSCTO_VISO',
                    'SIN_DSCTO_NO_FIGURA_PADRON',
                    'SIN_PROCESO_MOTIVO',
                    'SIN_PROCESO_ERROR_SISTEMA',
                    'SIN_PROCESO_SOLICITAN_CONVENIO',
                    'SIN_PROCESO_SOLICITAN_VISO',
                    'SIN_PROCESO_FIRMA_MANUSCRITA',
                    'SIN_PROCESO_RECLAMO_ENTIDAD',
                    'DSCTO_FRACCIONADO_MOTIVO'
                )
            );
    END IF;
END
$migration$;

GRANT INSERT (id_ue, periodo, id_analista, cantidad_registros, importe_total, estado_liberacion)
    ON cobranzas.envio TO rol_supervisor;
GRANT UPDATE (es_vigente, fecha_envio, numero_documento)
    ON cobranzas.envio TO rol_supervisor;
GRANT INSERT (
    id_envio, id_operacion, dni, nombre_completo, importe_enviado,
    cuotas_a_descontar, importe_proyectado, registrado_por
)
    ON cobranzas.envio_detalle TO rol_supervisor;
GRANT UPDATE (
    estado_trabajador, importe_descontado, importe_proyectado,
    id_motivo, estado_mensual, mes_detalle, fecha_estado, registrado_por
)
    ON cobranzas.envio_detalle TO rol_supervisor;
GRANT INSERT (
    id_envio, estado_recepcion, fecha_recepcion,
    estado_procesamiento, fecha_cobranza
)
    ON cobranzas.seguimiento TO rol_supervisor;
GRANT UPDATE (
    estado_recepcion, fecha_recepcion, estado_procesamiento, fecha_cobranza
)
    ON cobranzas.seguimiento TO rol_supervisor;
GRANT INSERT (
    id_ue, periodo, fecha_recepcion, medio, referencia, importe_recibido,
    importe_depositado, banco, codigo_oficina, gestion_por,
    id_representante, modalidad, courier, guia_envio, fecha_recojo,
    fecha_deposito, comision, comision_pagada, fecha_pago_comision,
    registrado_por, observaciones
)
    ON cobranzas.recaudacion TO rol_supervisor;
GRANT UPDATE (
    fecha_recepcion, medio, referencia, importe_recibido,
    importe_depositado, banco, codigo_oficina, gestion_por,
    id_representante, modalidad, courier, guia_envio, fecha_recojo,
    fecha_deposito, comision, comision_pagada, fecha_pago_comision,
    registrado_por, observaciones
)
    ON cobranzas.recaudacion TO rol_supervisor;
GRANT INSERT (nombre) ON cobranzas.courier TO rol_supervisor;
GRANT USAGE, SELECT
    ON SEQUENCE cobranzas.envio_id_envio_seq,
                cobranzas.envio_detalle_id_detalle_seq,
                cobranzas.recaudacion_id_recaudacion_seq
    TO rol_supervisor;

CREATE OR REPLACE FUNCTION cobranzas.fn_mes_cobranza_validar_cierre()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, cobranzas
AS $function$
DECLARE
    v_requiere_validacion boolean := false;
BEGIN
    IF TG_OP = 'UPDATE' AND OLD.periodo IS DISTINCT FROM NEW.periodo THEN
        RAISE EXCEPTION USING
            ERRCODE = '22023',
            MESSAGE = 'No se puede cambiar el periodo de cobranza.';
    END IF;

    IF TG_OP = 'UPDATE'
       AND OLD.estado = 'CERRADO'
       AND NEW.estado = 'ABIERTO' THEN
        IF NOT pg_catalog.pg_has_role(SESSION_USER, 'rol_administrador', 'MEMBER') THEN
            RAISE EXCEPTION USING
                ERRCODE = '42501',
                MESSAGE = 'Solo un administrador puede reabrir el mes.';
        END IF;
        NEW.cerrado_en := NULL;
        NEW.cerrado_por := NULL;
        RETURN NEW;
    END IF;

    IF TG_OP = 'INSERT' THEN
        v_requiere_validacion := NEW.estado = 'CERRADO';
    ELSE
        v_requiere_validacion :=
            NEW.estado = 'CERRADO' AND OLD.estado IS DISTINCT FROM 'CERRADO';
    END IF;

    IF v_requiere_validacion THEN
        IF EXISTS (
            SELECT 1
              FROM cobranzas.envio e
              JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
             WHERE e.periodo = NEW.periodo
               AND e.es_vigente
               AND (
                    d.estado_trabajador = 'SIN_CONFIRMAR'
                    OR (
                        d.estado_trabajador = 'INCLUIDO'
                        AND d.importe_descontado IS NULL
                    )
               )
        ) THEN
            RAISE EXCEPTION USING
                ERRCODE = '23514',
                MESSAGE = 'No se puede cerrar: hay contratos sin resultado de cobro completo.';
        END IF;

        IF EXISTS (
            SELECT 1
              FROM (
                    SELECT e.id_ue,
                           sum(COALESCE(d.importe_descontado, 0)) AS importe_descontado
                      FROM cobranzas.envio e
                      JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
                     WHERE e.periodo = NEW.periodo
                       AND e.es_vigente
                       AND d.estado_trabajador = 'INCLUIDO'
                     GROUP BY e.id_ue
                    HAVING sum(COALESCE(d.importe_descontado, 0)) > 0
              ) unidades_con_descuento
             WHERE NOT EXISTS (
                    SELECT 1
                      FROM cobranzas.recaudacion r
                     WHERE r.id_ue = unidades_con_descuento.id_ue
                       AND r.periodo = NEW.periodo
                       AND r.importe_depositado IS NOT NULL
             )
        ) THEN
            RAISE EXCEPTION USING
                ERRCODE = '23514',
                MESSAGE = 'No se puede cerrar: falta registrar un depósito en una unidad con descuento.';
        END IF;

        NEW.cerrado_en := clock_timestamp();
        NEW.cerrado_por := SESSION_USER;
    ELSIF NEW.estado = 'CERRADO' AND TG_OP = 'UPDATE' THEN
        NEW.cerrado_en := OLD.cerrado_en;
        NEW.cerrado_por := OLD.cerrado_por;
    ELSE
        NEW.cerrado_en := NULL;
        NEW.cerrado_por := NULL;
    END IF;

    RETURN NEW;
END;
$function$;

CREATE OR REPLACE FUNCTION cobranzas.fn_mes_abierto_requerido()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, cobranzas
AS $function$
DECLARE
    v_periodo text;
    v_estado text;
BEGIN
    IF TG_TABLE_NAME = 'envio_detalle' THEN
        IF TG_OP = 'UPDATE' AND OLD.id_envio IS DISTINCT FROM NEW.id_envio THEN
            RAISE EXCEPTION USING
                ERRCODE = '22023',
                MESSAGE = 'No se puede cambiar el envío de un contrato.';
        END IF;
        SELECT periodo
          INTO v_periodo
          FROM cobranzas.envio
         WHERE id_envio = NEW.id_envio;
    ELSE
        IF TG_OP = 'UPDATE' AND OLD.periodo IS DISTINCT FROM NEW.periodo THEN
            RAISE EXCEPTION USING
                ERRCODE = '22023',
                MESSAGE = 'No se puede cambiar el periodo de una recaudación.';
        END IF;
        v_periodo := NEW.periodo;
    END IF;

    SELECT estado
      INTO v_estado
      FROM cobranzas.mes_cobranza
     WHERE periodo = v_periodo
     FOR UPDATE;

    IF v_estado = 'CERRADO' THEN
        RAISE EXCEPTION USING
            ERRCODE = '23514',
            MESSAGE = 'El mes está cerrado; no se permiten cambios en sus cobros o recaudaciones.';
    END IF;

    RETURN NEW;
END;
$function$;

DO $migration$
BEGIN
    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_trigger
         WHERE tgrelid = 'cobranzas.mes_cobranza'::regclass
           AND tgfoid = 'cobranzas.fn_auditar()'::regprocedure
           AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_auditoria_mes_cobranza
            AFTER INSERT OR UPDATE ON cobranzas.mes_cobranza
            FOR EACH ROW
            EXECUTE FUNCTION cobranzas.fn_auditar('periodo');
    END IF;

    IF NOT EXISTS (
        SELECT 1
          FROM pg_catalog.pg_trigger
         WHERE tgrelid = 'cobranzas.mes_cobranza'::regclass
           AND tgfoid = 'cobranzas.fn_bloquear_delete()'::regprocedure
           AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_nodelete_mes_cobranza
            BEFORE DELETE ON cobranzas.mes_cobranza
            FOR EACH ROW
            EXECUTE FUNCTION cobranzas.fn_bloquear_delete();
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger
         WHERE tgrelid = 'cobranzas.mes_cobranza'::regclass
           AND tgname = 'trg_mes_cobranza_validar_cierre'
           AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_mes_cobranza_validar_cierre
            BEFORE INSERT OR UPDATE ON cobranzas.mes_cobranza
            FOR EACH ROW
            EXECUTE FUNCTION cobranzas.fn_mes_cobranza_validar_cierre();
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger
         WHERE tgrelid = 'cobranzas.envio_detalle'::regclass
           AND tgname = 'trg_envio_detalle_mes_abierto'
           AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_envio_detalle_mes_abierto
            BEFORE INSERT OR UPDATE ON cobranzas.envio_detalle
            FOR EACH ROW
            EXECUTE FUNCTION cobranzas.fn_mes_abierto_requerido();
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_catalog.pg_trigger
         WHERE tgrelid = 'cobranzas.recaudacion'::regclass
           AND tgname = 'trg_recaudacion_mes_abierto'
           AND NOT tgisinternal
    ) THEN
        CREATE TRIGGER trg_recaudacion_mes_abierto
            BEFORE INSERT OR UPDATE ON cobranzas.recaudacion
            FOR EACH ROW
            EXECUTE FUNCTION cobranzas.fn_mes_abierto_requerido();
    END IF;
END
$migration$;

GRANT SELECT ON cobranzas.mes_cobranza
    TO rol_administrador, rol_supervisor, rol_analista;
GRANT INSERT, UPDATE ON cobranzas.mes_cobranza
    TO rol_administrador, rol_supervisor;

INSERT INTO cobranzas.mes_cobranza (periodo)
SELECT DISTINCT periodo
  FROM cobranzas.envio
ON CONFLICT (periodo) DO NOTHING;

COMMIT;
