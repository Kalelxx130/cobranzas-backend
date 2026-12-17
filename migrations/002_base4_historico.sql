BEGIN;

ALTER TABLE cobranzas.operacion
    ADD COLUMN IF NOT EXISTS requiere_revision boolean NOT NULL DEFAULT false;

ALTER TABLE cobranzas.operacion
    DROP CONSTRAINT IF EXISTS operacion_estado_check;
ALTER TABLE cobranzas.operacion
    ADD CONSTRAINT operacion_estado_check
    CHECK (estado IN ('VIGENTE','SUSPENDIDA','CANCELADA','ANULADA','PENDIENTE_REVISION'));

CREATE TABLE IF NOT EXISTS cobranzas.base4_importacion (
    id_base4_importacion bigserial PRIMARY KEY,
    nombre_archivo       text NOT NULL,
    sha256               char(64) NOT NULL UNIQUE,
    filas_leidas         integer NOT NULL CHECK (filas_leidas >= 0),
    filas_importadas     integer NOT NULL CHECK (filas_importadas >= 0),
    filas_pendientes     integer NOT NULL CHECK (filas_pendientes >= 0),
    filas_omitidas       integer NOT NULL CHECK (filas_omitidas >= 0),
    creado_en            timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cobranzas.base4_registro (
    id_base4_registro    bigserial PRIMARY KEY,
    id_base4_importacion bigint NOT NULL REFERENCES cobranzas.base4_importacion(id_base4_importacion),
    fila_excel           integer NOT NULL CHECK (fila_excel >= 2),
    datos_origen         jsonb NOT NULL,
    estado_migracion     text NOT NULL CHECK (estado_migracion IN ('NORMALIZADO','PENDIENTE_REGIMEN')),
    condicion_origen     text,
    id_trabajador        integer REFERENCES cobranzas.trabajador(id_trabajador),
    id_contrato          integer REFERENCES cobranzas.contrato(id_contrato),
    id_operacion         integer REFERENCES cobranzas.operacion(id_operacion),
    creado_en            timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id_base4_importacion, fila_excel)
);

CREATE TABLE IF NOT EXISTS cobranzas.base4_historial_periodo (
    id_base4_registro bigint NOT NULL REFERENCES cobranzas.base4_registro(id_base4_registro),
    periodo           text NOT NULL CHECK (periodo ~ '^[0-9]{6}$'),
    estimado          jsonb,
    detalle           jsonb,
    resultado         jsonb,
    PRIMARY KEY (id_base4_registro, periodo)
);

CREATE INDEX IF NOT EXISTS ix_base4_registro_contrato
    ON cobranzas.base4_registro (id_contrato);
CREATE INDEX IF NOT EXISTS ix_base4_historial_periodo
    ON cobranzas.base4_historial_periodo (periodo);

GRANT SELECT, INSERT, UPDATE, DELETE
    ON cobranzas.base4_importacion, cobranzas.base4_registro,
       cobranzas.base4_historial_periodo
    TO rol_administrador;
GRANT SELECT
    ON cobranzas.base4_importacion, cobranzas.base4_registro,
       cobranzas.base4_historial_periodo
    TO rol_supervisor, rol_analista;
GRANT USAGE, SELECT
    ON SEQUENCE cobranzas.base4_importacion_id_base4_importacion_seq,
                cobranzas.base4_registro_id_base4_registro_seq
    TO rol_administrador;

COMMIT;
