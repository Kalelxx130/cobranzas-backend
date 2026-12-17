import csv
import io
import logging
import re
import re
import tempfile
import threading
import time
import uuid
import zipfile
from dataclasses import dataclass, field
from html import escape
from pathlib import Path, PurePosixPath

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import StreamingResponse
from psycopg2 import Error as PostgresError

from app.database import get_connection, open_identity_connection
from app.payroll_email import (
    EMAIL_RE,
    EMPTY_EMAIL_ARCHIVE,
    EmailInputError,
    EmailPreviewItem,
    MAX_CONTACTS_FILE_BYTES,
    MAX_RECIPIENTS_FILE_BYTES,
    build_email_preview,
    list_contact_sheets,
    parse_contact_workbook,
    parse_entity_list,
)
from app.payroll_routes import (
    PAYROLL_JOB_TTL_SECONDS,
    _owned_job,
    _payroll_jobs_lock,
    _prune_payroll_jobs,
)
from app.schemas import (
    PayrollEmailItemRead,
    PayrollEmailJobRead,
    PayrollEmailPreviewRead,
    PayrollEmailSendRequest,
    PayrollEmailTestRequest,
)
from app.security import get_session_credentials, require_admin

logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/api/v1/payroll/email",
    tags=["payroll-email"],
    dependencies=[Depends(require_admin)],
)

EMAIL_BATCH_TTL_SECONDS = PAYROLL_JOB_TTL_SECONDS
MAX_EMAIL_BATCHES = 12
MAX_ACTIVE_EMAIL_BATCHES = 1
NO_RECIPIENT_ERROR = "No se encontraron correos para esta entidad."


@dataclass
class _DeliveryTask:
    item: EmailPreviewItem
    recipients: list[str]
    cc: list[str]
    subject_template: str
    body_template: str
    include_signature: bool
    outlook_account: str | None
    mode: str
    allow_resend: bool = False


@dataclass
class _EmailBatch:
    batch_id: str
    username: str
    job_id: str
    period: str
    items: list[EmailPreviewItem]
    requires_payroll_job: bool = True
    estado: str = "LISTO_PARA_REVISION"
    progreso: int = 0
    enviados: int = 0
    borradores: int = 0
    pruebas: int = 0
    errores: int = 0
    pause_seconds: float = 1
    mensaje: str = "Revisa los destinatarios y adjuntos antes de continuar."
    resultados: list[dict[str, str]] = field(default_factory=list)
    deliveries: list[_DeliveryTask] = field(default_factory=list)
    cancel_event: threading.Event = field(default_factory=threading.Event)
    updated_at: float = field(default_factory=time.monotonic)


_email_batches: dict[str, _EmailBatch] = {}
_email_batches_lock = threading.RLock()


def _read_email_upload(
    file: UploadFile | None, limit: int, description: str
) -> tuple[str, bytes]:
    filename = Path(file.filename or "").name if file else ""
    if file is None or not filename:
        raise HTTPException(status_code=422, detail=f"Falta el archivo de {description}.")
    content = file.file.read(limit + 1)
    if len(content) > limit:
        raise HTTPException(
            status_code=413,
            detail=f"El archivo de {description} supera el límite permitido.",
        )
    return filename, content


def _prune_email_batches(now: float) -> None:
    expired = [
        batch_id
        for batch_id, batch in _email_batches.items()
        if batch.estado not in {"EN_PROCESO"}
        and now - batch.updated_at > EMAIL_BATCH_TTL_SECONDS
    ]
    for batch_id in expired:
        del _email_batches[batch_id]
    if len(_email_batches) > MAX_EMAIL_BATCHES:
        removable = sorted(
            (
                batch
                for batch in _email_batches.values()
                if batch.estado != "EN_PROCESO"
            ),
            key=lambda batch: batch.updated_at,
        )
        for batch in removable[: len(_email_batches) - MAX_EMAIL_BATCHES]:
            _email_batches.pop(batch.batch_id, None)


def _get_email_batch(batch_id: str, username: str) -> _EmailBatch:
    with _email_batches_lock:
        _prune_email_batches(time.monotonic())
        batch = _email_batches.get(batch_id)
        if batch is None or batch.username != username:
            raise HTTPException(status_code=404, detail="No se encontró el lote de envío.")
        return batch


def _batch_response(batch: _EmailBatch) -> PayrollEmailJobRead:
    return PayrollEmailJobRead(
        batch_id=batch.batch_id,
        estado=batch.estado,
        progreso=batch.progreso,
        total=len(batch.deliveries),
        enviados=batch.enviados,
        borradores=batch.borradores,
        pruebas=batch.pruebas,
        errores=batch.errores,
        mensaje=batch.mensaje,
        resultados=batch.resultados[-100:],
    )


