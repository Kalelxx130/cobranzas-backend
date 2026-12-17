BEGIN;

CREATE TABLE IF NOT EXISTS cobranzas.remesa_importacion (
    id_remesa_importacion bigserial PRIMARY KEY,
    nombre_archivo        text NOT NULL,
    sha256                char(64) NOT NULL UNIQUE,
    periodo               text NOT NULL CHECK (periodo ~ '^[0-9]{6}$'),
    cantidad_registros    integer NOT NULL CHECK (cantidad_registros >= 0),
    id_usuario            integer REFERENCES cobranzas.usuario(id_usuario),
    creado_en             timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cobranzas.remesa_registro (
    id_remesa_registro    bigserial PRIMARY KEY,
    id_remesa_importacion bigint NOT NULL REFERENCES cobranzas.remesa_importacion(id_remesa_importacion),
    fila_excel            integer NOT NULL CHECK (fila_excel >= 2),
    datos_origen          jsonb NOT NULL,
    tipo_venta            text,
    id_trabajador         integer REFERENCES cobranzas.trabajador(id_trabajador),
    id_contrato           integer REFERENCES cobranzas.contrato(id_contrato),
    id_operacion          integer REFERENCES cobranzas.operacion(id_operacion),
    creado_en             timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id_remesa_importacion, fila_excel)
);

CREATE INDEX IF NOT EXISTS ix_remesa_importacion_periodo
    ON cobranzas.remesa_importacion (periodo);
CREATE INDEX IF NOT EXISTS ix_remesa_registro_contrato
    ON cobranzas.remesa_registro (id_contrato);

GRANT SELECT, INSERT, UPDATE, DELETE
    ON cobranzas.remesa_importacion, cobranzas.remesa_registro
    TO rol_administrador;
GRANT SELECT
    ON cobranzas.remesa_importacion, cobranzas.remesa_registro
    TO rol_supervisor, rol_analista;
GRANT USAGE, SELECT
    ON SEQUENCE cobranzas.remesa_importacion_id_remesa_importacion_seq,
                cobranzas.remesa_registro_id_remesa_registro_seq
    TO rol_administrador;

COMMIT;
