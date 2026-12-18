import json
import time
from datetime import date
from io import BytesIO
from zipfile import ZipFile

from fastapi.testclient import TestClient
from openpyxl import Workbook, load_workbook
from starlette.requests import Request

from app.main import app
from app import payroll_routes
from app.payroll_generation import (
    PayrollInputError,
    WordUnavailableError,
    generate_payroll_archive,
    parse_payroll_workbook,
)
from app.security import ROLE_ANALYST, require_session


def build_payroll_workbook(regimen: str = "NOMBRADO") -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)

    listing = workbook.create_sheet("PARA LISTADO")
    listing.append(
        ["PATERNO", "MATERNO", "NOMBRES", "UNIDADEJECUTORA", "NRO", "REGIMEN", "MTODES"]
    )
    listing.append(["SMITH", "DOE", "ALEX", "DIRIS TEST", 12345678, regimen, 120.5])

    letters = workbook.create_sheet(" PARA CARTA")
    letters.append(["NCARTA", "ENTIDAD", "MONTO", "REGIMEN"])
    letters.append(["C/003010", "DIRIS TEST", 120.5, regimen])

    prn = workbook.create_sheet("PRN Y TXT")
    prn.append(
        [
            "ID",
            "DNI",
            "NOMBRE",
            "FECHADECONTRATO",
            "CUOTASPAGADAS",
            "CUOTATOTAL",
            "PENSION",
            "DESCUENTO",
            "PENSIONTOTAL",
            "CONTRATO",
            "REGIMEN",
            "UNIDADEJECUTORA",
        ]
    )
    prn.append(
        [
            21031126,
            "87654321",
            "WORKER PRN",
            date(2026, 1, 1),
            2,
            18,
            120,
            0,
            2160,
            "CTR-1",
            regimen,
            "DIRIS TEST",
        ]
    )
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def build_mct_workbook() -> bytes:
    workbook = Workbook()
    workbook.remove(workbook.active)

    listing = workbook.create_sheet("LISTADO")
    listing.append(
        ["PATERNO", "MATERNO", "NOMBRES", "UNIDADEJECUTORA", "NRO", "REGIMEN", "MTODES"]
    )
    listing.append(["SMITH", "DOE", "ALEX", "DRE TEST", "01234567", "NOMBRADO", 165])
    listing.append(["PEREZ", "ROJAS", "MIA", "DRE TEST", "12345678", "NOMBRADO", 165])
    listing.append(["LOPEZ", "DIAZ", "SAM", "UGEL TEST", "87654321", "NOMBRADO", 165])

    letters = workbook.create_sheet("CARTA")
    letters.append(["NCARTA", "ENTIDAD", "MONTO", "REGIMEN"])
    letters.append(["C/001", "DRE TEST", 330, "NOMBRADO"])
    letters.append(["C/002", "UGEL TEST", 165, "NOMBRADO"])

    mct = workbook.create_sheet("PLANTILLA_MCT")
    mct.append(
        [
            "periodo",
            "empresa",
            "codmod",
            "cargo",
            "carben",
            "t_plani",
            "coddes",
            "mtodes",
            "paterno",
            "materno",
            "nombres",
            "finicre",
            "tipo_doc",
            "nro",
            "cod_ugel",
            "UNIDAD OPERATIVA I",
            "UNIDAD EJECUTORA",
        ]
    )
    mct.append(
        [
            "202612",
            "22",
            0,
            0,
            0,
            "A",
            "1010",
            165,
            "SMITH",
            "DOE",
            "ALEX",
            date(2025, 10, 15),
            "1",
            1234567,
            "CY",
            "DRE TEST",
            "DRE TEST",
        ]
    )
    mct.append(
        [
            "202612",
            "22",
            0,
            0,
            0,
            "A",
            "1010",
            165,
            "PEREZ",
            "ROJAS",
            "MIA",
            date(2025, 11, 6),
            "1",
            "12345678",
            "CY",
            "DRE TEST",
            "DRE TEST",
        ]
    )
    mct.append(
        [
            "202612",
            "22",
            0,
            0,
            0,
            "A",
            "1010",
            165,
            "LOPEZ",
            "DIAZ",
            "SAM",
            date(2025, 12, 1),
            "1",
            "87654321",
            "CZ",
            "UGEL TEST",
            "UGEL TEST",
        ]
    )
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue()