def _email_item_response(item: EmailPreviewItem) -> PayrollEmailItemRead:
    return PayrollEmailItemRead(
        entidad=item.entity,
        entidad_key=item.entity_key,
        destinatarios=item.recipients,
        adjuntos=item.attachment_names,
        adjuntos_bytes=item.attachment_bytes,
        errores=item.errors,
        advertencias=item.warnings,
        ya_enviado=item.already_sent_at,
        incluir=item.included,
        sugerencia=item.suggestion,
    )


def _sent_history(connection, period: str) -> dict[str, str]:
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT entidad_key,
                       CASE WHEN bool_or(resultado = 'PENDIENTE')
                            THEN 'PENDIENTE' ELSE 'ENVIADO' END,
                       max(creado_en)::text
                FROM cobranzas.payroll_email_dispatch
                WHERE periodo = %s
                  AND resultado IN ('ENVIADO', 'PENDIENTE')
                GROUP BY entidad_key
                """,
                (period,),
            )
            return {
                entity_key: f"{result}|{timestamp}"
                for entity_key, result, timestamp in cursor.fetchall()
            }
    except PostgresError as exc:
        logger.exception("No se pudo consultar el historial de envíos")
        raise HTTPException(
            status_code=503,
            detail=(
                "No se pudo consultar el historial de correos. "
                "Verifica que se haya aplicado la migración 009."
            ),
        ) from exc


def _parse_address_field(value: str) -> list[str]:
    pieces = [piece.strip() for piece in re.split(r"[;,\s]+", value or "") if piece.strip()]
    addresses = []
    seen = set()
    for piece in pieces:
        if not EMAIL_RE.fullmatch(piece):
            raise HTTPException(status_code=422, detail=f"Correo no válido: {piece}")
        key = piece.lower()
        if key not in seen:
            addresses.append(piece)
            seen.add(key)
    return addresses


def _validated_recipients(values: list[str]) -> list[str]:
    recipients = []
    seen = set()
    for value in values:
        address = value.strip()
        if not EMAIL_RE.fullmatch(address):
            raise HTTPException(status_code=422, detail=f"Correo no válido: {address}")
        key = address.lower()
        if key not in seen:
            recipients.append(address)
            seen.add(key)
    if not recipients:
        raise HTTPException(status_code=422, detail="Cada entidad debe tener al menos un correo.")
    return recipients


def _render_template(
    value: str, item: EmailPreviewItem, period: str, *, html_body: bool = False
) -> str:
    month_names = (
        "",
        "ENERO",
        "FEBRERO",
        "MARZO",
        "ABRIL",
        "MAYO",
        "JUNIO",
        "JULIO",
        "AGOSTO",
        "SEPTIEMBRE",
        "OCTUBRE",
        "NOVIEMBRE",
        "DICIEMBRE",
    )
    year, month = period.split("-", 1)
    replacements = {
        "UE": escape(item.entity) if html_body else item.entity,
        "MES": month_names[int(month)],
        "ANIO": year,
    }
    return re.sub(
        r"\{(UE|MES|ANIO)\}",
        lambda match: replacements[match.group(1)],
        value,
    )


def _insert_dispatch(
    connection,
    *,
    batch: _EmailBatch,
    task: _DeliveryTask,
    mode: str,
    recipients: list[str],
    cc: list[str],
    subject: str,
    result: str,
    error: str | None = None,
) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO cobranzas.payroll_email_dispatch (
                batch_id, payroll_job_id, periodo, entidad, entidad_key,
                destinatarios, cc, asunto, adjuntos, modo, resultado,
                error, registrado_por, completado_en
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                    CASE WHEN %s IN ('ERROR', 'ENVIADO', 'BORRADOR', 'PRUEBA')
                         THEN now() ELSE NULL END)
            RETURNING id
            """,
            (
                batch.batch_id,
                batch.job_id,
                batch.period,
                task.item.entity,
                task.item.entity_key,
                recipients,
                cc,
                subject,
                task.item.attachment_names,
                mode,
                result,
                error,
                batch.username,
                result,
            ),
        )
        dispatch_id = cursor.fetchone()[0]
    connection.commit()
    return dispatch_id


def _mark_dispatch(
    connection, dispatch_id: int, result: str, error: str | None = None
) -> None:
    with connection.cursor() as cursor:
        cursor.execute(
            """
            UPDATE cobranzas.payroll_email_dispatch
            SET resultado = %s, error = %s, completado_en = now()
            WHERE id = %s
            """,
            (result, error, dispatch_id),
        )
    connection.commit()


