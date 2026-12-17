BEGIN;

SET LOCAL lock_timeout = '10s';

-- Desactivar solo los triggers que impiden DELETE.
ALTER TABLE cobranzas.trabajador
    DISABLE TRIGGER trg_nodelete_trabajador;
ALTER TABLE cobranzas.contrato
    DISABLE TRIGGER trg_nodelete_contrato;
ALTER TABLE cobranzas.operacion
    DISABLE TRIGGER trg_nodelete_operacion;
ALTER TABLE cobranzas.envio
    DISABLE TRIGGER trg_nodelete_envio;
ALTER TABLE cobranzas.envio_detalle
    DISABLE TRIGGER trg_nodelete_envio_detalle;

-- Dependencias de envío.
DELETE FROM cobranzas.observacion;
DELETE FROM cobranzas.validacion_envio;
DELETE FROM cobranzas.envio_archivo;
DELETE FROM cobranzas.envio_detalle;
DELETE FROM cobranzas.seguimiento;
DELETE FROM cobranzas.recaudacion;
DELETE FROM cobranzas.envio;

-- Dependencias ERP.
DELETE FROM cobranzas.erp_operacion_movimiento;
DELETE FROM cobranzas.erp_lote_descuento_detalle;
DELETE FROM cobranzas.erp_lote_descuento;
DELETE FROM cobranzas.erp_operacion_config;

-- Remesas: se borran el lote y sus registros.
DELETE FROM cobranzas.remesa_registro;
DELETE FROM cobranzas.remesa_importacion;

-- BASE4 histórica.
DELETE FROM cobranzas.base4_historial_periodo;
DELETE FROM cobranzas.base4_registro;
DELETE FROM cobranzas.base4_importacion;

-- Núcleo.
DELETE FROM cobranzas.operacion;
DELETE FROM cobranzas.contrato;
DELETE FROM cobranzas.trabajador;

-- Volver a activar los triggers antes de confirmar.
ALTER TABLE cobranzas.trabajador
    ENABLE TRIGGER trg_nodelete_trabajador;
ALTER TABLE cobranzas.contrato
    ENABLE TRIGGER trg_nodelete_contrato;
ALTER TABLE cobranzas.operacion
    ENABLE TRIGGER trg_nodelete_operacion;
ALTER TABLE cobranzas.envio
    ENABLE TRIGGER trg_nodelete_envio;
ALTER TABLE cobranzas.envio_detalle
    ENABLE TRIGGER trg_nodelete_envio_detalle;

-- La transacción falla si quedó alguna fila en las tablas limpiadas.
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM cobranzas.trabajador)
       OR EXISTS (SELECT 1 FROM cobranzas.contrato)
       OR EXISTS (SELECT 1 FROM cobranzas.operacion)
       OR EXISTS (SELECT 1 FROM cobranzas.remesa_registro)
       OR EXISTS (SELECT 1 FROM cobranzas.remesa_importacion)
       OR EXISTS (SELECT 1 FROM cobranzas.base4_historial_periodo)
       OR EXISTS (SELECT 1 FROM cobranzas.base4_registro)
       OR EXISTS (SELECT 1 FROM cobranzas.base4_importacion)
       OR EXISTS (SELECT 1 FROM cobranzas.envio_detalle)
       OR EXISTS (SELECT 1 FROM cobranzas.seguimiento)
       OR EXISTS (SELECT 1 FROM cobranzas.recaudacion)
       OR EXISTS (SELECT 1 FROM cobranzas.envio)
       OR EXISTS (SELECT 1 FROM cobranzas.envio_archivo)
       OR EXISTS (SELECT 1 FROM cobranzas.observacion)
       OR EXISTS (SELECT 1 FROM cobranzas.validacion_envio)
       OR EXISTS (SELECT 1 FROM cobranzas.erp_operacion_movimiento)
       OR EXISTS (SELECT 1 FROM cobranzas.erp_lote_descuento_detalle)
       OR EXISTS (SELECT 1 FROM cobranzas.erp_lote_descuento)
       OR EXISTS (SELECT 1 FROM cobranzas.erp_operacion_config)
    THEN
        RAISE EXCEPTION
            'La limpieza no quedó completa; la transacción se revertirá';
    END IF;
END
$$;

-- Resultado visible antes de confirmar.
SELECT 'trabajador' AS tabla, count(*) FROM cobranzas.trabajador
UNION ALL SELECT 'contrato', count(*) FROM cobranzas.contrato
UNION ALL SELECT 'operacion', count(*) FROM cobranzas.operacion
UNION ALL SELECT 'remesa_registro', count(*) FROM cobranzas.remesa_registro
UNION ALL SELECT 'remesa_importacion', count(*) FROM cobranzas.remesa_importacion
UNION ALL SELECT 'base4_importacion', count(*) FROM cobranzas.base4_importacion
UNION ALL SELECT 'base4_registro', count(*) FROM cobranzas.base4_registro
UNION ALL SELECT 'base4_historial_periodo', count(*) FROM cobranzas.base4_historial_periodo
UNION ALL SELECT 'envio', count(*) FROM cobranzas.envio
UNION ALL SELECT 'envio_detalle', count(*) FROM cobranzas.envio_detalle
UNION ALL SELECT 'unidad_ejecutora (conservada)', count(*) FROM cobranzas.unidad_ejecutora
UNION ALL SELECT 'representante (conservado)', count(*) FROM cobranzas.representante;

COMMIT;
