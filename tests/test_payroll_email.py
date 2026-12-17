import io
import time
import zipfile

from openpyxl import Workbook
from fastapi.testclient import TestClient

from app.payroll_email import (
    build_email_preview,
    normalize_entity,
    parse_contact_workbook,
    parse_entity_list,
)
from app.database import get_connection
from app.main import app
from app.payroll_routes import _PayrollJob, _payroll_jobs, _payroll_jobs_lock
from app.payroll_email_routes import (
    _email_batches,
    _email_batches_lock,
    _render_template,
)


def _contacts_workbook() -> bytes:
    workbook = Workbook()
    worksheet = workbook.active
    worksheet.title = "correo"
    worksheet.append(["UE", "CORREO", "Alterno"])
    worksheet.append(
        ["Entidad X", "persona@example.com", "PERSONA@example.com; alterno@example.org"]
    )
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def _archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        bundle.writestr("Entidad X/carta.pdf", b"pdf")
        bundle.writestr("Entidad X/planilla.xlsx", b"xlsx")
    return buffer.getvalue()


def test_parse_entity_list_deduplicates_names_and_counts_duplicates():
    entities, duplicates = parse_entity_list(
        "entidades.txt",
        b"\xef\xbb\xbfEntidad X\r\nentidad x\r\nEntidad Y\r\n",
    )

    assert entities == ["Entidad X", "Entidad Y"]
    assert duplicates == 1


def test_normalize_entity_matches_names_with_unbalanced_quotes():
    assert normalize_entity('Hospital "Julio Cesar Demarini Caro') == normalize_entity(
        'Hospital "Julio Cesar Demarini Caro"'
    )


def test_parse_contact_workbook_reads_and_deduplicates_addresses_across_columns():
    contacts = parse_contact_workbook(_contacts_workbook(), "correo")

    assert contacts[normalize_entity("Entidad X")]["recipients"] == [
        "persona@example.com",
        "alterno@example.org",
    ]
    assert "UE" not in contacts


def test_build_email_preview_matches_attachments_and_marks_already_sent():
    contacts = parse_contact_workbook(_contacts_workbook(), "correo")
    entity_key = normalize_entity("Entidad X")

    items = build_email_preview(
        archive=_archive(),
        entities=["Entidad X"],
        contacts=contacts,
        attachment_types=["pdf", "xlsx"],
        no_attachments=False,
        sent_history={entity_key: "2026-12-01 10:00:00+00"},
    )

    assert items[0].attachment_names == ["carta.pdf", "planilla.xlsx"]
    assert items[0].recipients == ["persona@example.com", "alterno@example.org"]
    assert items[0].already_sent_at == "2026-12-01 10:00:00+00"
    assert items[0].included is False
    assert items[0].errors == []


def test_build_email_preview_allows_confirmation_without_generated_folder_files():
    contacts = parse_contact_workbook(_contacts_workbook(), "correo")
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as bundle:
        bundle.writestr("Otra entidad/carta.pdf", b"pdf")

    items = build_email_preview(
        archive=archive.getvalue(),
        entities=["Entidad X"],
        contacts=contacts,
        attachment_types=[],
        no_attachments=True,
        sent_history={},
    )

    assert items[0].errors == []
    assert items[0].attachment_names == []
    assert items[0].included is True


def test_build_email_preview_blocks_a_pending_or_uncertain_previous_send():
    contacts = parse_contact_workbook(_contacts_workbook(), "correo")

    items = build_email_preview(
        archive=_archive(),
        entities=["Entidad X"],
        contacts=contacts,
        attachment_types=["pdf"],
        no_attachments=False,
        sent_history={normalize_entity("Entidad X"): "PENDIENTE|2026-12-01 10:00:00+00"},
    )

    assert items[0].included is False
    assert items[0].already_sent_at == "2026-12-01 10:00:00+00"
    assert "resultado incierto" in items[0].warnings[0]


def test_email_html_template_escapes_entity_names():
    from app.payroll_email import EmailPreviewItem

    item = EmailPreviewItem(
        entity="<Entidad>",
        entity_key="ENTIDAD",
        recipients=[],
        attachment_paths=[],
        attachment_names=[],
        attachment_bytes=0,
        errors=[],
        warnings=[],
        already_sent_at=None,
        included=True,
    )

    assert _render_template("<b>{UE}</b> {MES} {ANIO}", item, "2026-12", html_body=True) == (
        "<b>&lt;Entidad&gt;</b> DICIEMBRE 2026"
    )


def test_email_preview_endpoint_uses_generated_zip_and_uploaded_contacts():
    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args):
            return None

        def fetchall(self):
            return []

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

    job_id = "email-preview-test-job"
    with _payroll_jobs_lock:
        _payroll_jobs[job_id] = _PayrollJob(
            job_id=job_id,
            username="test-admin",
            period="2026-12",
            estado="COMPLETADO",
            progreso=100,
            mensaje="Completado",
            updated_at=time.monotonic(),
            archive=_archive(),
        )
    app.dependency_overrides[get_connection] = lambda: FakeConnection()
    try:
        response = TestClient(app).post(
            f"/api/v1/payroll/email/{job_id}/preview",
            data={
                "source": "txt",
                "sheet_name": "correo",
                "attachment_types": "pdf",
                "no_attachments": "false",
            },
            files={
                "entities_file": ("entidades.txt", b"Entidad X\n", "text/plain"),
                "contacts_file": (
                    "contactos.xlsx",
                    _contacts_workbook(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            },
        )
    finally:
        app.dependency_overrides.pop(get_connection, None)
        if "response" in locals() and response.status_code == 200:
            batch_id = response.json()["batch_id"]
            with _email_batches_lock:
                _email_batches.pop(batch_id, None)
        with _payroll_jobs_lock:
            _payroll_jobs.pop(job_id, None)

    assert response.status_code == 200
    result = response.json()
    assert result["total"] == 1
    assert result["items"][0]["entidad"] == "Entidad X"
    assert result["items"][0]["destinatarios"] == [
        "persona@example.com",
        "alterno@example.org",
    ]
    assert result["items"][0]["adjuntos"] == ["carta.pdf"]


def test_email_preview_without_zip_uses_selected_period_and_has_no_attachments():
    class FakeCursor:
        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def execute(self, *_args):
            return None

        def fetchall(self):
            return []

    class FakeConnection:
        def cursor(self):
            return FakeCursor()

    batch = None
    app.dependency_overrides[get_connection] = lambda: FakeConnection()
    try:
        response = TestClient(app).post(
            "/api/v1/payroll/email/preview-no-zip",
            data={
                "period": "2026-12",
                "sheet_name": "correo",
                "no_attachments": "true",
            },
            files={
                "entities_file": ("entidades.txt", b"Entidad X\n", "text/plain"),
                "contacts_file": (
                    "contactos.xlsx",
                    _contacts_workbook(),
                    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                ),
            },
        )
    finally:
        app.dependency_overrides.pop(get_connection, None)
        if "response" in locals() and response.status_code == 200:
            batch_id = response.json()["batch_id"]
            with _email_batches_lock:
                batch = _email_batches.pop(batch_id, None)

    assert response.status_code == 200
    result = response.json()
    assert result["periodo"] == "2026-12"
    assert result["items"][0]["entidad"] == "Entidad X"
    assert result["items"][0]["adjuntos"] == []
    assert batch is not None
    assert batch.job_id == "SIN_ADJUNTOS"
    assert batch.requires_payroll_job is False
