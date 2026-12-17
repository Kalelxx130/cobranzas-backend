from datetime import date, datetime
from decimal import Decimal
from typing import Any

from app.periods import normalize_period
from app.remesa import clean_text, parse_date, parse_decimal

DISCOUNT_THRESHOLD = Decimal("0.005")
DISCOUNT_TYPES = {"PLANILLA", "PLANILLA CAS", "PAGO DIRECTO"}


def _period_date(value: Any) -> date | None:
    period = normalize_period(clean_text(value))
    if period is None:
        return None
    try:
        year, month = period.split("-")
        return date(int(year), int(month), 1)
    except ValueError:
        return None


def _source_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean_text(value)
    parsed = parse_date(text)
    if parsed is not None:
        return parsed
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        return None


def _add_months(value: date, count: int) -> date:
    month_index = value.year * 12 + value.month - 1 + count
    return date(month_index // 12, month_index % 12 + 1, 1)


def _discount_type(value: Any) -> str:
    label = clean_text(value).upper()
    return label if label in DISCOUNT_TYPES else "-"


def build_account_statement(
    operation: dict[str, Any],
    history: list[dict[str, Any]],
    first_discount_date: Any = None,
    issued_on: date | None = None,
) -> dict[str, Any]:
    total_installments = int(operation["cuotas_total"])
    installment_amount = parse_decimal(operation.get("importe_cuota"))
    if total_installments <= 0:
        raise ValueError("El contrato no tiene un número válido de cuotas")
    if installment_amount is None or installment_amount <= 0:
        raise ValueError("El importe de cuota debe ser mayor que cero para calcular el reporte")
    total_amount = parse_decimal(operation.get("monto_total"))
    if total_amount is None:
        total_amount = installment_amount * total_installments

    periods = []
    history_by_period = {}
    for row in history:
        period_date = _period_date(row.get("periodo"))
        if period_date is None:
            continue
        result = parse_decimal(row.get("resultado")) or Decimal("0")
        periods.append((period_date, row, result))
        history_by_period[period_date.strftime("%Y%m")] = row
    periods.sort(key=lambda item: item[0])

    assigned: dict[int, dict[str, Any]] = {}
    next_installment = 1
    discounted_periods = []
    for period_date, row, result in periods:
        if result <= DISCOUNT_THRESHOLD:
            continue
        discounted_periods.append(period_date)
        remaining = result
        while remaining > 0 and next_installment <= total_installments:
            discounted = min(remaining, installment_amount)
            assigned[next_installment] = {
                "period": period_date.strftime("%Y%m"),
                "discounted": discounted,
            }
            remaining -= discounted
            next_installment += 1

    if discounted_periods:
        first_pending_period = _add_months(discounted_periods[-1], 1)
    else:
        starting_date = (
            _source_date(first_discount_date)
            or _source_date(operation.get("fecha_contrato"))
            or issued_on
            or date.today()
        )
        first_pending_period = date(starting_date.year, starting_date.month, 1)

    installments = []
    total_discounted = Decimal("0")
    for number in range(1, total_installments + 1):
        payment = assigned.get(number)
        if payment:
            period = payment["period"]
            discounted = payment["discounted"]
            detail = "Descontado"
            total_discounted += discounted
        else:
            period_date = _add_months(first_pending_period, number - next_installment)
            period = period_date.strftime("%Y%m")
            discounted = Decimal("0")
            detail = "En proceso"

        source_period = history_by_period.get(period, {})
        installments.append(
            {
                "numero": number,
                "periodo": period,
                "cuota": installment_amount,
                "descuento_por": _discount_type(source_period.get("estimado")),
                "detalle": detail,
                "descontado": discounted,
            }
        )

    installments_paid = len(assigned)
    remaining_amount = total_amount - total_discounted
    remaining_installments = max(0, total_installments - installments_paid)
    status = (
        "CANCELADO"
        if installments_paid >= total_installments or remaining_amount <= 0
        else "PENDIENTE"
    )
    return {
        **operation,
        "fecha_emision": issued_on or date.today(),
        "total_descontado": total_discounted,
        "saldo": remaining_amount,
        "cuotas_canceladas": installments_paid,
        "saldo_cuotas": remaining_installments,
        "estado": status,
        "items": installments,
    }