def _reserve_send(
    connection,
    *,
    batch: _EmailBatch,
    task: _DeliveryTask,
    recipients: list[str],
    cc: list[str],
    subject: str,
) -> int:
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
            (batch.period, task.item.entity_key),
        )
        cursor.execute(
            """
            SELECT bool_or(resultado = 'PENDIENTE'),
                   bool_or(resultado = 'ENVIADO')
            FROM cobranzas.payroll_email_dispatch
            WHERE periodo = %s
              AND entidad_key = %s
              AND resultado IN ('ENVIADO', 'PENDIENTE')
            """,
            (batch.period, task.item.entity_key),
        )
        has_pending, has_sent = cursor.fetchone()
        if has_pending or (has_sent and not task.allow_resend):
            cursor.execute(
                """
                INSERT INTO cobranzas.payroll_email_dispatch (
                    batch_id, payroll_job_id, periodo, entidad, entidad_key,
                    destinatarios, cc, asunto, adjuntos, modo, resultado,
                    error, registrado_por, completado_en
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ENVIAR',
                        'ERROR', %s, %s, now())
                """,
                (
                    batch.batch_id,
                    batch.job_id,
                    batch.period,
                    task.item.entity,
                    task.item.entity_key,
                    recipients,
                    cc,
                    subject,
                    task.item.attachment_names,
                    "Envío bloqueado: existe un envío previo o pendiente.",
                    batch.username,
                ),
            )
            connection.commit()
            raise HTTPException(
                status_code=409,
                detail=f"{task.item.entity}: existe un envío previo o pendiente.",
            )
        cursor.execute(
            """
            INSERT INTO cobranzas.payroll_email_dispatch (
                batch_id, payroll_job_id, periodo, entidad, entidad_key,
                destinatarios, cc, asunto, adjuntos, modo, resultado,
                registrado_por
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'ENVIAR',
                    'PENDIENTE', %s)
            RETURNING id
            """,
            (
                batch.batch_id,
                batch.job_id,
                batch.period,
                task.item.entity,
                task.item.entity_key,
                recipients,
                cc,
                subject,
                task.item.attachment_names,
                batch.username,
            ),
        )
        dispatch_id = cursor.fetchone()[0]
    connection.commit()
    return dispatch_id


def _outlook_application():
    import pythoncom
    import win32com.client

    pythoncom.CoInitialize()
    try:
        outlook = win32com.client.Dispatch("Outlook.Application")
    except Exception:
        pythoncom.CoUninitialize()
        raise
    return pythoncom, outlook


def _select_outlook_account(outlook, requested_email: str | None):
    if not requested_email:
        return None
    accounts = outlook.Session.Accounts
    for index in range(1, accounts.Count + 1):
        account = accounts.Item(index)
        if str(getattr(account, "SmtpAddress", "")).lower() == requested_email.lower():
            return account
    raise RuntimeError(f"No se encontró la cuenta Outlook {requested_email}.")


def _attach_files(bundle: zipfile.ZipFile, item: EmailPreviewItem, directory: str) -> list[str]:
    paths = []
    used_names = set()
    for archive_path in item.attachment_paths:
        filename = PurePosixPath(archive_path).name
        safe_name = Path(filename).name
        stem = Path(safe_name).stem
        suffix = Path(safe_name).suffix
        candidate = safe_name
        index = 2
        while candidate.lower() in used_names:
            candidate = f"{stem}_{index}{suffix}"
            index += 1
        used_names.add(candidate.lower())
        target = Path(directory) / candidate
        target.write_bytes(bundle.read(archive_path))
        paths.append(str(target))
    return paths


def _append_result(batch: _EmailBatch, entity: str, status: str, message: str) -> None:
    with _email_batches_lock:
        batch.resultados.append(
            {"entidad": entity, "estado": status, "mensaje": message[:1000]}
        )
        batch.updated_at = time.monotonic()


def _set_batch_state(batch: _EmailBatch, **values) -> None:
    with _email_batches_lock:
        for key, value in values.items():
            setattr(batch, key, value)
        batch.updated_at = time.monotonic()


def _start_email_thread(batch: _EmailBatch, username: str, password: str) -> None:
    thread = threading.Thread(
        target=_run_email_batch,
        args=(batch, username, password),
        daemon=True,
        name=f"payroll-email-{batch.batch_id[:8]}",
    )
    try:
        thread.start()
    except RuntimeError as exc:
        logger.exception("No se pudo iniciar el trabajo de envío")
        _set_batch_state(
            batch,
            estado="ERROR",
            mensaje="No se pudo iniciar el proceso de correo.",
            errores=batch.errores + 1,
        )
        raise HTTPException(
            status_code=503, detail="No se pudo iniciar el proceso de correo."
        ) from exc