def test_payroll_parser_keeps_list_and_prn_sheets_independent():
    parsed = parse_payroll_workbook("source.xlsm", build_payroll_workbook())

    assert len(parsed.letter_groups) == 1
    assert parsed.letter_groups[0].people[0].dni == "12345678"
    assert parsed.letter_groups[0].people[0].full_name == "SMITH DOE ALEX"
    assert parsed.letter_groups[0].letter_number == "C/003010"
    assert parsed.letter_groups[0].total == 120.5
    assert parsed.prn_groups[0].people[0].dni == "87654321"
    assert parsed.prn_groups[0].people[0].full_name == "WORKER PRN"
    assert any("no se corrigen automáticamente" in warning for warning in parsed.warnings)
    assert "12345678" not in " ".join(parsed.warnings)
    assert "87654321" not in " ".join(parsed.warnings)


def test_serums_uses_existing_prn_txt_generation_format():
    parsed = parse_payroll_workbook(
        "source.xlsm",
        build_payroll_workbook(regimen="SERUMS"),
    )
    assert parsed.letter_groups[0].regimen == "SERUMS"
    assert parsed.prn_groups[0].regimen == "SERUMS"

    archive_bytes = generate_payroll_archive(
        parsed,
        None,
        None,
        "DICIEMBRE 2026",
        include_prn=True,
        include_txt=True,
        include_letters=False,
        output_format="PDF",
        include_list=False,
    )

    with ZipFile(BytesIO(archive_bytes)) as archive:
        assert "DIRIS TEST/21031126 SERUMS.prn" in archive.namelist()
        assert "DIRIS TEST/21031126 SERUMS.txt" in archive.namelist()


def test_mct_workbook_parses_without_prn_and_groups_by_unit_and_company():
    parsed = parse_payroll_workbook("source.xlsm", build_mct_workbook())

    assert parsed.has_prn_sheet is False
    assert len(parsed.letter_groups) == 2
    assert len(parsed.prn_groups) == 0
    assert len(parsed.mct_groups) == 2
    assert [group.unit for group in parsed.mct_groups] == ["DRE TEST", "UGEL TEST"]
    assert all(group.company == "22" for group in parsed.mct_groups)
    assert "no se pueden generar esos archivos" in " ".join(parsed.warnings)


def test_mct_archive_preserves_template_columns_and_cell_formats():
    parsed = parse_payroll_workbook("source.xlsm", build_mct_workbook())
    archive_bytes = generate_payroll_archive(
        parsed,
        None,
        None,
        "DICIEMBRE 2026",
        include_prn=False,
        include_txt=False,
        include_letters=False,
        output_format="PDF",
        include_list=False,
        include_mct=True,
    )

    with ZipFile(BytesIO(archive_bytes)) as archive:
        assert archive.namelist() == [
            "DRE TEST/A261222.1010.xlsx",
            "UGEL TEST/A261222.1010.xlsx",
        ]
        output = load_workbook(
            BytesIO(archive.read("DRE TEST/A261222.1010.xlsx")), data_only=True
        )["PLANTILLA_MCT"]

    assert output.max_row == 3
    assert output.max_column == 15
    assert [cell.value for cell in output[1]] == [
        "periodo",
        "empresa",
        "codmod",
        "cargo",
        "carben",
        "t_plani",
        "coddes",
        "mtodes",
        "paterno",
        "materno",
        "nombres",
        "finicre",
        "tipo_doc",
        "nro",
        "cod_ugel",
    ]
    assert output["L2"].value == "20251015"
    assert output["N2"].value == "01234567"
    assert output["H2"].value == 165
    assert output["H2"].number_format == "0.00"
    assert output["N2"].number_format == "@"
    assert output.column_dimensions["K"].width == 23


