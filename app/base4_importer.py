from psycopg2.extras import Json, RealDictCursor, execute_values

from app.base4 import ParsedBase4
from app.data_imports import (
    ImportConflict,
    get_or_create_entity,
    load_entity_state,
    upsert_contract,
    upsert_operation,
    upsert_worker,
)


def import_base4(
    cursor: RealDictCursor,
    parsed: ParsedBase4,
    filename: str,
    current_manager: str | None = None,
    assigned_username: str | None = None,
) -> dict[str, int]:
    cursor.execute(
        "SELECT id_base4_importacion FROM cobranzas.base4_importacion WHERE sha256 = %s",
        (parsed.digest,),
    )
    if cursor.fetchone():
        raise ImportConflict("Este archivo BASE4 ya fue importado")

    pending_count = sum(1 for row in parsed.rows if row["observations"])
    cursor.execute(
        """INSERT INTO cobranzas.base4_importacion
               (nombre_archivo, sha256, filas_leidas, filas_importadas,
                filas_pendientes, filas_omitidas, gestor_actual, usuario_asignado)
           VALUES (%s, %s, %s, %s, %s, 0, %s, %s)
           RETURNING id_base4_importacion""",
        (
            filename,
            parsed.digest,
            parsed.rows_seen,
            len(parsed.rows),
            pending_count,
            current_manager,
            assigned_username,
        ),
    )
    id_import = cursor.fetchone()["id_base4_importacion"]
    entity_state = load_entity_state(cursor)
    result = {
        "id_base4_importacion": id_import,
        "filas_leidas": parsed.rows_seen,
        "filas_importadas": len(parsed.rows),
        "filas_en_revision": pending_count,
        "trabajadores_nuevos": 0,
        "contratos_nuevos": 0,
        "operaciones_nuevas": 0,
        "historial_periodos": 0,
    }
    history_values = []

    for row in parsed.rows:
        id_worker = id_ue = id_contract = id_operation = None
        state = "PENDIENTE_REVISION"
        observations = list(row["observations"])
        if not row["observations"] and row["regimen"]:
            cursor.execute("SAVEPOINT base4_row_normalization")
            try:
                id_worker, worker_new = upsert_worker(cursor, row)
                id_ue = get_or_create_entity(cursor, row, entity_state)
                id_contract, contract_new = upsert_contract(cursor, row, id_worker, id_ue)
                id_operation, operation_new = upsert_operation(
                    cursor, row, id_contract, requiere_revision=True
                )
            except ImportConflict as exc:
                cursor.execute("ROLLBACK TO SAVEPOINT base4_row_normalization")
                cursor.execute("RELEASE SAVEPOINT base4_row_normalization")
                entity_state = load_entity_state(cursor)
                observations.append(str(exc))
                pending_count += 1
                id_worker = id_ue = id_contract = id_operation = None
            else:
                cursor.execute("RELEASE SAVEPOINT base4_row_normalization")
                result["trabajadores_nuevos"] += int(worker_new)
                result["contratos_nuevos"] += int(contract_new)
                result["operaciones_nuevas"] += int(operation_new)
                state = "NORMALIZADO"

        cursor.execute(
            """INSERT INTO cobranzas.base4_registro
                   (id_base4_importacion, fila_excel, datos_origen, estado_migracion,
                    condicion_origen, observaciones,
                    id_trabajador, id_contrato, id_operacion)
               VALUES (%s, %s, %s, %s, NULLIF(%s, ''), %s, %s, %s, %s)
               RETURNING id_base4_registro""",
            (
                id_import,
                row["excel_row"],
                Json(row["raw"]),
                state,
                row["condition"],
                Json(observations),
                id_worker,
                id_contract,
                id_operation,
            ),
        )
        id_base4_record = cursor.fetchone()["id_base4_registro"]
        history_values.extend(
            (
                id_base4_record,
                item["period"],
                Json(item["estimated"]) if item["estimated"] is not None else None,
                Json(item["detail"]) if item["detail"] is not None else None,
                Json(item["result"]) if item["result"] is not None else None,
            )
            for item in row["history"]
        )

    if history_values:
        execute_values(
            cursor,
            """INSERT INTO cobranzas.base4_historial_periodo
                   (id_base4_registro, periodo, estimado, detalle, resultado)
               VALUES %s""",
            history_values,
            page_size=1000,
        )
    result["historial_periodos"] = len(history_values)
    result["filas_en_revision"] = pending_count
    cursor.execute(
        "UPDATE cobranzas.base4_importacion SET filas_pendientes = %s "
        "WHERE id_base4_importacion = %s",
        (pending_count, id_import),
    )

    return result
