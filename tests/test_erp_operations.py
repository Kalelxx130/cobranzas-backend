from datetime import date
from decimal import Decimal

import pytest

from app.erp_operations import (
    apply_operation_payment,
    collection_alerts,
    collection_lot_candidates,
    _previous_months,
)


class FakeCursor:
    def __init__(self, results):
        self.results = iter(results)
        self.statements = []

    def execute(self, query, parameters=None):
        self.statements.append((query, parameters))

    def fetchone(self):
        return next(self.results)

    def fetchall(self):
        return next(self.results)


def test_collection_lot_uses_double_installment_only_for_returning_workers():
    cursor = FakeCursor(
        [
            [
                {
                    "id_operacion": 1,
                    "dni": "01234567",
                    "nombre": "Ana Pérez",
                    "entidad": "DIRIS",
                    "contrato": "C-1",
                    "tipo_venta": "PLANILLA",
                    "monto_total": "1000.00",
                    "saldo": "900.00",
                    "importe_cuota": "100.00",
                    "nuevo": False,
                },
                {
                    "id_operacion": 2,
                    "dni": "01234568",
                    "nombre": "Luis Soto",
                    "entidad": "DIRIS",
                    "contrato": "C-2",
                    "tipo_venta": "PLANILLA CAS",
                    "monto_total": "1000.00",
                    "saldo": "900.00",
                    "importe_cuota": "100.00",
                    "nuevo": True,
                },
            ]
        ]
    )

    result = collection_lot_candidates(cursor, "2026-07")

    assert [row["monto_enviar"] for row in result] == [
        Decimal("200.00"),
        Decimal("100.00"),
    ]
    assert cursor.statements[0][1] == ("2026-07",)
    assert "o.requiere_revision = false" in cursor.statements[0][0]


def test_collection_lot_candidates_are_limited_to_assigned_entities():
    cursor = FakeCursor([[]])

    assert collection_lot_candidates(cursor, "2026-07", [3]) == []

    query, parameters = cursor.statements[0]
    assert "AND c.id_ue = ANY(%s)" in query
    assert parameters == ("2026-07", [3])


def test_apply_operation_payment_updates_balance_and_counts_partial_quota():
    cursor = FakeCursor(
        [
            {
                "id_operacion": 12,
                "importe_cuota": Decimal("100.00"),
                "cuotas_total": 5,
                "cuotas_pagadas": 1,
                "monto_total": Decimal("500.00"),
                "saldo_pendiente": None,
                "estado": "VIGENTE",
                "requiere_revision": False,
            },
            {"total": "100.00"},
        ]
    )

    new_balance = apply_operation_payment(cursor, 12, Decimal("150.00"))

    assert new_balance == Decimal("250.00")
    update_sql, update_values = cursor.statements[-1]
    assert "SET cuotas_pagadas = %s, saldo_pendiente = %s" in update_sql
    assert update_values == (2, Decimal("250.00"), "VIGENTE", 12)


def test_apply_operation_payment_derives_paid_installments_from_total_paid():
    cursor = FakeCursor(
        [
            {
                "id_operacion": 12,
                "importe_cuota": Decimal("100.00"),
                "cuotas_total": 5,
                "cuotas_pagadas": 4,
                "monto_total": Decimal("500.00"),
                "saldo_pendiente": Decimal("500.00"),
                "estado": "VIGENTE",
                "requiere_revision": False,
            },
            {
                "id_operacion": 12,
                "importe_cuota": Decimal("100.00"),
                "cuotas_total": 5,
                "cuotas_pagadas": 0,
                "monto_total": Decimal("500.00"),
                "saldo_pendiente": Decimal("450.00"),
                "estado": "VIGENTE",
                "requiere_revision": False,
            },
        ]
    )

    first_balance = apply_operation_payment(cursor, 12, Decimal("50.00"))
    second_balance = apply_operation_payment(cursor, 12, Decimal("50.00"))

    assert (first_balance, second_balance) == (
        Decimal("450.00"),
        Decimal("400.00"),
    )
    assert cursor.statements[1][1] == (0, Decimal("450.00"), "VIGENTE", 12)
    assert cursor.statements[3][1] == (1, Decimal("400.00"), "VIGENTE", 12)