def test_payroll_archive_preserves_prn_and_txt_fixed_width_layout():
    parsed = parse_payroll_workbook("source.xlsm", build_payroll_workbook())
    progress = []

    archive_bytes = generate_payroll_archive(
        parsed,
        None,
        None,
        "ENERO 2026",
        include_prn=True,
        include_txt=True,
        include_letters=False,
        output_format="PDF",
        include_list=False,
        progress_callback=lambda completed, total, message: progress.append(
            (completed, total, message)
        ),
    )

    with ZipFile(BytesIO(archive_bytes)) as archive:
        prn_line = archive.read("DIRIS TEST/21031126 NOM.prn").decode("cp1252").strip()
        txt_line = archive.read("DIRIS TEST/21031126 NOM.txt").decode("cp1252").strip()

    assert len(prn_line) == 17 + 45 + 10 + 3 + 3 + 9 + 9 + 9 + len("CTR-1")
    assert prn_line.startswith("2103112687654321 ")
    assert prn_line[62:72] == "2026/01/01"
    assert len(txt_line) == 17 + 45 + 9
    assert txt_line.endswith("    12000")
    assert [step[0] for step in progress] == [0, 1, 2, 3, 4, 5]
    assert {step[1] for step in progress} == {5}
    assert progress[-1][2] == "Paquete listo"


def test_payroll_generation_requires_at_least_one_output():
    parsed = parse_payroll_workbook("source.xlsm", build_payroll_workbook())

    try:
        generate_payroll_archive(
            parsed,
            None,
            None,
            "ENERO 2026",
            include_prn=False,
            include_txt=False,
            include_letters=False,
            output_format="PDF",
            include_list=False,
        )
    except PayrollInputError as exc:
        assert "Selecciona al menos un tipo" in str(exc)
    else:
        raise AssertionError("Expected output validation to fail")


def test_payroll_preview_returns_groups_without_personal_data():
    response = TestClient(app).post(
        "/api/v1/payroll/preview",
        data={
            "period": "2026-12",
            "include_letters": "true",
            "include_list": "true",
        },
        files={
            "workbook_file": (
                "source.xlsm",
                build_payroll_workbook(),
                "application/vnd.ms-excel.sheet.macroEnabled.12",
            ),
            "letter_file": ("letter.docx", b"template", "application/octet-stream"),
            "list_file": ("list.docx", b"template", "application/octet-stream"),
        },
    )

    assert response.status_code == 200
    body = response.json()
    assert body["cantidad_cartas"] == 1
    assert body["cantidad_archivos_prn_txt"] == 2
    assert body["personas_listado"] == 1
    assert body["personas_prn_txt"] == 1
    assert body["cartas"][0]["numero_carta"] == "C/003010"
    assert "dni" not in body["cartas"][0]
    preview_text = json.dumps(body)
    assert "12345678" not in preview_text
    assert "87654321" not in preview_text
    assert "SMITH" not in preview_text
    assert "WORKER PRN" not in preview_text


def test_mct_preview_and_job_include_excel_files_in_same_zip():
    client = TestClient(app)
    mct_data = {
        "period": "2026-12",
        "include_prn": "false",
        "include_txt": "false",
        "include_letters": "false",
        "include_list": "false",
        "include_mct": "true",
    }
    files = {"workbook_file": ("source.xlsm", build_mct_workbook())}

    preview = client.post("/api/v1/payroll/preview", data=mct_data, files=files)
    assert preview.status_code == 200
    assert preview.json()["cantidad_archivos_excel_mct"] == 2
    assert preview.json()["registros_excel_mct"] == 3
    preview_text = json.dumps(preview.json())
    assert "01234567" not in preview_text
    assert "SMITH" not in preview_text

    job = client.post("/api/v1/payroll/jobs", data=mct_data, files=files)
    assert job.status_code == 202
    job_id = job.json()["id"]
    for _ in range(100):
        status = client.get(f"/api/v1/payroll/jobs/{job_id}")
        if status.json()["estado"] in {"COMPLETADO", "ERROR"}:
            break
        time.sleep(0.01)

    assert status.json()["estado"] == "COMPLETADO"
    with ZipFile(BytesIO(client.get(
        f"/api/v1/payroll/jobs/{job_id}/download"
    ).content)) as archive:
        assert archive.namelist() == [
            "DRE TEST/A261222.1010.xlsx",
            "UGEL TEST/A261222.1010.xlsx",
        ]


def test_payroll_rejects_prn_output_when_source_has_no_prn_sheet():
    response = TestClient(app).post(
        "/api/v1/payroll/preview",
        data={
            "period": "2026-12",
            "include_prn": "true",
            "include_txt": "false",
            "include_letters": "false",
            "include_list": "false",
        },
        files={"workbook_file": ("source.xlsm", build_mct_workbook())},
    )

    assert response.status_code == 422
    assert "no contiene PRN Y TXT" in response.json()["detail"]