def _record_setup_errors(connection, batch: _EmailBatch, error: str) -> None:
    for task in batch.deliveries:
        subject = _render_template(task.subject_template, task.item, batch.period)
        try:
            _insert_dispatch(
                connection,
                batch=batch,
                task=task,
                mode=task.mode,
                recipients=task.recipients,
                cc=task.cc,
                subject=subject,
                result="ERROR",
                error=error[:2000],
            )
            _append_result(batch, task.item.entity, "ERROR", error)
        except PostgresError:
            connection.rollback()
            logger.exception("No se pudo registrar el fallo de Outlook")
            _append_result(
                batch,
                task.item.entity,
                "ERROR",
                "No se pudo iniciar Outlook ni registrar el resultado en PostgreSQL.",
            )
        with _email_batches_lock:
            batch.errores += 1


def _run_email_batch(batch: _EmailBatch, username: str, password: str) -> None:
    connection = None
    pythoncom = None
    outlook = None
    terminal_state = "COMPLETADO"
    try:
        if batch.requires_payroll_job:
            with _payroll_jobs_lock:
                _prune_payroll_jobs(time.monotonic())
                job = _owned_job(batch.job_id, batch.username)
                if job.estado != "COMPLETADO" or job.archive is None:
                    raise HTTPException(
                        status_code=409,
                        detail="El ZIP de planillas ya venció o no está listo.",
                    )
                archive = job.archive
        else:
            archive = EMPTY_EMAIL_ARCHIVE
        connection = open_identity_connection(username, password, readonly=False)
        try:
            pythoncom, outlook = _outlook_application()
        except Exception as exc:
            logger.exception("No se pudo iniciar Outlook para el envío")
            _record_setup_errors(connection, batch, f"No se pudo iniciar Outlook: {exc}")
            terminal_state = "ERROR"
            return

        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for index, task in enumerate(batch.deliveries):
                if batch.cancel_event.is_set():
                    terminal_state = "CANCELADO"
                    break
                _set_batch_state(
                    batch,
                    mensaje=f"Procesando {task.item.entity} ({index + 1}/{len(batch.deliveries)}).",
                )
                subject = _render_template(task.subject_template, task.item, batch.period)
                body = _render_template(
                    task.body_template, task.item, batch.period, html_body=True
                )
                dispatch_id = None
                try:
                    if task.mode == "ENVIAR":
                        dispatch_id = _reserve_send(
                            connection,
                            batch=batch,
                            task=task,
                            recipients=task.recipients,
                            cc=task.cc,
                            subject=subject,
                        )
                    else:
                        dispatch_id = _insert_dispatch(
                            connection,
                            batch=batch,
                            task=task,
                            mode=task.mode,
                            recipients=task.recipients,
                            cc=task.cc,
                            subject=subject,
                            result="PENDIENTE",
                        )
                    with tempfile.TemporaryDirectory(prefix="cobranzas-mail-") as directory:
                        attachment_paths = _attach_files(bundle, task.item, directory)
                        mail = outlook.CreateItem(0)
                        if task.include_signature:
                            mail.Display()
                            signature = mail.HTMLBody or ""
                        else:
                            signature = ""
                        mail.To = ";".join(task.recipients)
                        mail.CC = ";".join(task.cc)
                        mail.Subject = subject
                        mail.HTMLBody = body + signature
                        account = _select_outlook_account(outlook, task.outlook_account)
                        if account is not None:
                            mail.SendUsingAccount = account
                        for attachment_path in attachment_paths:
                            mail.Attachments.Add(attachment_path)
                        if task.mode == "BORRADOR":
                            mail.Save()
                            mail.Close(0)
                            result = "BORRADOR"
                            outcome = "Borrador guardado en Outlook."
                        else:
                            mail.Send()
                            result = "PRUEBA" if task.mode == "PRUEBA" else "ENVIADO"
                            outcome = (
                                "Correo de prueba enviado."
                                if task.mode == "PRUEBA"
                                else "Correo enviado."
                            )
                    _mark_dispatch(connection, dispatch_id, result)
                    with _email_batches_lock:
                        if result == "ENVIADO":
                            batch.enviados += 1
                        elif result == "BORRADOR":
                            batch.borradores += 1
                        elif result == "PRUEBA":
                            batch.pruebas += 1
                    _append_result(batch, task.item.entity, result, outcome)
                except HTTPException as exc:
                    connection.rollback()
                    if dispatch_id is not None:
                        _mark_dispatch(connection, dispatch_id, "ERROR", str(exc.detail)[:2000])
                    with _email_batches_lock:
                        batch.errores += 1
                    _append_result(batch, task.item.entity, "ERROR", str(exc.detail))
                except (PostgresError, OSError, zipfile.BadZipFile) as exc:
                    connection.rollback()
                    logger.exception("Falló el procesamiento del correo para %s", task.item.entity)
                    if dispatch_id is not None:
                        _mark_dispatch(connection, dispatch_id, "ERROR", str(exc)[:2000])
                    with _email_batches_lock:
                        batch.errores += 1
                    _append_result(batch, task.item.entity, "ERROR", str(exc))
                except Exception as exc:
                    connection.rollback()
                    logger.exception("Falló Outlook al procesar %s", task.item.entity)
                    if dispatch_id is not None:
                        try:
                            _mark_dispatch(connection, dispatch_id, "ERROR", str(exc)[:2000])
                        except PostgresError:
                            connection.rollback()
                            logger.exception("No se pudo actualizar la auditoría del correo")
                    with _email_batches_lock:
                        batch.errores += 1
                    _append_result(batch, task.item.entity, "ERROR", str(exc))

                with _email_batches_lock:
                    batch.progreso = int((index + 1) * 100 / len(batch.deliveries))
                if task.mode == "ENVIAR" and index + 1 < len(batch.deliveries):
                    if batch.cancel_event.wait(batch.pause_seconds):
                        terminal_state = "CANCELADO"
                        break
    except PostgresError as exc:
        logger.exception("No se pudo abrir o usar la auditoría de correos")
        terminal_state = "ERROR"
        with _email_batches_lock:
            batch.errores += 1
        _append_result(batch, "—", "ERROR", f"Base de datos no disponible: {exc}")
    except (OSError, zipfile.BadZipFile) as exc:
        logger.exception("No se pudo leer el ZIP para el envío")
        terminal_state = "ERROR"
        with _email_batches_lock:
            batch.errores += 1
        _append_result(batch, "—", "ERROR", str(exc))
    except Exception as exc:
        logger.exception("Falló el trabajo de envío de correos")
        terminal_state = "ERROR"
        with _email_batches_lock:
            batch.errores += 1
        _append_result(batch, "—", "ERROR", str(exc))
    finally:
        if connection is not None:
            connection.close()
        if pythoncom is not None:
            pythoncom.CoUninitialize()
        _set_batch_state(
            batch,
            estado=terminal_state,
            progreso=100 if terminal_state == "COMPLETADO" else batch.progreso,
            mensaje=(
                "Proceso terminado."
                if terminal_state == "COMPLETADO"
                else "Proceso cancelado."
                if terminal_state == "CANCELADO"
                else "El proceso terminó con errores."
            ),
        )


