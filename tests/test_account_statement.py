from datetime import date

import pytest

from app.account_statement import build_account_statement


def _operation(total_installments=3):
    return {
        "id_contrato": 5,
        "id_operacion": 9,
        "dni": "01234567",
        "nombre": "Ana Pérez",
        "entidad": "DIRIS LIMA ESTE",
        "contrato": "C-100",
        "fecha_contrato": date(2023, 1, 15),
        "regimen": "NOM",
        "cuotas_total": total_installments,
        "importe_cuota": "100.00",
        "monto_total": "300.00",
        "requiere_revision": True,
    }


def test_statement_assigns_partial_results_and_ignores_threshold():
    statement = build_account_statement(
        _operation(),
        [
            {"periodo": "202401", "estimado": "PLANILLA", "resultado": "150"},
            {"periodo": "202402", "estimado": "PLANILLA CAS", "resultado": "0.005"},
        ],
        issued_on=date(2024, 3, 1),
    )

    assert [item["descontado"] for item in statement["items"]] == [
        100,
        50,
        0,
    ]
    assert [item["periodo"] for item in statement["items"]] == [
        "202401",
        "202401",
        "202402",
    ]
    assert [item["descuento_por"] for item in statement["items"]] == [
        "PLANILLA",
        "PLANILLA",
        "PLANILLA CAS",
    ]
    assert statement["total_descontado"] == 150
    assert statement["saldo"] == 150
    assert statement["cuotas_canceladas"] == 2
    assert statement["saldo_cuotas"] == 1
    assert statement["estado"] == "PENDIENTE"
    assert statement["requiere_revision"] is True


def test_statement_keeps_all_installments_and_uses_first_discount_date():
    statement = build_account_statement(
        _operation(total_installments=20),
        [{"periodo": "202402", "estimado": "OTRO", "resultado": "0.005"}],
        first_discount_date="2025-03-15T00:00:00",
        issued_on=date(2025, 4, 1),
    )

    assert len(statement["items"]) == 20
    assert statement["items"][0]["periodo"] == "202503"
    assert statement["items"][-1]["periodo"] == "202610"
    assert statement["items"][0]["descuento_por"] == "-"
    assert statement["cuotas_canceladas"] == 0
    assert statement["saldo_cuotas"] == 20


def test_statement_matches_compact_and_normalized_period_formats():
    statement = build_account_statement(
        _operation(),
        [
            {
                "periodo": "2024-01",
                "estimado": "PLANILLA",
                "resultado": "100.00",
            }
        ],
        issued_on=date(2024, 2, 1),
    )

    assert statement["items"][0]["periodo"] == "202401"
    assert statement["items"][0]["descontado"] == 100


def test_statement_marks_cancelled_when_monetary_balance_is_zero_or_less():
    operation = _operation()
    operation["monto_total"] = "100.00"
    statement = build_account_statement(
        operation,
        [{"periodo": "202401", "estimado": "PAGO DIRECTO", "resultado": "150"}],
    )

    assert statement["cuotas_canceladas"] == 2
    assert statement["saldo"] == -50
    assert statement["estado"] == "CANCELADO"


def test_statement_rejects_zero_installment_amount():
    operation = _operation()
    operation["importe_cuota"] = "0"

    with pytest.raises(ValueError, match="mayor que cero"):
        build_account_statement(operation, [])
