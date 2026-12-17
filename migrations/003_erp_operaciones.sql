BEGIN;

CREATE TABLE IF NOT EXISTS cobranzas.erp_operacion_config (
    id_operacion       integer PRIMARY KEY
                       REFERENCES cobranzas.operacion(id_operacion) ON DELETE CASCADE,
    tipo_venta         text NOT NULL
                       CHECK (tipo_venta IN ('PLANILLA','PLANILLA CAS','PLANILLA SERUMS','PAGO DIRECTO')),
    situacion          text NOT NULL DEFAULT 'NORMAL'
                       CHECK (situacion IN ('NORMAL','OBSERVADO','SUSPENDIDO_CONVENIO')),
    actualizado_en     timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cobranzas.erp_lote_descuento (
    id_lote            bigserial PRIMARY KEY,
    periodo            text NOT NULL CHECK (periodo ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    estado             text NOT NULL DEFAULT 'PENDIENTE'
                       CHECK (estado IN ('PENDIENTE','CONCILIADO')),
    creado_en          timestamptz NOT NULL DEFAULT now(),
    conciliado_en      timestamptz
);

CREATE TABLE IF NOT EXISTS cobranzas.erp_lote_descuento_detalle (
    id_detalle         bigserial PRIMARY KEY,
    id_lote            bigint NOT NULL
                       REFERENCES cobranzas.erp_lote_descuento(id_lote) ON DELETE CASCADE,
    id_operacion       integer NOT NULL
                       REFERENCES cobranzas.operacion(id_operacion),
    periodo            text NOT NULL CHECK (periodo ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    tipo_venta         text NOT NULL
                       CHECK (tipo_venta IN ('PLANILLA','PLANILLA CAS','PLANILLA SERUMS')),
    monto_enviado      numeric(14,2) NOT NULL CHECK (monto_enviado >= 0),
    monto_descontado   numeric(14,2) CHECK (monto_descontado >= 0),
    motivo_diferencia  text,
    UNIQUE (id_lote, id_operacion),
    UNIQUE (id_operacion, periodo)
);

CREATE TABLE IF NOT EXISTS cobranzas.erp_operacion_movimiento (
    id_movimiento      bigserial PRIMARY KEY,
    id_operacion       integer NOT NULL
                       REFERENCES cobranzas.operacion(id_operacion),
    id_lote_detalle    bigint UNIQUE
                       REFERENCES cobranzas.erp_lote_descuento_detalle(id_detalle),
    periodo            text NOT NULL CHECK (periodo ~ '^[0-9]{4}-(0[1-9]|1[0-2])$'),
    tipo_venta         text NOT NULL
                       CHECK (tipo_venta IN ('PLANILLA','PLANILLA CAS','PLANILLA SERUMS','PAGO DIRECTO')),
    importe            numeric(14,2) NOT NULL CHECK (importe > 0),
    detalle            text NOT NULL DEFAULT '',
    creado_en          timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS cobranzas.erp_cheque_deposito (
    id_cheque          bigserial PRIMARY KEY,
    entidad            text NOT NULL CHECK (btrim(entidad) <> ''),
    numero_cheque      text NOT NULL CHECK (btrim(numero_cheque) <> ''),
    importe_bruto      numeric(14,2) NOT NULL CHECK (importe_bruto > 0),
    retencion_pct      numeric(5,2) NOT NULL CHECK (retencion_pct BETWEEN 0 AND 100),
    importe_depositado numeric(14,2) NOT NULL DEFAULT 0 CHECK (importe_depositado >= 0),
    numero_operacion   text NOT NULL DEFAULT '',
    creado_en          timestamptz NOT NULL DEFAULT now()
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_erp_cheque_entidad_numero
    ON cobranzas.erp_cheque_deposito (lower(btrim(entidad)), lower(btrim(numero_cheque)));
CREATE INDEX IF NOT EXISTS ix_erp_lote_periodo
    ON cobranzas.erp_lote_descuento (periodo, creado_en DESC);
CREATE INDEX IF NOT EXISTS ix_erp_movimiento_operacion_periodo
    ON cobranzas.erp_operacion_movimiento (id_operacion, periodo);

CREATE TABLE IF NOT EXISTS cobranzas.erp_auditoria (
    id_evento          bigserial PRIMARY KEY,
    accion             text NOT NULL,
    detalle            jsonb NOT NULL DEFAULT '{}'::jsonb,
    creado_en          timestamptz NOT NULL DEFAULT now()
);

GRANT SELECT, INSERT, UPDATE, DELETE
    ON cobranzas.erp_operacion_config, cobranzas.erp_lote_descuento,
       cobranzas.erp_lote_descuento_detalle, cobranzas.erp_operacion_movimiento,
       cobranzas.erp_cheque_deposito, cobranzas.erp_auditoria
    TO rol_administrador;
GRANT SELECT
    ON cobranzas.erp_operacion_config, cobranzas.erp_lote_descuento,
       cobranzas.erp_lote_descuento_detalle, cobranzas.erp_operacion_movimiento,
       cobranzas.erp_cheque_deposito, cobranzas.erp_auditoria
    TO rol_supervisor, rol_analista;
GRANT USAGE, SELECT
    ON SEQUENCE cobranzas.erp_lote_descuento_id_lote_seq,
                cobranzas.erp_lote_descuento_detalle_id_detalle_seq,
                cobranzas.erp_operacion_movimiento_id_movimiento_seq,
                cobranzas.erp_cheque_deposito_id_cheque_seq,
                cobranzas.erp_auditoria_id_evento_seq
    TO rol_administrador;

COMMIT;
