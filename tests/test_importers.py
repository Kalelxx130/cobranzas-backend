import json
from datetime import date, time
from io import BytesIO
from unittest.mock import MagicMock, patch

from openpyxl import Workbook
from fastapi import Request
from fastapi.testclient import TestClient

from app.base4 import (
    CURRENT_BASE_SHEETS,
    ParsedBase4,
    parse_base4,
    parse_base4_source_row,
    parse_current_base4,
)
from app.base4_importer import import_base4
from app.database import get_write_connection
from app.data_imports import ImportConflict
from app.main import app
from app.remesa import json_value, parse_date, parse_remesa
from app.routes import _base4_batch_duplicate_reviews, _manager_username
from app.schemas import Base4BatchPreviewRead, Base4CorrectionUpdate
from app.security import require_admin


def build_remesa(condition: str = "276") -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "CTTO",
            "FECHA",
            "EMPRESA",
            "AP_PATERNO",
            "AP_MATERNO",
            "NOMBRES",
            "DNI",
            "UNIDAD EJECUTORA",
            "N° CUOTAS",
            "IMPORTE DE CUOTA",
            "TOTAL DE CREDITO",
            "CONDICION LABORAL",
            "TIPO DE VENTA",
            "ESTADO",
            "AÑO DE PRODUCCION",
            "MES DE PRODUCCIÓN",
        ]
    )
    sheet.append(
        [
            "C-100",
            date(2026, 12, 1),
            "MINSA",
            "Apellido",
            "Materno",
            "Nombre",
            "12345678",
            "DIRIS LIMA ESTE",
            12,
            165,
            1980,
            condition,
            "PLANILLA",
            "APROBADO",
            2026,
            "DICIEMBRE",
        ]
    )
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def build_base4(
    sheet_name: str = "BaseDatos",
    current_layout: bool = False,
    dni: str = "12345678",
    invalid_installments: bool = False,
    regimen: str = "276",
) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = sheet_name
    headers = [f"Campo {index}" for index in range(1, 279)]
    if current_layout:
        for index, value in {
            8: "CTTO",
            17: "DNI",
            31: "UNIDAD EJECUTORA",
            32: "N° CUOTAS",
            33: "IMPORTE DE CUOTA",
            34: "TOTAL CREDITO",
            37: "CONDICIÓN LABORAL",
        }.items():
            headers[index] = value
    sheet.append(headers)

    def row(contract: str, dni: str) -> list:
        values = [None] * 278
        values[8] = contract
        values[9] = date(2026, 1, 10)
        values[11:14] = ["Apellido", "Materno", "Nombre"]
        values[15] = "COD-01"
        values[17] = dni
        values[31] = "DIRIS LIMA ESTE"
        values[32] = 12
        values[33] = 165
        values[34] = 1980
        values[37] = regimen
        values[40] = "PLANILLA"
        values[263] = 1815
        values[266] = "ANULADO"
        values[52] = 165
        return values

    first_row = row("C-100", dni)
    if invalid_installments:
        first_row[32] = None
    sheet.append(first_row)
    sheet.append(row("C-100", dni))
    sheet.append(row("C-101", ""))
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def current_base_uploads(
    dni_by_manager: dict[str, str],
) -> list[tuple[str, tuple[str, bytes, str]]]:
    files = []
    for manager, sheet_name in CURRENT_BASE_SHEETS.items():
        extension = ".xlsm" if manager in {"CRISTIAN", "ANGIE"} else ".xlsx"
        filename = f"BASE_{manager.replace(' ', '_')}{extension}"
        files.append(
            (
                "files",
                (
                    filename,
                    build_base4(
                        sheet_name,
                        current_layout=True,
                        dni=dni_by_manager[manager],
                    ),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            )
        )
    return files


def test_remesa_parser_normalizes_month_and_regime():
    parsed = parse_remesa("remesa.xlsx", build_remesa())

    assert parsed.valid
    assert parsed.period == "202612"
    assert parsed.rows_seen == 1
    assert parsed.rows[0]["regimen"] == "NOM"
    assert parsed.rows[0]["installments_total"] == 12


def test_remesa_parser_accepts_serums_as_an_independent_regime():
    parsed = parse_remesa("remesa.xlsx", build_remesa(condition="SERUMS"))

    assert parsed.valid
    assert parsed.rows[0]["regimen"] == "SERUMS"


def test_base4_parser_accepts_serums_without_a_regime_alert():
    parsed = parse_base4("base4.xlsm", build_base4(regimen="SERUMS"))

    assert parsed.rows[0]["regimen"] == "SERUMS"
    assert "Régimen laboral no reconocido" not in parsed.rows[0]["observations"]


def test_json_value_serializes_excel_time_values():
    assert json_value(time(8, 15)) == "08:15:00"


def test_parse_date_accepts_iso_datetime_from_base4_json():
    assert parse_date("2026-01-10T00:00:00") == date(2026, 1, 10)


def test_remesa_parser_rejects_missing_dni():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(
        [
            "CTTO", "FECHA", "EMPRESA", "AP_PATERNO", "AP_MATERNO", "NOMBRES",
            "DNI", "UNIDAD EJECUTORA", "N° CUOTAS", "IMPORTE DE CUOTA",
            "TOTAL DE CREDITO", "CONDICION LABORAL", "TIPO DE VENTA", "ESTADO",
            "AÑO DE PRODUCCION", "MES DE PRODUCCIÓN",
        ]
    )
    sheet.append(
        [
            "C-100", date(2026, 12, 1), "MINSA", "Apellido", "Materno", "Nombre",
            None, "DIRIS LIMA ESTE", 12, 165, 1980, "CAS", "PLANILLA",
            "APROBADO", 2026, "DICIEMBRE",
        ]
    )
    stream = BytesIO()
    workbook.save(stream)

    parsed = parse_remesa("remesa.xlsx", stream.getvalue())

    assert not parsed.valid
    assert not parsed.rows
    assert "DNI debe tener 8 dígitos" in parsed.issues[0].message


def test_base4_parser_preserves_all_rows_and_vertical_periods():
    parsed = parse_base4("base4.xlsm", build_base4())

    assert parsed.valid
    assert parsed.rows_seen == 3
    assert len(parsed.rows) == 3
    assert len(parsed.rows[0]["history"]) == 60
    assert parsed.rows[0]["history"][0]["period"] == "202112"
    assert parsed.rows[0]["history"][-1]["period"] == "202611"
    assert parsed.rows[0]["regimen"] == "NOM"
    assert len(parsed.observations) == 2
    assert "repetida" in parsed.observations[0].message
    assert parsed.rows[1]["observations"] == [
        "Clave DNI + unidad ejecutora + contrato repetida en esta base"
    ]
    assert "DNI no válido" in parsed.rows[2]["observations"]


def test_base4_parser_keeps_invalid_installments_for_review():
    parsed = parse_base4(
        "base4.xlsm",
        build_base4(invalid_installments=True),
    )

    assert len(parsed.rows) == 3
    assert parsed.rows[0]["installments_total"] is None
    assert "N° CUOTAS no válido" in parsed.rows[0]["observations"]
    assert parsed.rows[0]["duplicate_key"] is not None


def test_base4_corrected_source_row_is_revalidated():
    parsed = parse_base4("base4.xlsm", build_base4())
    corrected_source = {
        **parsed.rows[2]["raw"],
        "values": list(parsed.rows[2]["raw"]["values"]),
    }
    corrected_source["values"][17] = "87654321"

    corrected = parse_base4_source_row(corrected_source)

    assert len(corrected.rows) == 1
    assert corrected.rows[0]["dni"] == "87654321"
    assert corrected.rows[0]["observations"] == []


def test_base4_correction_request_accepts_only_review_fields():
    correction = Base4CorrectionUpdate(
        changes={"dni": "87654321", "condition": "NOMBRADO"}
    )

    assert correction.changes == {"dni": "87654321", "condition": "NOMBRADO"}
    try:
        Base4CorrectionUpdate(changes={"id_operacion": "123"})
    except ValueError:
        pass
    else:
        raise AssertionError("Internal database fields must not be editable")


def test_base4_import_turns_financial_conflicts_into_review_rows():
    class Cursor:
        def __init__(self):
            self.executions = []
            self.result = None

        def execute(self, query, parameters=None):
            self.executions.append((query, parameters))
            if "RETURNING id_base4_importacion" in query:
                self.result = {"id_base4_importacion": 10}
            elif "RETURNING id_base4_registro" in query:
                self.result = {"id_base4_registro": 20}
            elif query.startswith("SELECT id_base4_importacion"):
                self.result = None

        def fetchone(self):
            return self.result

    cursor = Cursor()
    source = parse_base4("base4.xlsm", build_base4())
    row = {**source.rows[0], "history": []}
    parsed = ParsedBase4(source.digest, 1, [row], [])
    with (
        patch("app.base4_importer.load_entity_state", return_value={}),
        patch("app.base4_importer.upsert_worker", return_value=(30, True)),
        patch("app.base4_importer.get_or_create_entity", return_value=40),
        patch("app.base4_importer.upsert_contract", return_value=(50, True)),
        patch(
            "app.base4_importer.upsert_operation",
            side_effect=ImportConflict(
                f"Fila {row['excel_row']}: el contrato ya existe con datos financieros distintos"
            ),
        ) as upsert_operation,
    ):
        result = import_base4(cursor, parsed, "base4.xlsm")

    registry_insert = next(
        parameters
        for query, parameters in cursor.executions
        if "INSERT INTO cobranzas.base4_registro" in query
    )
    assert result["filas_importadas"] == 1
    assert result["filas_en_revision"] == 1
    assert result["trabajadores_nuevos"] == 0
    assert result["contratos_nuevos"] == 0
    assert result["operaciones_nuevas"] == 0
    assert registry_insert[3] == "PENDIENTE_REVISION"
    assert registry_insert[5].adapted == [
        f"Fila {row['excel_row']}: el contrato ya existe con datos financieros distintos"
    ]
    assert registry_insert[6:] == (None, None, None)
    assert any(query == "ROLLBACK TO SAVEPOINT base4_row_normalization" for query, _ in cursor.executions)
    upsert_operation.assert_called_once()


def test_base4_import_reloads_entity_state_after_row_rollback():
    class Cursor:
        def __init__(self):
            self.executions = []
            self.result = None
            self.registry_id = 20

        def execute(self, query, parameters=None):
            self.executions.append((query, parameters))
            if "RETURNING id_base4_importacion" in query:
                self.result = {"id_base4_importacion": 10}
            elif "RETURNING id_base4_registro" in query:
                self.result = {"id_base4_registro": self.registry_id}
                self.registry_id += 1
            elif query.startswith("SELECT id_base4_importacion"):
                self.result = None

        def fetchone(self):
            return self.result

    source = parse_base4("base4.xlsm", build_base4())
    base_row = source.rows[0]
    rows = [
        {
            **base_row,
            "excel_row": row_number,
            "contract": f"C-{row_number}",
            "contract_key": f"C-{row_number}",
            "history": [],
        }
        for row_number in (2, 3)
    ]
    parsed = ParsedBase4(source.digest, 2, rows, [])
    initial_state = {}
    refreshed_state = {}
    states_used = []

    def get_entity(_cursor, _row, entity_state):
        states_used.append(entity_state)
        entity_state["new_entity"] = True
        return 40

    cursor = Cursor()
    with (
        patch(
            "app.base4_importer.load_entity_state",
            side_effect=[initial_state, refreshed_state],
        ) as load_state,
        patch("app.base4_importer.upsert_worker", return_value=(30, True)),
        patch("app.base4_importer.get_or_create_entity", side_effect=get_entity),
        patch(
            "app.base4_importer.upsert_contract",
            side_effect=[ImportConflict("conflicto"), (50, True)],
        ),
        patch("app.base4_importer.upsert_operation", return_value=(60, True)),
    ):
        result = import_base4(cursor, parsed, "base4.xlsm")

    registry_rows = [
        parameters
        for query, parameters in cursor.executions
        if "INSERT INTO cobranzas.base4_registro" in query
    ]
    assert [parameters[3] for parameters in registry_rows] == [
        "PENDIENTE_REVISION",
        "NORMALIZADO",
    ]
    assert states_used == [initial_state, refreshed_state]
    assert load_state.call_count == 2
    assert result["filas_en_revision"] == 1


def test_current_base_parser_uses_filename_manager_and_expected_sheet():
    source = parse_current_base4(
        "BASE_MINSA_ANGIE_ACTUALIZADA.xlsx",
        build_base4("BASE", current_layout=True),
    )

    assert source is not None
    assert source.current_manager == "ANGIE"
    assert source.sheet_name == "BASE"
    assert source.parsed.valid
    assert source.parsed.rows_seen == 3


def test_current_base_parser_rejects_unknown_manager_filename():
    assert parse_current_base4("base_sin_gestor.xlsx", build_base4()) is None


def test_current_base_manager_username_matches_maria_jose_login():
    assert _manager_username("MARIA JOSE") == "mariajose"


def test_current_base_batch_preview_requires_six_known_managers():
    files = current_base_uploads(
        {manager: f"1234567{index}" for index, manager in enumerate(CURRENT_BASE_SHEETS, start=1)}
    )
    original_override = app.dependency_overrides.get(require_admin)
    app.dependency_overrides[require_admin] = lambda: {
        "username": "admin",
        "role": "rol_administrador",
    }
    try:
        response = TestClient(app).post(
            "/api/v1/historical/base4/batch-preview",
            files=files,
        )
    finally:
        if original_override is None:
            app.dependency_overrides.pop(require_admin, None)
        else:
            app.dependency_overrides[require_admin] = original_override

    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is True
    assert result["rows_seen"] == 18
    assert result["rows_to_load"] == 18
    assert result["rows_pending_review"] == 12
    assert len(result["files"]) == 6


def test_current_base_batch_preview_blocks_cross_file_duplicates():
    dni_by_manager = {
        manager: (
            "12345678"
            if manager in {"CRISTIAN", "MERCEDES"}
            else f"1234567{index}"
        )
        for index, manager in enumerate(CURRENT_BASE_SHEETS, start=1)
    }
    files = current_base_uploads(dni_by_manager)
    original_override = app.dependency_overrides.get(require_admin)
    app.dependency_overrides[require_admin] = lambda: {
        "username": "admin",
        "role": "rol_administrador",
    }
    try:
        response = TestClient(app).post(
            "/api/v1/historical/base4/batch-preview",
            files=files,
        )
    finally:
        if original_override is None:
            app.dependency_overrides.pop(require_admin, None)
        else:
            app.dependency_overrides[require_admin] = original_override

    assert response.status_code == 200
    result = response.json()
    assert result["valid"] is True
    assert result["cross_file_duplicates"] == [
        {
            "duplicate_id": 1,
            "copies": [
                {"current_manager": "CRISTIAN", "row": 2},
                {"current_manager": "MERCEDES", "row": 2},
            ],
        }
    ]
    review_rows, resolutions = _base4_batch_duplicate_reviews(
        Base4BatchPreviewRead.model_validate(result),
        json.dumps(
            [{"duplicate_id": 1, "current_manager": "MERCEDES", "row": 2}]
        ),
    )
    assert review_rows == {("CRISTIAN", 2)}
    assert resolutions == [
        {"duplicate_id": 1, "keep_manager": "MERCEDES", "keep_row": 2}
    ]


def test_current_base_batch_import_records_audit_for_uploaded_files():
    files = current_base_uploads(
        {
            manager: f"1234567{index}"
            for index, manager in enumerate(CURRENT_BASE_SHEETS, start=1)
        }
    )
    connection = MagicMock()
    original_overrides = app.dependency_overrides.copy()

    def fake_admin(request: Request):
        user = {"username": "admin", "role": "rol_administrador"}
        request.state.auth_user = user
        return user

    app.dependency_overrides[require_admin] = fake_admin
    app.dependency_overrides[get_write_connection] = lambda: connection
    try:
        client = TestClient(app)
        preview = client.post(
            "/api/v1/historical/base4/batch-preview",
            files=files,
        ).json()
        fake_result = {
            "id_base4_importacion": 1,
            "filas_leidas": 3,
            "filas_importadas": 3,
            "filas_en_revision": 2,
            "trabajadores_nuevos": 0,
            "contratos_nuevos": 0,
            "operaciones_nuevas": 0,
            "historial_periodos": 180,
        }
        with (
            patch("app.routes.import_base4", return_value=fake_result),
            patch("app.routes._record_erp_audit") as record_audit,
        ):
            response = client.post(
                "/api/v1/historical/base4/batch-import",
                files=files,
                data={
                    "expected_sha256": preview["sha256"],
                    "confirm": "true",
                },
            )
    finally:
        app.dependency_overrides.clear()
        app.dependency_overrides.update(original_overrides)

    assert response.status_code == 200
    audited_files = record_audit.call_args.args[2]["archivos"]
    assert len(audited_files) == 6
    assert {item["gestor_actual"] for item in audited_files} == set(CURRENT_BASE_SHEETS)
    assert all(item["filas"] == 3 and item["sha256"] for item in audited_files)