@router.post("/contact-sheets")
def contact_sheets(file: UploadFile = File(...)) -> dict[str, list[str]]:
    filename, content = _read_email_upload(
        file, MAX_CONTACTS_FILE_BYTES, "el Excel de contactos"
    )
    try:
        return {"hojas": list_contact_sheets(filename, content)}
    except EmailInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


@router.get("/outlook/accounts")
def outlook_accounts() -> dict[str, list[dict[str, str]]]:
    pythoncom = None
    try:
        pythoncom, outlook = _outlook_application()
        accounts = outlook.Session.Accounts
        result = []
        for index in range(1, accounts.Count + 1):
            account = accounts.Item(index)
            address = str(getattr(account, "SmtpAddress", "") or "").strip()
            if address:
                result.append(
                    {
                        "email": address,
                        "name": str(getattr(account, "DisplayName", "") or address),
                    }
                )
        if not result:
            raise RuntimeError("No se encontraron cuentas de correo configuradas en Outlook.")
        return {"cuentas": result}
    except Exception as exc:
        logger.exception("No se pudo consultar las cuentas de Outlook")
        raise HTTPException(
            status_code=503,
            detail=(
                "No se pudo abrir Outlook clásico con el perfil de Windows del servidor. "
                "Inicia Outlook en esa sesión y vuelve a intentarlo."
            ),
        ) from exc
    finally:
        if pythoncom is not None:
            pythoncom.CoUninitialize()


