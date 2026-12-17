from datetime import date
from decimal import Decimal, ROUND_FLOOR
from typing import Any

from app.remesa import parse_decimal


PAYROLL_TYPES = {"PLANILLA", "PLANILLA CAS", "PLANILLA SERUMS"}


def _decimal(value: Any) -> Decimal:
    return value if isinstance(value, Decimal) else Decimal(str(value or "0"))


def _historical_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _previous_months(period: str) -> tuple[str, str]:
    year, month = (int(part) for part in period.split("-"))
    months = []
    for _ in range(2):
        month -= 1
        if month == 0:
            year -= 1
            month = 12
        months.append(f"{year:04d}-{month:02d}")
    return months[0], months[1]


def collection_lot_candidates(
    cursor,
    period: str,
    allowed_entity_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    entity_filter = "" if allowed_entity_ids is None else " AND c.id_ue = ANY(%s)"
    parameters: tuple[object, ...] = (
        (period,)
        if allowed_entity_ids is None
        else (period, allowed_entity_ids)
    )
    cursor.execute(
        """SELECT o.id_operacion, btrim(w.dni) AS dni,
                  concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres) AS nombre,
                  ue.nombre AS entidad,
                  COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato,
                  COALESCE(cfg.tipo_venta, latest_sale.tipo_venta) AS tipo_venta,
                  COALESCE(o.monto_total, o.importe_cuota * o.cuotas_total)::text AS monto_total,
                  GREATEST(
                      COALESCE(
                          o.saldo_pendiente,
                          COALESCE(o.monto_total, o.importe_cuota * o.cuotas_total)
                              - COALESCE(movimientos.importe_total, 0)
                      ),
                      0
                  )::text AS saldo,
                  o.importe_cuota::text AS importe_cuota,
                  NOT EXISTS (
                      SELECT 1
                        FROM cobranzas.erp_operacion_movimiento previo
                       WHERE previo.id_operacion = o.id_operacion
                         AND previo.importe > 0
                         AND previo.tipo_venta IN ('PLANILLA','PLANILLA CAS','PLANILLA SERUMS')
                  ) AS nuevo
             FROM cobranzas.operacion o
             JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato
             JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador
             LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue
             LEFT JOIN cobranzas.erp_operacion_config cfg ON cfg.id_operacion = o.id_operacion
             LEFT JOIN LATERAL (
                 SELECT r.tipo_venta
                   FROM cobranzas.remesa_registro r
                  WHERE r.id_operacion = o.id_operacion
                    AND r.tipo_venta IS NOT NULL
                  ORDER BY r.creado_en DESC, r.id_remesa_registro DESC
                  LIMIT 1
             ) latest_sale ON TRUE
             LEFT JOIN LATERAL (
                 SELECT sum(m.importe) AS importe_total
                   FROM cobranzas.erp_operacion_movimiento m
                  WHERE m.id_operacion = o.id_operacion
             ) movimientos ON TRUE
            WHERE o.estado = 'VIGENTE'
              AND o.requiere_revision = false
              AND COALESCE(cfg.situacion, 'NORMAL') = 'NORMAL'
              AND COALESCE(cfg.tipo_venta, latest_sale.tipo_venta)
                    IN ('PLANILLA','PLANILLA CAS','PLANILLA SERUMS')
              AND GREATEST(
                      COALESCE(
                          o.saldo_pendiente,
                          COALESCE(o.monto_total, o.importe_cuota * o.cuotas_total)
                              - COALESCE(movimientos.importe_total, 0)
                      ),
                      0
                  ) > 0.5
              AND NOT EXISTS (
                      SELECT 1
                        FROM cobranzas.erp_lote_descuento_detalle d
                       WHERE d.id_operacion = o.id_operacion
                         AND d.periodo = %s
                  )"""
        + entity_filter
        + """
            ORDER BY w.apellido_paterno NULLS LAST, w.apellido_materno NULLS LAST,
                     w.nombres NULLS LAST, w.id_trabajador, o.id_operacion""",
        parameters,
    )
    double_month = period.endswith("-07") or period.endswith("-12")
    candidates = []
    for row in cursor.fetchall():
        balance = _decimal(row["saldo"])
        installment = _decimal(row["importe_cuota"])
        if installment <= 0:
            raise ValueError(
                f"El importe de cuota de la operación {row['id_operacion']} debe ser mayor que cero"
            )
        new = bool(row["nuevo"])
        expected = installment * (2 if double_month and not new else 1)
        candidates.append(
            {
                **row,
                "monto_enviar": min(balance, expected),
                "nuevo": new,
            }
        )
    return candidates


def operation_balance(cursor, operation: dict[str, Any]) -> Decimal:
    stored_balance = operation.get("saldo_pendiente")
    if stored_balance is not None:
        return max(_decimal(stored_balance), Decimal("0"))
    total = operation.get("monto_total")
    if total is None:
        total = _decimal(operation["importe_cuota"]) * int(operation["cuotas_total"])
    cursor.execute(
        "SELECT COALESCE(sum(importe), 0)::text AS total "
        "FROM cobranzas.erp_operacion_movimiento WHERE id_operacion = %s",
        (operation["id_operacion"],),
    )
    paid = _decimal(cursor.fetchone()["total"])
    return max(_decimal(total) - paid, Decimal("0"))


def apply_operation_payment(cursor, id_operacion: int, amount: Decimal) -> Decimal:
    cursor.execute(
        "SELECT id_operacion, importe_cuota, cuotas_total, cuotas_pagadas, monto_total, "
        "saldo_pendiente, estado, requiere_revision "
        "FROM cobranzas.operacion WHERE id_operacion = %s FOR UPDATE",
        (id_operacion,),
    )
    operation = cursor.fetchone()
    if operation is None:
        raise ValueError("No se encontró la operación")
    if operation["requiere_revision"]:
        raise ValueError("La operación requiere revisión antes de registrar pagos")
    if operation["estado"] not in {"VIGENTE", "SUSPENDIDA"}:
        raise ValueError("La operación no está habilitada para registrar pagos")

    installment = _decimal(operation["importe_cuota"])
    if installment <= 0:
        raise ValueError("El importe de cuota debe ser mayor que cero")
    balance = operation_balance(cursor, operation)
    if amount > balance:
        raise ValueError("El pago supera el saldo pendiente")

    if operation["monto_total"] is None:
        total = installment * int(operation["cuotas_total"])
    else:
        total = _decimal(operation["monto_total"])
    new_balance = max(balance - amount, Decimal("0"))
    paid_amount = max(total - new_balance, Decimal("0"))
    paid_count = min(
        int(operation["cuotas_total"]),
        int((paid_amount / installment).to_integral_value(rounding=ROUND_FLOOR)),
    )
    status = "CANCELADA" if new_balance <= Decimal("0.5") else operation["estado"]
    cursor.execute(
        "UPDATE cobranzas.operacion "
        "SET cuotas_pagadas = %s, saldo_pendiente = %s, estado = %s "
        "WHERE id_operacion = %s",
        (paid_count, new_balance, status, id_operacion),
    )
    return new_balance


def collection_alerts(
    cursor,
    today: date | None = None,
    allowed_entity_ids: list[int] | None = None,
) -> list[dict[str, Any]]:
    if allowed_entity_ids == []:
        return []
    current_period = (today or date.today()).strftime("%Y-%m")
    periods = _previous_months(current_period)
    entity_filter = "" if allowed_entity_ids is None else " AND c.id_ue = ANY(%s)"
    entity_parameters = () if allowed_entity_ids is None else (allowed_entity_ids,)
    cursor.execute(
        """SELECT o.id_operacion, btrim(w.dni) AS dni,
                  concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres) AS nombre,
                  ue.nombre AS entidad,
                  COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato,
                  COALESCE(cfg.tipo_venta, latest_sale.tipo_venta, '') AS tipo_venta,
                  COALESCE(c.regimen, ue.regimen, '') AS regimen,
                  o.requiere_revision,
                  COALESCE(cfg.situacion, 'NORMAL') AS situacion
             FROM cobranzas.operacion o
             JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato
             JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador
             LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue
             LEFT JOIN cobranzas.erp_operacion_config cfg ON cfg.id_operacion = o.id_operacion
             LEFT JOIN LATERAL (
                 SELECT r.tipo_venta
                   FROM cobranzas.remesa_registro r
                  WHERE r.id_operacion = o.id_operacion
                    AND r.tipo_venta IS NOT NULL
                  ORDER BY r.creado_en DESC, r.id_remesa_registro DESC
                  LIMIT 1
             ) latest_sale ON TRUE
            WHERE o.estado = 'VIGENTE'
              AND COALESCE(cfg.situacion, 'NORMAL') = 'NORMAL'"""
        + entity_filter,
        entity_parameters,
    )
    operations = cursor.fetchall()
    cursor.execute(
        """SELECT id_operacion, cobranzas.periodo_norm(periodo) AS periodo,
                  tipo_venta, detalle, importe
             FROM cobranzas.erp_operacion_movimiento
            WHERE cobranzas.periodo_norm(periodo) IN (%s, %s)""",
        periods,
    )
    activity: dict[tuple[int, str], list[dict[str, Any]]] = {}
    for row in cursor.fetchall():
        activity.setdefault((row["id_operacion"], row["periodo"]), []).append(row)
    cursor.execute(
        """SELECT d.id_operacion, cobranzas.periodo_norm(d.periodo) AS periodo,
                  d.tipo_venta, d.motivo_diferencia, d.monto_descontado
             FROM cobranzas.erp_lote_descuento_detalle d
             JOIN cobranzas.erp_lote_descuento l ON l.id_lote = d.id_lote
            WHERE cobranzas.periodo_norm(d.periodo) IN (%s, %s)
              AND l.estado = 'CONCILIADO'""",
        periods,
    )
    for row in cursor.fetchall():
        activity.setdefault((row["id_operacion"], row["periodo"]), []).append(row)

    cursor.execute(
        """SELECT DISTINCT ON (b4.id_operacion, cobranzas.periodo_norm(h.periodo))
                  b4.id_operacion, cobranzas.periodo_norm(h.periodo) AS periodo,
                  h.estimado, h.detalle, h.resultado,
                  NULLIF(upper(btrim(b4.datos_origen #>> '{values,40}')), '') AS tipo_venta
             FROM cobranzas.base4_registro b4
             JOIN cobranzas.base4_importacion i
               ON i.id_base4_importacion = b4.id_base4_importacion
             JOIN cobranzas.base4_historial_periodo h
               ON h.id_base4_registro = b4.id_base4_registro
             JOIN cobranzas.operacion o ON o.id_operacion = b4.id_operacion
            WHERE o.requiere_revision = true
              AND b4.estado_migracion = 'NORMALIZADO'
              AND cobranzas.periodo_norm(h.periodo) IN (%s, %s)
              AND (
                    COALESCE(NULLIF(btrim(h.estimado #>> '{}'), ''), '') <> ''
                    OR COALESCE(NULLIF(btrim(h.resultado #>> '{}'), ''), '') <> ''
                  )
            ORDER BY b4.id_operacion, cobranzas.periodo_norm(h.periodo),
                     i.creado_en DESC, b4.id_base4_registro DESC""",
        periods,
    )
    base4_activity: dict[tuple[int, str], list[dict[str, Any]]] = {}
    base4_types: dict[int, str] = {}
    for row in cursor.fetchall():
        estimate = _historical_text(row["estimado"])
        result_text = _historical_text(row["resultado"])
        amount = parse_decimal(row["resultado"])
        if result_text and amount is None:
            continue
        if not estimate and (amount is None or amount <= 0):
            continue
        operation_id = row["id_operacion"]
        period = row["periodo"]
        base4_activity[(operation_id, period)] = [
            {
                "importe": amount or Decimal("0"),
                "detalle": _historical_text(row["detalle"]),
            }
        ]
        if row["tipo_venta"]:
            base4_types[operation_id] = row["tipo_venta"]

    alerts = []
    for operation in operations:
        requires_review = bool(operation["requiere_revision"])
        source = base4_activity if requires_review else activity
        sale_type = (
            operation["tipo_venta"] or base4_types.get(operation["id_operacion"]) or ""
        ).upper()
        if sale_type not in PAYROLL_TYPES and sale_type not in {"PAGO DIRECTO", "CONTADO"}:
            continue
        monthly = [
            source.get((operation["id_operacion"], period), [])
            for period in periods
        ]
        if any(not events or any(_decimal(event.get("importe") or event.get("monto_descontado")) > 0 for event in events) for events in monthly):
            continue
        details = " ".join(
            str(event.get("detalle") or event.get("motivo_diferencia") or "")
            for events in monthly
            for event in events
        )

        if sale_type in {"PAGO DIRECTO", "CONTADO"}:
            regimen = str(operation["regimen"]).upper()
            recommended = (
                "PLANILLA CAS"
                if "CAS" in regimen
                else "PLANILLA SERUMS"
                if "SERUM" in regimen
                else "PLANILLA"
            )
            reason = "2 meses sin pago"
            situation = "NORMAL"
        elif "convenio" in details.lower():
            recommended = sale_type
            reason = "2 meses sin descuento por falta de convenio"
            situation = "SUSPENDIDO_CONVENIO"
        else:
            recommended = "PAGO DIRECTO"
            reason = "2 meses sin descuento"
            situation = "OBSERVADO"

        alerts.append(
            {
                "id_operacion": operation["id_operacion"],
                "dni": operation["dni"],
                "nombre": operation["nombre"],
                "entidad": operation["entidad"],
                "contrato": operation["contrato"],
                "tipo_venta": sale_type,
                "motivo": reason,
                "tipo_venta_sugerido": recommended,
                "situacion_sugerida": situation,
                "origen": "BASE4" if requires_review else "OPERATIVO",
                "requiere_revision": requires_review,
            }
        )
    return alerts
