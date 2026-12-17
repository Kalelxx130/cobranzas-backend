BEGIN;

ALTER TABLE cobranzas.base4_importacion
    ADD COLUMN IF NOT EXISTS gestor_actual text,
    ADD COLUMN IF NOT EXISTS usuario_asignado text;

ALTER TABLE cobranzas.base4_registro
    ADD COLUMN IF NOT EXISTS observaciones jsonb NOT NULL DEFAULT '[]'::jsonb;

ALTER TABLE cobranzas.base4_registro
    DROP CONSTRAINT IF EXISTS base4_registro_estado_migracion_check;
ALTER TABLE cobranzas.base4_registro
    ADD CONSTRAINT base4_registro_estado_migracion_check
    CHECK (estado_migracion IN ('NORMALIZADO','PENDIENTE_REGIMEN','PENDIENTE_REVISION'));

ALTER TABLE cobranzas.base4_registro
    DROP CONSTRAINT IF EXISTS base4_registro_observaciones_check;
ALTER TABLE cobranzas.base4_registro
    ADD CONSTRAINT base4_registro_observaciones_check
    CHECK (jsonb_typeof(observaciones) = 'array');

CREATE INDEX IF NOT EXISTS ix_base4_importacion_usuario_asignado
    ON cobranzas.base4_importacion (usuario_asignado)
    WHERE usuario_asignado IS NOT NULL;
CREATE INDEX IF NOT EXISTS ix_base4_registro_observaciones
    ON cobranzas.base4_registro (id_base4_importacion, fila_excel)
    WHERE jsonb_array_length(observaciones) > 0;

COMMIT;
