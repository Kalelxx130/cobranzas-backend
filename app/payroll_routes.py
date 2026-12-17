import logging
import re
import secrets
import threading
import time
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse

from app.payroll_generation import (
    MAX_TEMPLATE_BYTES,
    MAX_WORKBOOK_BYTES,
    PayrollInputError,
    PayrollWorkbook,
    WordUnavailableError,
    generate_payroll_archive,
    mct_archive_path,
    parse_payroll_workbook,
    period_label,
)
from app.schemas import PayrollJobRead, PayrollPreviewRead
from app.security import require_admin

logger = logging.getLogger(__name__)
PAYROLL_JOB_TTL_SECONDS = 15 * 60
MAX_ACTIVE_PAYROLL_JOBS = 2
MAX_STORED_PAYROLL_JOBS = 8


@dataclass
class _PayrollJob:
    job_id: str
    username: str
    period: str
    estado: str
    progreso: int
    mensaje: str
    updated_at: float
    archive: bytes | None = None


_payroll_jobs: dict[str, _PayrollJob] = {}
_payroll_jobs_lock = threading.RLock()

router = APIRouter(
    prefix="/api/v1/payroll",
    dependencies=[Depends(require_admin)],
)


def _read_upload(file: UploadFile, max_bytes: int, description: str) -> tuple[str, bytes]:
    filename = Path(file.filename or "").name
    if not filename:
        raise HTTPException(status_code=422, detail=f"Falta el archivo de {description}.")
    content = file.file.read(max_bytes + 1)
    if len(content) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=f"El archivo de {description} supera el límite permitido.",
        )
    return filename, content


def _read_optional_template(
    file: UploadFile | None, description: str
) -> tuple[str, bytes] | None:
    if file is None:
        return None
    filename, content = _read_upload(file, MAX_TEMPLATE_BYTES, description)
    if Path(filename).suffix.lower() not in {".doc", ".docx"}:
        raise HTTPException(
            status_code=422,
            detail=f"La plantilla de {description} debe ser .doc o .docx.",
        )
    return filename, content


def _validate_period(period: str) -> str:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise HTTPException(
            status_code=422,
            detail="El periodo debe tener formato AAAA-MM.",
        )
    return period


def _load_request(
    workbook_file: UploadFile,
    letter_file: UploadFile | None,
    list_file: UploadFile | None,
    period: str,
    include_letters: bool,
    include_list: bool,
):
    period = _validate_period(period)
    workbook_name, workbook_content = _read_upload(
        workbook_file, MAX_WORKBOOK_BYTES, "datos"
    )
    try:
        data = parse_payroll_workbook(workbook_name, workbook_content)
        letter_template = _read_optional_template(letter_file, "carta")
        list_template = _read_optional_template(list_file, "listado")
        if include_letters and letter_template is None:
            raise PayrollInputError("Selecciona la plantilla de carta.")
        if include_letters and include_list and list_template is None:
            raise PayrollInputError("Selecciona la plantilla del listado.")
        return period, data, letter_template, list_template
    except PayrollInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _preview(
    period: str,
    data: PayrollWorkbook,
    include_prn: bool,
    include_txt: bool,
    include_mct: bool,
) -> PayrollPreviewRead:
    output_types = int(include_prn) + int(include_txt)
    mct_groups = data.mct_groups if include_mct else []
    return PayrollPreviewRead(
        periodo=period,
        cantidad_cartas=len(data.letter_groups),
        cantidad_archivos_prn_txt=output_types * sum(
            len({person.identifier for person in group.people})
            for group in data.prn_groups
        ),
        cantidad_archivos_excel_mct=len(mct_groups),
        personas_listado=sum(len(group.people) for group in data.letter_groups),
        personas_prn_txt=sum(len(group.people) for group in data.prn_groups),
        registros_excel_mct=sum(len(group.rows) for group in mct_groups),
        filas_omitidas=data.skipped_rows,
        cartas=[
            {
                "unidad_ejecutora": group.unit,
                "regimen": group.regimen,
                "personas": len(group.people),
                "total": group.total,
                "numero_carta": group.letter_number,
            }
            for group in data.letter_groups
        ],
        archivos_prn_txt=[
            {
                "unidad_ejecutora": group.unit,
                "regimen": group.regimen,
                "personas": len(group.people),
                "archivos": len({person.identifier for person in group.people}),
            }
            for group in data.prn_groups
        ],
        archivos_excel_mct=[
            {
                "unidad_ejecutora": group.unit,
                "archivo": mct_archive_path(group).rsplit("/", 1)[-1],
                "registros": len(group.rows),
            }
            for group in mct_groups
        ],
        avisos=data.warnings,
    )


