import re
from decimal import Decimal
from typing import Any

from app.remesa import normalize


class ImportConflict(Exception):
    pass


def load_entity_state(cursor) -> dict[str, Any]:
    cursor.execute("SELECT id_ue, codigo, nombre, regimen FROM cobranzas.unidad_ejecutora")
    state: dict[str, Any] = {"ids": {}, "numbers": {}, "maximum": 0}
    for row in cursor.fetchall():
        name_key = normalize(row["nombre"])
        state["ids"][(name_key, row["regimen"])] = row["id_ue"]
        match = re.match(r"UE(\d+)", row["codigo"] or "")
        if match:
            number = int(match.group(1))
            state["numbers"][name_key] = number
            state["maximum"] = max(state["maximum"], number)
    return state


def get_or_create_entity(cursor, row: dict[str, Any], state: dict[str, Any]) -> int:
    key = (row["entity_key"], row["regimen"])
    if key in state["ids"]:
        return state["ids"][key]
    if row["entity_key"] not in state["numbers"]:
        state["maximum"] += 1
        state["numbers"][row["entity_key"]] = state["maximum"]
    code = f"UE{state['numbers'][row['entity_key']]:03d}-{row['regimen']}"
    cursor.execute(
        "INSERT INTO cobranzas.unidad_ejecutora (codigo, nombre, regimen) "
        "VALUES (%s, %s, %s) RETURNING id_ue",
        (code, row["entity"], row["regimen"]),
    )
    id_ue = cursor.fetchone()["id_ue"]
    state["ids"][key] = id_ue
    return id_ue


def upsert_worker(cursor, row: dict[str, Any]) -> tuple[int, bool]:
    cursor.execute(
        """INSERT INTO cobranzas.trabajador AS current_worker
               (dni, apellido_paterno, apellido_materno, nombres)
           VALUES (%s, NULLIF(%s, ''), NULLIF(%s, ''), NULLIF(%s, ''))
           ON CONFLICT (dni) DO UPDATE
               SET apellido_paterno = COALESCE(NULLIF(EXCLUDED.apellido_paterno, ''),
                                                current_worker.apellido_paterno),
                   apellido_materno = COALESCE(NULLIF(EXCLUDED.apellido_materno, ''),
                                                current_worker.apellido_materno),
                   nombres = COALESCE(NULLIF(EXCLUDED.nombres, ''),
                                      current_worker.nombres)
           RETURNING id_trabajador, (xmax = 0) AS nuevo""",
        (
            row["dni"],
            row["paternal_surname"],
            row["maternal_surname"],
            row["names"],
        ),
    )
    result = cursor.fetchone()
    return result["id_trabajador"], bool(result["nuevo"])


def upsert_contract(cursor, row: dict[str, Any], id_worker: int, id_ue: int) -> tuple[int, bool]:
    cursor.execute(
        """INSERT INTO cobranzas.contrato AS current_contract
               (id_trabajador, id_ue, codigo_contrato, texto_original,
                codigo_trabajador, regimen, fecha_inicio)
           VALUES (%s, %s, %s, %s, NULLIF(%s, ''), %s, %s)
           ON CONFLICT (id_trabajador, id_ue, codigo_contrato) DO UPDATE
               SET texto_original = EXCLUDED.texto_original,
                   codigo_trabajador = COALESCE(EXCLUDED.codigo_trabajador,
                                                current_contract.codigo_trabajador),
                   regimen = EXCLUDED.regimen,
                   vigente = true
           RETURNING id_contrato, (xmax = 0) AS nuevo""",
        (
            id_worker,
            id_ue,
            row["contract_key"],
            row["contract"],
            row["worker_code"],
            row["regimen"],
            row["contract_date"],
        ),
    )
    result = cursor.fetchone()
    return result["id_contrato"], bool(result["nuevo"])


def upsert_operation(
    cursor,
    row: dict[str, Any],
    id_contract: int,
    requiere_revision: bool,
) -> tuple[int, bool]:
    cursor.execute(
        """SELECT id_operacion, importe_cuota, cuotas_total, monto_total, estado
             FROM cobranzas.operacion
            WHERE id_contrato = %s
            ORDER BY id_operacion""",
        (id_contract,),
    )
    operations = cursor.fetchall()
    if len(operations) > 1:
        raise ImportConflict(
            f"Fila {row['excel_row']}: el contrato tiene varias operaciones y requiere revisión"
        )
    if operations:
        operation = operations[0]
        if (
            Decimal(operation["importe_cuota"]) != row["installment_amount"]
            or operation["cuotas_total"] != row["installments_total"]
            or (
                operation["monto_total"] is not None
                and Decimal(operation["monto_total"]) != row["credit_total"]
            )
            or operation["estado"] != row["operation_state"]
        ):
            raise ImportConflict(
                f"Fila {row['excel_row']}: el contrato ya existe con datos financieros distintos"
            )
        id_operation = operation["id_operacion"]
        if operation["monto_total"] is None:
            cursor.execute(
                "UPDATE cobranzas.operacion SET monto_total = %s "
                "WHERE id_operacion = %s AND monto_total IS NULL",
                (row["credit_total"], id_operation),
            )
        return id_operation, False

    cursor.execute(
        """INSERT INTO cobranzas.operacion
               (id_contrato, importe_cuota, cuotas_total, cuotas_pagadas,
                monto_total, saldo_pendiente, fecha_inicio, estado, requiere_revision)
           VALUES (%s, %s, %s, 0, %s, %s, %s, %s, %s)
           RETURNING id_operacion""",
        (
            id_contract,
            row["installment_amount"],
            row["installments_total"],
            row["credit_total"],
            row.get("saldo_pendiente"),
            row["contract_date"],
            row["operation_state"],
            requiere_revision,
        ),
    )
    return cursor.fetchone()["id_operacion"], True