def test_previous_months_crosses_year_boundary():
    assert _previous_months("2026-01") == ("2025-12", "2025-11")


def test_direct_payment_alert_recommends_payroll_by_regime():
    cursor = FakeCursor(
        [
            [
                {
                    "id_operacion": 4,
                    "dni": "01234567",
                    "nombre": "Ana Pérez",
                    "entidad": "DIRIS",
                    "contrato": "C-4",
                    "tipo_venta": "PAGO DIRECTO",
                    "regimen": "CAS",
                    "situacion": "NORMAL",
                    "requiere_revision": False,
                }
            ],
            [],
            [
                {
                    "id_operacion": 4,
                    "periodo": "2025-12",
                    "monto_descontado": Decimal("0"),
                    "motivo_diferencia": "Sin pago",
                },
                {
                    "id_operacion": 4,
                    "periodo": "2025-11",
                    "monto_descontado": Decimal("0"),
                    "motivo_diferencia": "Sin pago",
                },
            ],
            [],
        ]
    )

    alerts = collection_alerts(cursor, date(2026, 1, 1), [3])

    assert len(alerts) == 1
    assert alerts[0]["tipo_venta_sugerido"] == "PLANILLA CAS"
    assert alerts[0]["motivo"] == "2 meses sin pago"
    assert alerts[0]["origen"] == "OPERATIVO"
    assert alerts[0]["requiere_revision"] is False
    operations_query, operations_parameters = cursor.statements[0]
    assert "AND c.id_ue = ANY(%s)" in operations_query
    assert operations_parameters == ([3],)
    for statement_index in (1, 2):
        query, parameters = cursor.statements[statement_index]
        assert "cobranzas.periodo_norm" in query
        assert parameters == ("2025-12", "2025-11")


def test_base4_alerts_are_informative_and_require_two_recorded_zero_months():
    cursor = FakeCursor(
        [
            [
                {
                    "id_operacion": 9,
                    "dni": "01234569",
                    "nombre": "Rosa Díaz",
                    "entidad": "DIRIS",
                    "contrato": "C-9",
                    "tipo_venta": "",
                    "regimen": "CAS",
                    "situacion": "NORMAL",
                    "requiere_revision": True,
                }
            ],
            [],
            [],
            [
                {
                    "id_operacion": 9,
                    "periodo": "2025-12",
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
                {
                    "id_operacion": 9,
                    "periodo": "2025-11",
                    "estimado": "PLANILLA CAS",
                    "detalle": "Sin descuento",
                    "resultado": "0.00",
                    "tipo_venta": "PLANILLA CAS",
                },
            ],
        ]
    )

    alerts = collection_alerts(cursor, date(2026, 1, 1))

    assert len(alerts) == 1
    assert alerts[0]["origen"] == "BASE4"
    assert alerts[0]["requiere_revision"] is True
    assert alerts[0]["tipo_venta_sugerido"] == "PAGO DIRECTO"
    assert alerts[0]["situacion_sugerida"] == "OBSERVADO"
    history_query, history_parameters = cursor.statements[3]
    assert "cobranzas.periodo_norm(h.periodo)" in history_query
    assert history_parameters == ("2025-12", "2025-11")


def test_collection_lot_rejects_zero_installment_amount():
    cursor = FakeCursor(
        [
            [
                {
                    "id_operacion": 3,
                    "dni": "01234567",
                    "nombre": "Ana Pérez",
                    "entidad": "DIRIS",
                    "contrato": "C-3",
                    "tipo_venta": "PLANILLA",
                    "monto_total": "100.00",
                    "saldo": "100.00",
                    "importe_cuota": "0",
                    "nuevo": False,
                }
            ]
        ]
    )

    with pytest.raises(ValueError, match="mayor que cero"):
        collection_lot_candidates(cursor, "2026-07")