def _validate_outputs(
    data: PayrollWorkbook,
    include_prn: bool,
    include_txt: bool,
    include_letters: bool,
    include_mct: bool,
) -> None:
    if not (include_prn or include_txt or include_letters or include_mct):
        raise HTTPException(
            status_code=422,
            detail="Selecciona al menos un tipo de archivo para generar.",
        )
    if (include_prn or include_txt) and not data.has_prn_sheet:
        raise HTTPException(
            status_code=422,
            detail="La fuente no contiene PRN Y TXT; desmarca esas salidas para continuar.",
        )
    if include_mct and not data.mct_groups:
        raise HTTPException(
            status_code=422,
            detail="No se encontraron registros en la hoja PLANTILLA_MCT.",
        )


def _prune_payroll_jobs(now: float) -> None:
    expired = [
        job_id
        for job_id, job in _payroll_jobs.items()
        if job.estado in {"COMPLETADO", "ERROR"}
        and now - job.updated_at > PAYROLL_JOB_TTL_SECONDS
    ]
    for job_id in expired:
        del _payroll_jobs[job_id]


def _job_response(job: _PayrollJob) -> PayrollJobRead:
    return PayrollJobRead(
        id=job.job_id,
        estado=job.estado,
        progreso=job.progreso,
        mensaje=job.mensaje,
    )


def _owned_job(job_id: str, username: str) -> _PayrollJob:
    job = _payroll_jobs.get(job_id)
    if job is None or job.username != username:
        raise HTTPException(status_code=404, detail="No se encontró el trabajo de generación.")
    return job


def _run_payroll_job(
    job_id: str,
    data: PayrollWorkbook,
    letter_template: tuple[str, bytes] | None,
    list_template: tuple[str, bytes] | None,
    period: str,
    include_prn: bool,
    include_txt: bool,
    include_letters: bool,
    output_format: str,
    include_list: bool,
    abbreviate_names: bool,
    replace_bare_period: bool,
    include_mct: bool,
) -> None:
    with _payroll_jobs_lock:
        job = _payroll_jobs.get(job_id)
        if job is None:
            return
        job.estado = "EN_PROCESO"
        job.mensaje = "Preparando los archivos..."
        job.updated_at = time.monotonic()

    def update_progress(completed: int, total: int, message: str) -> None:
        with _payroll_jobs_lock:
            job = _payroll_jobs.get(job_id)
            if job is None:
                return
            job.progreso = int(completed * 100 / total) if total else 0
            job.mensaje = message
            job.updated_at = time.monotonic()

    try:
        archive = generate_payroll_archive(
            data,
            letter_template,
            list_template,
            period_label(period),
            include_prn,
            include_txt,
            include_letters,
            output_format,
            include_list,
            abbreviate_names,
            replace_bare_period,
            progress_callback=update_progress,
            include_mct=include_mct,
        )
        with _payroll_jobs_lock:
            job = _payroll_jobs.get(job_id)
            if job is not None:
                job.archive = archive
                job.estado = "COMPLETADO"
                job.progreso = 100
                job.mensaje = "Generación completa. Preparando la descarga."
                job.updated_at = time.monotonic()
    except (PayrollInputError, WordUnavailableError) as exc:
        with _payroll_jobs_lock:
            job = _payroll_jobs.get(job_id)
            if job is not None:
                job.estado = "ERROR"
                job.mensaje = str(exc)
                job.updated_at = time.monotonic()
    except Exception:
        logger.exception("No se pudo completar el trabajo de generación de planillas")
        with _payroll_jobs_lock:
            job = _payroll_jobs.get(job_id)
            if job is not None:
                job.estado = "ERROR"
                job.mensaje = (
                    "No se pudo generar el paquete de planillas. "
                    "Revisa los archivos y vuelve a intentar."
                )
                job.updated_at = time.monotonic()


@router.post("/preview", response_model=PayrollPreviewRead)
def preview_payroll(
    workbook_file: UploadFile = File(...),
    letter_file: UploadFile | None = File(default=None),
    list_file: UploadFile | None = File(default=None),
    period: str = Form(...),
    include_prn: bool = Form(True),
    include_txt: bool = Form(True),
    include_letters: bool = Form(True),
    include_list: bool = Form(True),
    include_mct: bool = Form(False),
) -> PayrollPreviewRead:
    period, data, _, _ = _load_request(
        workbook_file,
        letter_file,
        list_file,
        period,
        include_letters,
        include_list,
    )
    _validate_outputs(data, include_prn, include_txt, include_letters, include_mct)
    return _preview(period, data, include_prn, include_txt, include_mct)