@router.get("/history.csv")
def email_history_csv(
    period: str, connection=Depends(get_connection)
) -> StreamingResponse:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise HTTPException(status_code=422, detail="El periodo debe tener formato AAAA-MM.")
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT periodo, entidad, destinatarios, cc, asunto, adjuntos,
                       modo, resultado, error, registrado_por, creado_en, completado_en
                FROM cobranzas.payroll_email_dispatch
                WHERE periodo = %s
                ORDER BY creado_en DESC
                """,
                (period,),
            )
            rows = cursor.fetchall()
    except PostgresError as exc:
        logger.exception("No se pudo exportar el historial de correos")
        raise HTTPException(
            status_code=503,
            detail=(
                "No se pudo consultar el historial de correos. "
                "Verifica que se haya aplicado la migración 009."
            ),
        ) from exc

    def safe_cell(value) -> str:
        text = "" if value is None else str(value)
        if text.startswith(("=", "+", "-", "@")):
            return "'" + text
        return text

    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(
        [
            "Periodo",
            "Entidad",
            "Destinatarios",
            "CC",
            "Asunto",
            "Adjuntos",
            "Modo",
            "Resultado",
            "Error",
            "Registrado por",
            "Creado",
            "Completado",
        ]
    )
    for row in rows:
        period_value, entity, recipients, cc, subject, attachments, *metadata = row
        writer.writerow(
            [
                safe_cell(period_value),
                safe_cell(entity),
                safe_cell("; ".join(recipients or [])),
                safe_cell("; ".join(cc or [])),
                safe_cell(subject),
                safe_cell("; ".join(attachments or [])),
                *(safe_cell(value) for value in metadata),
            ]
        )
    filename = f"historial_envios_{period}.csv"
    return StreamingResponse(
        iter([buffer.getvalue().encode("utf-8-sig")]),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _create_email_preview(
    *,
    job_id: str,
    period: str,
    archive: bytes,
    requires_payroll_job: bool,
    source: str,
    entities_file: UploadFile | None,
    contacts_file: UploadFile,
    sheet_name: str,
    attachment_types: list[str],
    no_attachments: bool,
    user: dict[str, str],
    connection,
) -> PayrollEmailPreviewRead:
    if source not in {"txt", "generados"}:
        raise HTTPException(status_code=422, detail="Origen de entidades no válido.")
    entities = None
    duplicate_count = 0
    if source == "txt":
        entities_filename, entities_content = _read_email_upload(
            entities_file, MAX_RECIPIENTS_FILE_BYTES, "el TXT de entidades"
        )
        try:
            entities, duplicate_count = parse_entity_list(
                entities_filename, entities_content
            )
        except EmailInputError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

    contacts_filename, contacts_content = _read_email_upload(
        contacts_file, MAX_CONTACTS_FILE_BYTES, "el Excel de contactos"
    )
    try:
        contact_sheets = list_contact_sheets(contacts_filename, contacts_content)
        if sheet_name not in contact_sheets:
            raise EmailInputError(f"No existe la hoja de contactos '{sheet_name}'.")
        contacts = parse_contact_workbook(contacts_content, sheet_name)
        history = _sent_history(connection, period)
        items = build_email_preview(
            archive=archive,
            entities=entities,
            contacts=contacts,
            attachment_types=attachment_types,
            no_attachments=no_attachments,
            sent_history=history,
        )
    except EmailInputError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    batch_id = str(uuid.uuid4())
    batch = _EmailBatch(
        batch_id=batch_id,
        username=user["username"],
        job_id=job_id,
        period=period,
        items=items,
        requires_payroll_job=requires_payroll_job,
    )
    with _email_batches_lock:
        _prune_email_batches(time.monotonic())
        _email_batches[batch_id] = batch
    return PayrollEmailPreviewRead(
        batch_id=batch_id,
        periodo=period,
        origen=source,
        total=len(items),
        duplicados_txt=duplicate_count,
        items=[_email_item_response(item) for item in items],
    )


@router.post("/{job_id}/preview", response_model=PayrollEmailPreviewRead)
def preview_email(
    job_id: str,
    source: str = Form("txt"),
    entities_file: UploadFile | None = File(None),
    contacts_file: UploadFile = File(...),
    sheet_name: str = Form("correo"),
    attachment_types: list[str] = Form(default=[]),
    no_attachments: bool = Form(False),
    user: dict[str, str] = Depends(require_admin),
    connection=Depends(get_connection),
) -> PayrollEmailPreviewRead:
    with _payroll_jobs_lock:
        _prune_payroll_jobs(time.monotonic())
        job = _owned_job(job_id, user["username"])
        if job.estado != "COMPLETADO" or job.archive is None:
            raise HTTPException(
                status_code=409,
                detail="El ZIP de planillas no está listo o ya venció.",
            )
        archive = job.archive
        period = job.period
    return _create_email_preview(
        job_id=job_id,
        period=period,
        archive=archive,
        requires_payroll_job=True,
        source=source,
        entities_file=entities_file,
        contacts_file=contacts_file,
        sheet_name=sheet_name,
        attachment_types=attachment_types,
        no_attachments=no_attachments,
        user=user,
        connection=connection,
    )


@router.post("/preview-no-zip", response_model=PayrollEmailPreviewRead)
def preview_email_without_zip(
    period: str = Form(...),
    entities_file: UploadFile = File(...),
    contacts_file: UploadFile = File(...),
    sheet_name: str = Form("correo"),
    attachment_types: list[str] = Form(default=[]),
    no_attachments: bool = Form(False),
    user: dict[str, str] = Depends(require_admin),
    connection=Depends(get_connection),
) -> PayrollEmailPreviewRead:
    if not re.fullmatch(r"\d{4}-(0[1-9]|1[0-2])", period):
        raise HTTPException(status_code=422, detail="El periodo debe tener formato AAAA-MM.")
    if not no_attachments:
        raise HTTPException(
            status_code=422,
            detail="Sin un ZIP solo se puede revisar un envío sin adjuntos.",
        )
    return _create_email_preview(
        job_id="SIN_ADJUNTOS",
        period=period,
        archive=EMPTY_EMAIL_ARCHIVE,
        requires_payroll_job=False,
        source="txt",
        entities_file=entities_file,
        contacts_file=contacts_file,
        sheet_name=sheet_name,
        attachment_types=attachment_types,
        no_attachments=True,
        user=user,
        connection=connection,
    )


@router.post("/{batch_id}/send", response_model=PayrollEmailJobRead)
def send_email_batch(
    batch_id: str,
    payload: PayrollEmailSendRequest,
    user: dict[str, str] = Depends(require_admin),
    credentials: tuple[str, str] = Depends(get_session_credentials),
) -> PayrollEmailJobRead:
    batch = _get_email_batch(batch_id, user["username"])
    if batch.estado != "LISTO_PARA_REVISION":
        raise HTTPException(status_code=409, detail="Este lote ya se procesó o está en curso.")
    if payload.modo == "ENVIAR" and not payload.confirmar_envio:
        raise HTTPException(
            status_code=409,
            detail="Confirma explícitamente el envío antes de continuar.",
        )
    if not payload.asunto.strip() or not payload.cuerpo_html.strip():
        raise HTTPException(status_code=422, detail="El asunto y el mensaje son obligatorios.")

    items_by_key = {item.entity_key: item for item in batch.items}
    if len(payload.entidades) != len(set(payload.entidades)):
        raise HTTPException(status_code=422, detail="No repitas entidades en el lote.")
    unknown = set(payload.entidades) - set(items_by_key)
    if unknown:
        raise HTTPException(status_code=422, detail="El lote contiene entidades no revisadas.")
    cc = _parse_address_field(payload.cc)
    selected_items = [items_by_key[key] for key in payload.entidades]
    if payload.modo == "ENVIAR" and any(item.already_sent_at for item in selected_items):
        if not payload.confirmar_reenvio:
            raise HTTPException(
                status_code=409,
                detail="Confirma el reenvío de entidades que ya fueron enviadas este periodo.",
            )

    deliveries = []
    for item in selected_items:
        non_recipient_errors = [error for error in item.errors if error != NO_RECIPIENT_ERROR]
        if non_recipient_errors:
            raise HTTPException(
                status_code=422,
                detail=f"{item.entity}: {' '.join(non_recipient_errors)}",
            )
        recipient_values = (
            payload.destinatarios[item.entity_key]
            if item.entity_key in payload.destinatarios
            else item.recipients
        )
        recipients = _validated_recipients(recipient_values)
        deliveries.append(
            _DeliveryTask(
                item=item,
                recipients=recipients,
                cc=cc,
                subject_template=payload.asunto,
                body_template=payload.cuerpo_html,
                include_signature=payload.incluir_firma,
                outlook_account=payload.cuenta_outlook,
                mode=payload.modo,
                allow_resend=payload.confirmar_reenvio,
            )
        )

    if not deliveries:
        raise HTTPException(status_code=422, detail="Selecciona al menos una entidad.")
    with _email_batches_lock:
        if batch.estado != "LISTO_PARA_REVISION":
            raise HTTPException(
                status_code=409, detail="Este lote ya se procesó o está en curso."
            )
        if sum(candidate.estado == "EN_PROCESO" for candidate in _email_batches.values()) >= MAX_ACTIVE_EMAIL_BATCHES:
            raise HTTPException(
                status_code=429,
                detail="Ya hay un proceso de correo activo. Espera a que termine.",
            )
        batch.deliveries = deliveries
        batch.estado = "EN_PROCESO"
        batch.progreso = 0
        batch.enviados = 0
        batch.borradores = 0
        batch.pruebas = 0
        batch.errores = 0
        batch.resultados = []
        batch.pause_seconds = payload.pausa_segundos
        batch.mensaje = "Iniciando Outlook y registrando el envío."
        batch.updated_at = time.monotonic()
    _start_email_thread(batch, credentials[0], credentials[1])
    return _batch_response(batch)


@router.post("/{batch_id}/test", response_model=PayrollEmailJobRead)
def send_test_email(
    batch_id: str,
    payload: PayrollEmailTestRequest,
    user: dict[str, str] = Depends(require_admin),
    credentials: tuple[str, str] = Depends(get_session_credentials),
) -> PayrollEmailJobRead:
    source_batch = _get_email_batch(batch_id, user["username"])
    if source_batch.estado != "LISTO_PARA_REVISION":
        raise HTTPException(status_code=409, detail="Este lote ya se procesó o está en curso.")
    item = next(
        (candidate for candidate in source_batch.items if candidate.entity_key == payload.entidad_key),
        None,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="La entidad no pertenece a esta revisión.")
    non_recipient_errors = [error for error in item.errors if error != NO_RECIPIENT_ERROR]
    if non_recipient_errors:
        raise HTTPException(status_code=422, detail=" ".join(non_recipient_errors))
    test_email = payload.correo_prueba.strip()
    if not EMAIL_RE.fullmatch(test_email):
        raise HTTPException(status_code=422, detail="El correo de prueba no es válido.")
    recipients = [test_email]
    if not payload.asunto.strip() or not payload.cuerpo_html.strip():
        raise HTTPException(status_code=422, detail="El asunto y el mensaje son obligatorios.")
    cc = _parse_address_field(payload.cc)
    test_item = EmailPreviewItem(
        entity=item.entity,
        entity_key=item.entity_key,
        recipients=recipients,
        attachment_paths=list(item.attachment_paths),
        attachment_names=list(item.attachment_names),
        attachment_bytes=item.attachment_bytes,
        errors=[],
        warnings=list(item.warnings),
        already_sent_at=None,
        included=True,
    )
    test_id = str(uuid.uuid4())
    batch = _EmailBatch(
        batch_id=test_id,
        username=user["username"],
        job_id=source_batch.job_id,
        period=source_batch.period,
        items=[test_item],
        requires_payroll_job=source_batch.requires_payroll_job,
        estado="EN_PROCESO",
        mensaje="Enviando correo de prueba.",
    )
    batch.deliveries = [
        _DeliveryTask(
            item=test_item,
            recipients=recipients,
            cc=cc,
            subject_template="[PRUEBA] " + payload.asunto,
            body_template=payload.cuerpo_html,
            include_signature=payload.incluir_firma,
            outlook_account=payload.cuenta_outlook,
            mode="PRUEBA",
        )
    ]
    batch.pause_seconds = 0
    with _email_batches_lock:
        if sum(candidate.estado == "EN_PROCESO" for candidate in _email_batches.values()) >= MAX_ACTIVE_EMAIL_BATCHES:
            raise HTTPException(
                status_code=429,
                detail="Ya hay un proceso de correo activo. Espera a que termine.",
            )
        _prune_email_batches(time.monotonic())
        _email_batches[test_id] = batch
    _start_email_thread(batch, credentials[0], credentials[1])
    return _batch_response(batch)


@router.get("/batches/{batch_id}", response_model=PayrollEmailJobRead)
def email_batch_status(
    batch_id: str, user: dict[str, str] = Depends(require_admin)
) -> PayrollEmailJobRead:
    return _batch_response(_get_email_batch(batch_id, user["username"]))


@router.post("/batches/{batch_id}/cancel", response_model=PayrollEmailJobRead)
def cancel_email_batch(
    batch_id: str, user: dict[str, str] = Depends(require_admin)
) -> PayrollEmailJobRead:
    batch = _get_email_batch(batch_id, user["username"])
    if batch.estado != "EN_PROCESO":
        raise HTTPException(status_code=409, detail="El lote no está en curso.")
    batch.cancel_event.set()
    _set_batch_state(batch, mensaje="Se cancelará después del correo en curso.")
    return _batch_response(batch)
