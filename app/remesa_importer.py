from psycopg2.extras import Json

from app.data_imports import (
    ImportConflict as RemesaImportConflict,
    get_or_create_entity,
    load_entity_state,
    upsert_contract,
    upsert_operation,
    upsert_worker,
)
from app.remesa import ParsedRemesa


def import_remesa(cursor, parsed: ParsedRemesa, filename: str) -> dict[str, int | str]:
    cursor.execute(
        "SELECT id_remesa_importacion FROM cobranzas.remesa_importacion WHERE sha256 = %s",
        (parsed.digest,),
    )
    if cursor.fetchone():
        raise RemesaImportConflict("Este archivo ya fue importado")

    cursor.execute(
        "INSERT INTO cobranzas.remesa_importacion "
        "(nombre_archivo, sha256, periodo, cantidad_registros) "
        "VALUES (%s, %s, %s, %s) RETURNING id_remesa_importacion",
        (filename, parsed.digest, parsed.period, len(parsed.rows)),
    )
    id_import = cursor.fetchone()["id_remesa_importacion"]
    entity_state = load_entity_state(cursor)
    result: dict[str, int | str] = {
        "id_remesa_importacion": id_import,
        "periodo": parsed.period or "",
        "registros": len(parsed.rows),
        "trabajadores_nuevos": 0,
        "contratos_nuevos": 0,
        "operaciones_nuevas": 0,
        "registros_reutilizados": 0,
    }

    for row in parsed.rows:
        id_ue = get_or_create_entity(cursor, row, entity_state)
        id_worker, worker_new = upsert_worker(cursor, row)
        id_contract, contract_new = upsert_contract(cursor, row, id_worker, id_ue)
        row["operation_state"] = "VIGENTE"
        row["saldo_pendiente"] = None
        id_operation, operation_new = upsert_operation(
            cursor, row, id_contract, requiere_revision=False
        )
        result["trabajadores_nuevos"] += int(worker_new)
        result["contratos_nuevos"] += int(contract_new)
        result["operaciones_nuevas"] += int(operation_new)
        result["registros_reutilizados"] += int(not operation_new)

        cursor.execute(
            """INSERT INTO cobranzas.remesa_registro
                   (id_remesa_importacion, fila_excel, datos_origen, tipo_venta,
                    id_trabajador, id_contrato, id_operacion)
               VALUES (%s, %s, %s, NULLIF(%s, ''), %s, %s, %s)""",
            (
                id_import,
                row["excel_row"],
                Json(row["raw"]),
                row["sale_type"],
                id_worker,
                id_contract,
                id_operation,
            ),
        )

    return result