@router.post("/jobs", status_code=202, response_model=PayrollJobRead)
def start_payroll_job(
    workbook_file: UploadFile = File(...),
    letter_file: UploadFile | None = File(default=None),
    list_file: UploadFile | None = File(default=None),
    period: str = Form(...),
    include_prn: bool = Form(True),
    include_txt: bool = Form(True),
    include_letters: bool = Form(True),
    output_format: str = Form("PDF"),
    include_list: bool = Form(True),
    abbreviate_names: bool = Form(True),
    replace_bare_period: bool = Form(True),
    include_mct: bool = Form(False),
    user: dict[str, str] = Depends(require_admin),
) -> PayrollJobRead:
    if output_format not in {"PDF", "WORD"}:
        raise HTTPException(status_code=422, detail="Formato de carta no válido.")

    period, data, letter_template, list_template = _load_request(
        workbook_file,
        letter_file,
        list_file,
        period,
        include_letters,
        include_list,
    )
    _validate_outputs(data, include_prn, include_txt, include_letters, include_mct)
    now = time.monotonic()
    with _payroll_jobs_lock:
        _prune_payroll_jobs(now)
        active = sum(
            job.estado in {"PENDIENTE", "EN_PROCESO"}
            for job in _payroll_jobs.values()
        )
        if active >= MAX_ACTIVE_PAYROLL_JOBS:
            raise HTTPException(
                status_code=429,
                detail="Ya hay dos generaciones en curso. Espera a que termine una.",
            )
        if len(_payroll_jobs) >= MAX_STORED_PAYROLL_JOBS:
            finished = sorted(
                (
                    job
                    for job in _payroll_jobs.values()
                    if job.estado in {"COMPLETADO", "ERROR"}
                ),
                key=lambda job: job.updated_at,
            )
            while len(_payroll_jobs) >= MAX_STORED_PAYROLL_JOBS and finished:
                del _payroll_jobs[finished.pop(0).job_id]
            if len(_payroll_jobs) >= MAX_STORED_PAYROLL_JOBS:
                raise HTTPException(
                    status_code=429,
                    detail="El servidor tiene demasiados trabajos guardados en memoria.",
                )

        job_id = secrets.token_urlsafe(24)
        job = _PayrollJob(
            job_id=job_id,
            username=user["username"],
            period=period,
            estado="PENDIENTE",
            progreso=0,
            mensaje="Trabajo en cola...",
            updated_at=now,
        )
        _payroll_jobs[job_id] = job

    worker = threading.Thread(
        target=_run_payroll_job,
        args=(
            job_id,
            data,
            letter_template,
            list_template,
            period,
            include_prn,
            include_txt,
            include_letters,
            output_format,
            include_list,
            abbreviate_names,
            replace_bare_period,
            include_mct,
        ),
        name=f"payroll-{job_id[:8]}",
        daemon=True,
    )
    try:
        worker.start()
    except RuntimeError as exc:
        with _payroll_jobs_lock:
            _payroll_jobs.pop(job_id, None)
        logger.exception("No se pudo iniciar el trabajo de generación")
        raise HTTPException(
            status_code=503,
            detail="No se pudo iniciar la generación en segundo plano.",
        ) from exc
    return _job_response(job)


@router.get("/jobs/{job_id}", response_model=PayrollJobRead)
def get_payroll_job(
    job_id: str,
    user: dict[str, str] = Depends(require_admin),
) -> PayrollJobRead:
    with _payroll_jobs_lock:
        _prune_payroll_jobs(time.monotonic())
        return _job_response(_owned_job(job_id, user["username"]))


@router.get("/jobs/{job_id}/download")
def download_payroll_job(
    job_id: str,
    user: dict[str, str] = Depends(require_admin),
) -> StreamingResponse:
    with _payroll_jobs_lock:
        _prune_payroll_jobs(time.monotonic())
        job = _owned_job(job_id, user["username"])
        if job.estado != "COMPLETADO" or job.archive is None:
            raise HTTPException(
                status_code=409,
                detail="El paquete todavía no está listo para descargar.",
            )
        archive = job.archive
        period = job.period
    return StreamingResponse(
        BytesIO(archive),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="planillas_{period}.zip"'
        },
    )


@router.post("/generate")
def generate_payroll(
    workbook_file: UploadFile = File(...),
    letter_file: UploadFile | None = File(default=None),
    list_file: UploadFile | None = File(default=None),
    period: str = Form(...),
    include_prn: bool = Form(True),
    include_txt: bool = Form(True),
    include_letters: bool = Form(True),
    output_format: str = Form("PDF"),
    include_list: bool = Form(True),
    abbreviate_names: bool = Form(True),
    replace_bare_period: bool = Form(True),
    include_mct: bool = Form(False),
) -> StreamingResponse:
    period, data, letter_template, list_template = _load_request(
        workbook_file,
        letter_file,
        list_file,
        period,
        include_letters,
        include_list,
    )
    _validate_outputs(data, include_prn, include_txt, include_letters, include_mct)
    try:
        archive = generate_payroll_archive(
            data,
            letter_template,
            list_template,
            period_label(period),
            include_prn,
            include_txt,
            include_letters,
            output_format,
            include_list,
            abbreviate_names,
            replace_bare_period,
            include_mct=include_mct,
        )
    except PayrollInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except WordUnavailableError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except Exception as exc:
        logger.exception("No se pudo generar el paquete de planillas")
        raise HTTPException(
            status_code=500,
            detail="No se pudo generar el paquete de planillas. Revisa los archivos y vuelve a intentar.",
        ) from exc

    return StreamingResponse(
        BytesIO(archive),
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="planillas_{period}.zip"'
        },
    )