def test_payroll_preview_rejects_invalid_period():
    response = TestClient(app).post(
        "/api/v1/payroll/preview",
        data={"period": "2026-13"},
        files={
            "workbook_file": ("source.xlsm", build_payroll_workbook()),
        },
    )

    assert response.status_code == 422
    assert "formato AAAA-MM" in response.json()["detail"]


def test_payroll_generate_returns_a_downloadable_zip():
    response = TestClient(app).post(
        "/api/v1/payroll/generate",
        data={
            "period": "2026-12",
            "include_prn": "true",
            "include_txt": "false",
            "include_letters": "false",
            "include_list": "false",
        },
        files={
            "workbook_file": ("source.xlsm", build_payroll_workbook()),
        },
    )

    assert response.status_code == 200
    assert response.headers["content-type"] == "application/zip"
    with ZipFile(BytesIO(response.content)) as archive:
        assert archive.namelist() == ["DIRIS TEST/21031126 NOM.prn"]


def test_payroll_job_reports_progress_and_downloads_archive(monkeypatch):
    reported_progress = []

    def fake_generate(*args, progress_callback=None, **kwargs):
        progress_callback(0, 3, "Preparando los archivos...")
        progress_callback(2, 3, "Empaquetando ZIP 1 de 1")
        progress_callback(3, 3, "Paquete listo")
        reported_progress.extend([0, 66, 100])
        return b"test archive"

    monkeypatch.setattr(payroll_routes, "generate_payroll_archive", fake_generate)
    client = TestClient(app)
    response = client.post(
        "/api/v1/payroll/jobs",
        data={
            "period": "2026-12",
            "include_prn": "true",
            "include_txt": "false",
            "include_letters": "false",
            "include_list": "false",
        },
        files={"workbook_file": ("source.xlsm", build_payroll_workbook())},
    )

    assert response.status_code == 202
    job_id = response.json()["id"]
    for _ in range(100):
        status = client.get(f"/api/v1/payroll/jobs/{job_id}")
        if status.json()["estado"] in {"COMPLETADO", "ERROR"}:
            break
        time.sleep(0.01)

    assert status.status_code == 200
    assert status.json()["estado"] == "COMPLETADO"
    assert status.json()["progreso"] == 100
    assert reported_progress == [0, 66, 100]

    download = client.get(f"/api/v1/payroll/jobs/{job_id}/download")
    assert download.status_code == 200
    assert download.content == b"test archive"


def test_payroll_job_exposes_generation_errors(monkeypatch):
    def fail_generation(*args, **kwargs):
        raise WordUnavailableError("Microsoft Word no está disponible.")

    monkeypatch.setattr(payroll_routes, "generate_payroll_archive", fail_generation)
    client = TestClient(app)
    response = client.post(
        "/api/v1/payroll/jobs",
        data={
            "period": "2026-12",
            "include_prn": "true",
            "include_txt": "false",
            "include_letters": "false",
            "include_list": "false",
        },
        files={"workbook_file": ("source.xlsm", build_payroll_workbook())},
    )

    assert response.status_code == 202
    job_id = response.json()["id"]
    for _ in range(100):
        status = client.get(f"/api/v1/payroll/jobs/{job_id}")
        if status.json()["estado"] in {"COMPLETADO", "ERROR"}:
            break
        time.sleep(0.01)

    assert status.status_code == 200
    assert status.json()["estado"] == "ERROR"
    assert status.json()["mensaje"] == "Microsoft Word no está disponible."
    assert client.get(f"/api/v1/payroll/jobs/{job_id}/download").status_code == 409


def test_payroll_generation_is_admin_only():
    previous_override = app.dependency_overrides[require_session]

    def analyst_session(_request: Request):
        return {"username": "reader", "role": ROLE_ANALYST}

    app.dependency_overrides[require_session] = analyst_session
    try:
        response = TestClient(app).post(
            "/api/v1/payroll/preview",
            data={"period": "2026-12"},
            files={"workbook_file": ("source.xlsm", build_payroll_workbook())},
        )
    finally:
        app.dependency_overrides[require_session] = previous_override

    assert response.status_code == 403
