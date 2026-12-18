import json
import re
from datetime import date
from typing import Annotated, Literal
from decimal import Decimal

import psycopg2
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from psycopg2.extras import Json, RealDictCursor

from app.access_control import get_entity_scope
from app.account_statement import build_account_statement
from app.base4 import (
    CURRENT_BASE_SHEETS,
    MAX_BATCH_BYTES as BASE4_MAX_BATCH_BYTES,
    MAX_BATCH_FILES as BASE4_MAX_BATCH_FILES,
    MAX_FILE_BYTES as BASE4_MAX_FILE_BYTES,
    CurrentBase4Upload,
    Base4Issue,
    ParsedBase4,
    digest_current_base4_batch,
    parse_base4,
    parse_base4_source_row,
    parse_current_base4,
    resolve_current_base4_source,
)
from app.base4_importer import import_base4
from app.data_imports import (
    ImportConflict,
    get_or_create_entity,
    load_entity_state,
    upsert_contract,
    upsert_operation,
    upsert_worker,
)
from app.database import get_connection, get_write_connection
from app.erp_operations import (
    apply_operation_payment,
    collection_alerts,
    collection_lot_candidates,
    operation_balance,
    _previous_months,
)
from app.remesa import MAX_FILE_BYTES, ParsedRemesa, normalize, parse_remesa
from app.remesa_importer import RemesaImportConflict, import_remesa
from app.schemas import (
    Base4ImportRead,
    Base4BatchDuplicateRead,
    Base4BatchDuplicateCopyRead,
    Base4BatchFilePreviewRead,
    Base4BatchImportFileRead,
    Base4BatchImportRead,
    Base4BatchImportTotalsRead,
    Base4BatchPreviewRead,
    Base4AlertRead,
    Base4AlertsPage,
    Base4CorrectionUpdate,
    Base4PendingRead,
    Base4PreviewRead,
    Base4RecordRead,
    Base4RecordsPage,
    AccountStatementCandidateRead,
    AccountStatementCandidatesPage,
    AccountStatementRead,
    AlertApplyRequest,
    AlertRead,
    AlertReviewPeriodRead,
    AlertReviewPeriodsUpdate,
    AlertReviewRead,
    AlertReviewRequest,
    AlertReviewUpdateRead,
    ChequeCreate,
    ChequeRead,
    CollectionLotCreate,
    CollectionLotDetailRead,
    CollectionLotPreviewItem,
    CollectionLotPreviewRead,
    CollectionLotResultItem,
    CollectionLotResultsRequest,
    CollectionLotSummaryRead,
    ContractCreate,
    ContractCreateRead,
    DirectPaymentCreate,
    DirectPaymentRead,
    EntityRead,
    MonthClosingCheckRead,
    MonthClosingDifference,
    MonthClassificationOptionRead,
    MonthContractRead,
    MonthContractUpdate,
    MonthCreate,
    MonthDepositCreate,
    MonthDepositRead,
    MonthDepositUpdate,
    MonthMotiveRead,
    MonthOptionsRead,
    MonthRead,
    MonthStateRead,
    MonthSummaryRead,
    MonthSummaryUnitRead,
    MonthTrackingUpdate,
    MonthUnitRead,
    MONTH_DETAIL_OPTIONS,
    MONTH_OPERATIONAL_STATUS_OPTIONS,
    Page,
    RemesaImportRead,
    RemesaPreviewRead,
    WorkerPage,
    WorkerRead,
    WorkerDirectoryPage,
    WorkerDirectoryRead,
    WorkerDetailRead,
    WorkerRelatedContractRead,
)
from app.security import (
    ROLE_ADMIN,
    ROLE_SUPERVISOR,
    require_admin,
    require_session,
)

router = APIRouter(
    prefix="/api/v1",
    dependencies=[Depends(require_session)],
)

BASE4_CORRECTION_FIELDS = {
    "contract": 8,
    "contract_date": 9,
    "paternal_surname": 11,
    "maternal_surname": 12,
    "names": 13,
    "worker_code": 15,
    "dni": 17,
    "entity": 31,
    "installments": 32,
    "installment_amount": 33,
    "credit_total": 34,
    "condition": 37,
    "sale_type": 40,
    "saldo_pendiente": 263,
    "operation_state": 266,
}


def _read_remesa(file: UploadFile) -> tuple[bytes, ParsedRemesa]:
    content = file.file.read(MAX_FILE_BYTES + 1)
    parsed = parse_remesa(file.filename or "", content)
    return content, parsed


def _preview_response(filename: str, parsed: ParsedRemesa) -> RemesaPreviewRead:
    return RemesaPreviewRead(
        filename=filename,
        sha256=parsed.digest,
        valid=parsed.valid,
        periodo=parsed.period,
        rows_seen=parsed.rows_seen,
        rows_valid=len(parsed.rows),
        issues=[{"row": issue.row, "message": issue.message} for issue in parsed.issues],
        summary=parsed.summary,
    )


def _read_base4(file: UploadFile) -> ParsedBase4:
    content = file.file.read(BASE4_MAX_FILE_BYTES + 1)
    return parse_base4(file.filename or "", content)


def _base4_preview_response(filename: str, parsed: ParsedBase4) -> Base4PreviewRead:
    pending = {}
    for row in parsed.rows:
        if row["observations"]:
            condition = row["condition"] or "(vacío)"
            pending[condition] = pending.get(condition, 0) + 1
    return Base4PreviewRead(
        filename=filename,
        sha256=parsed.digest,
        valid=parsed.valid,
        rows_seen=parsed.rows_seen,
        rows_to_load=len(parsed.rows),
        rows_pending_review=sum(pending.values()),
        periods_per_record=60,
        observations=[
            {"row": issue.row, "message": issue.message} for issue in parsed.observations
        ],
        pending_conditions=[
            {"condicion_origen": condition, "cantidad": count}
            for condition, count in sorted(pending.items())
        ],
    )


def _read_current_base4_batch(files: list[UploadFile]) -> list[CurrentBase4Upload]:
    if len(files) != BASE4_MAX_BATCH_FILES:
        raise HTTPException(
            status_code=422,
            detail=f"Selecciona exactamente {BASE4_MAX_BATCH_FILES} bases principales.",
        )

    sources = []
    seen_managers = set()
    total_bytes = 0
    for file in files:
        filename = file.filename or ""
        source = resolve_current_base4_source(filename)
        if source is None:
            raise HTTPException(
                status_code=422,
                detail=f"No se pudo identificar un gestor único en el nombre {filename!r}.",
            )
        manager, _ = source
        if manager in seen_managers:
            raise HTTPException(
                status_code=422,
                detail=f"Seleccionaste más de un archivo para {manager}.",
            )
        seen_managers.add(manager)
        content = file.file.read(BASE4_MAX_FILE_BYTES + 1)
        total_bytes += len(content)
        if total_bytes > BASE4_MAX_BATCH_BYTES:
            raise HTTPException(
                status_code=413,
                detail="El tamaño total de las bases supera el límite de 100 MB.",
            )
        sources.append(
            CurrentBase4Upload(
                filename=filename,
                current_manager=manager,
                sheet_name=source[1],
                content=content,
            )
        )

    if seen_managers != set(CURRENT_BASE_SHEETS):
        missing = sorted(set(CURRENT_BASE_SHEETS) - seen_managers)
        raise HTTPException(
            status_code=422,
            detail=f"Faltan bases para estos gestores: {', '.join(missing)}.",
        )
    return sorted(sources, key=lambda source: source.current_manager)


def _base4_batch_preview_response(
    sources: list[CurrentBase4Upload],
) -> Base4BatchPreviewRead:
    seen: dict[tuple[str, str, str], list[Base4BatchDuplicateCopyRead]] = {}
    previews = []
    rows_seen = rows_to_load = rows_pending_review = 0
    valid = True
    for source in sources:
        parsed_source = parse_current_base4(source.filename, source.content)
        if parsed_source is None:
            raise HTTPException(
                status_code=422,
                detail=f"No se pudo identificar el gestor del archivo {source.filename!r}.",
            )
        parsed = parsed_source.parsed
        previews.append(
            Base4BatchFilePreviewRead(
                current_manager=source.current_manager,
                assigned_username=_manager_username(source.current_manager),
                sheet_name=source.sheet_name,
                preview=_base4_preview_response(source.filename, parsed),
            )
        )
        valid = valid and parsed.valid
        rows_seen += parsed.rows_seen
        rows_to_load += len(parsed.rows)
        rows_pending_review += sum(1 for row in parsed.rows if row["observations"])
        for row in parsed.rows:
            key = row["duplicate_key"]
            if key is None:
                continue
            seen.setdefault(key, []).append(
                Base4BatchDuplicateCopyRead(
                    current_manager=source.current_manager,
                    row=row["excel_row"],
                )
            )
        del parsed, parsed_source
    duplicates = [
        Base4BatchDuplicateRead(duplicate_id=index, copies=copies)
        for index, copies in enumerate(
            (copies for copies in seen.values() if len(copies) > 1),
            start=1,
        )
    ]
    return Base4BatchPreviewRead(
        sha256=digest_current_base4_batch(sources),
        valid=valid,
        files=previews,
        rows_seen=rows_seen,
        rows_to_load=rows_to_load,
        rows_pending_review=rows_pending_review,
        cross_file_duplicates=duplicates,
    )


def _manager_username(current_manager: str) -> str:
    normalized = normalize(current_manager).lower()
    if normalized == "maria jose":
        return "mariajose"
    return normalized.replace(" ", "_")


def _base4_batch_duplicate_reviews(
    preview: Base4BatchPreviewRead,
    resolutions_json: str,
) -> tuple[set[tuple[str, int]], list[dict[str, object]]]:
    try:
        resolutions = json.loads(resolutions_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(status_code=422, detail="Las resoluciones de duplicados no son válidas.") from exc
    if not isinstance(resolutions, list):
        raise HTTPException(status_code=422, detail="Las resoluciones deben ser una lista.")
    if len(resolutions) != len(preview.cross_file_duplicates):
        raise HTTPException(
            status_code=422,
            detail="Selecciona qué copia conservar para cada clave duplicada.",
        )

    groups = {item.duplicate_id: item for item in preview.cross_file_duplicates}
    seen_ids = set()
    review_rows: set[tuple[str, int]] = set()
    normalized_resolutions = []
    for resolution in resolutions:
        if not isinstance(resolution, dict):
            raise HTTPException(status_code=422, detail="Una resolución de duplicado no es válida.")
        duplicate_id = resolution.get("duplicate_id")
        manager = resolution.get("current_manager")
        row = resolution.get("row")
        if type(duplicate_id) is not int or duplicate_id not in groups or duplicate_id in seen_ids:
            raise HTTPException(status_code=422, detail="Una resolución de duplicado no es válida.")
        group = groups[duplicate_id]
        selected = next(
            (
                copy
                for copy in group.copies
                if copy.current_manager == manager and copy.row == row
            ),
            None,
        )
        if selected is None:
            raise HTTPException(status_code=422, detail="La copia seleccionada no coincide con la vista previa.")
        seen_ids.add(duplicate_id)
        for copy in group.copies:
            if copy != selected:
                review_rows.add((copy.current_manager, copy.row))
        normalized_resolutions.append(
            {
                "duplicate_id": duplicate_id,
                "keep_manager": selected.current_manager,
                "keep_row": selected.row,
            }
        )
    return review_rows, normalized_resolutions


def _entity_filter(
    entity_scope: list[int] | None,
    column: str,
) -> tuple[str, list[object]]:
    if entity_scope is None:
        return "", []
    return f"{column} = ANY(%s)", [entity_scope]


@router.get("/entities", response_model=Page[EntityRead])
def list_entities(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    search: Annotated[str | None, Query(max_length=100)] = None,
    regimen: Literal["CAS", "NOM", "SERUMS", "CAS_NOM"] | None = None,
    activo: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[EntityRead]:
    conditions = []
    parameters: list[object] = []

    scope_condition, scope_parameters = _entity_filter(entity_scope, "ue.id_ue")
    if scope_condition:
        conditions.append(scope_condition)
        parameters.extend(scope_parameters)
    if search:
        conditions.append("(ue.nombre ILIKE %s OR ue.codigo ILIKE %s)")
        search_pattern = f"%{search.strip()}%"
        parameters.extend((search_pattern, search_pattern))
    if regimen is not None:
        conditions.append("ue.regimen = %s")
        parameters.append(regimen)
    if activo is not None:
        conditions.append("ue.activo = %s")
        parameters.append(activo)

    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            "SELECT count(*) AS total FROM cobranzas.unidad_ejecutora ue"
            + where_clause,
            parameters,
        )
        total = cursor.fetchone()["total"]
        cursor.execute(
            """SELECT ue.id_ue, ue.codigo, ue.nombre, ue.tipo_personal, ue.regimen,
                      ue.ciudad, ue.activo,
                      count(DISTINCT c.id_trabajador) AS usuarios,
                      count(DISTINCT c.id_contrato) AS contratos
                 FROM cobranzas.unidad_ejecutora ue
                 LEFT JOIN cobranzas.contrato c ON c.id_ue = ue.id_ue"""
            + where_clause
            + " GROUP BY ue.id_ue"
            + " ORDER BY ue.nombre, ue.regimen NULLS LAST, ue.id_ue LIMIT %s OFFSET %s",
            parameters + [limit, offset],
        )
        items = [EntityRead.model_validate(row) for row in cursor.fetchall()]

    return Page[EntityRead](items=items, total=total, limit=limit, offset=offset)


@router.get("/workers", response_model=WorkerPage)
def list_workers(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    search: Annotated[str | None, Query(max_length=100)] = None,
    id_ue: Annotated[int | None, Query(ge=1)] = None,
    activo: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WorkerPage:
    conditions = []
    parameters: list[object] = []

    scope_condition, scope_parameters = _entity_filter(entity_scope, "c.id_ue")
    if scope_condition:
        conditions.append(scope_condition)
        parameters.extend(scope_parameters)
    if search:
        conditions.append(
            "(w.dni::text ILIKE %s OR w.apellido_paterno ILIKE %s "
            "OR w.apellido_materno ILIKE %s OR w.nombres ILIKE %s "
            "OR c.codigo_contrato ILIKE %s OR c.texto_original ILIKE %s "
            "OR ue.nombre ILIKE %s OR ue.codigo ILIKE %s)"
        )
        search_pattern = f"%{search.strip()}%"
        parameters.extend([search_pattern] * 8)
    if id_ue is not None:
        conditions.append("c.id_ue = %s")
        parameters.append(id_ue)
    if activo is not None:
        conditions.append("w.activo = %s")
        parameters.append(activo)

    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    from_clause = (
        " FROM cobranzas.trabajador w "
        "LEFT JOIN cobranzas.contrato c ON c.id_trabajador = w.id_trabajador "
        "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue "
        "LEFT JOIN cobranzas.operacion o ON o.id_contrato = c.id_contrato"
    )
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            "SELECT count(*) AS total, "
            "count(DISTINCT w.id_trabajador) AS total_trabajadores"
            + from_clause
            + where_clause,
            parameters,
        )
        counts = cursor.fetchone()
        cursor.execute(
            "SELECT w.id_trabajador, o.id_operacion, btrim(w.dni) AS dni, "
            "w.apellido_paterno, w.apellido_materno, w.nombres, "
            "c.fecha_inicio AS fecha_contrato, "
            "CASE WHEN o.requiere_revision THEN NULL ELSE o.cuotas_pagadas "
            "END AS cuotas_pagadas, "
            "CASE WHEN o.id_operacion IS NULL OR o.requiere_revision THEN NULL "
            "ELSE GREATEST(o.cuotas_total - o.cuotas_pagadas, 0) "
            "END AS cuotas_pendientes, "
            "COALESCE(o.requiere_revision, false) AS requiere_revision, "
            "COALESCE(c.regimen, ue.regimen) AS regimen, ue.nombre AS entidad, "
            "COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato, "
            "o.monto_total::text AS monto_total, o.saldo_pendiente::text AS saldo_pendiente, "
            "w.activo"
            + from_clause
            + where_clause
            + " ORDER BY w.apellido_paterno NULLS LAST, "
            "w.apellido_materno NULLS LAST, w.nombres NULLS LAST, "
            "w.id_trabajador, c.fecha_inicio DESC NULLS LAST, "
            "c.id_contrato NULLS LAST, o.id_operacion NULLS LAST LIMIT %s OFFSET %s",
            parameters + [limit, offset],
        )
        items = [WorkerRead.model_validate(row) for row in cursor.fetchall()]

    return WorkerPage(
        items=items,
        total=counts["total"],
        total_trabajadores=counts["total_trabajadores"],
        limit=limit,
        offset=offset,
    )


@router.get("/workers/people", response_model=WorkerDirectoryPage)
def list_worker_people(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    search: Annotated[str | None, Query(max_length=100)] = None,
    activo: bool | None = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> WorkerDirectoryPage:
    conditions = []
    parameters: list[object] = []
    scope_condition, scope_parameters = _entity_filter(entity_scope, "c.id_ue")
    if scope_condition:
        conditions.append(scope_condition)
        parameters.extend(scope_parameters)
    if search:
        search_pattern = f"%{search.strip()}%"
        conditions.append(
            "(w.dni::text ILIKE %s OR w.apellido_paterno ILIKE %s "
            "OR w.apellido_materno ILIKE %s OR w.nombres ILIKE %s "
            "OR c.codigo_contrato ILIKE %s OR c.texto_original ILIKE %s "
            "OR ue.nombre ILIKE %s OR ue.codigo ILIKE %s)"
        )
        parameters.extend([search_pattern] * 8)
    if activo is not None:
        conditions.append("w.activo = %s")
        parameters.append(activo)

    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    joins = (
        " FROM cobranzas.trabajador w "
        "LEFT JOIN cobranzas.contrato c ON c.id_trabajador = w.id_trabajador "
        "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue"
    )
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            "SELECT count(DISTINCT w.id_trabajador) AS total"
            + joins
            + where_clause,
            parameters,
        )
        total = cursor.fetchone()["total"]
        cursor.execute(
            """SELECT w.id_trabajador, btrim(w.dni) AS dni,
                      concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres) AS nombre,
                      count(DISTINCT c.id_ue) AS entidades,
                      count(DISTINCT c.id_contrato) AS contratos,
                      w.activo"""
            + joins
            + where_clause
            + """ GROUP BY w.id_trabajador
                ORDER BY w.apellido_paterno NULLS LAST, w.apellido_materno NULLS LAST,
                         w.nombres NULLS LAST, w.id_trabajador
                LIMIT %s OFFSET %s""",
            parameters + [limit, offset],
        )
        items = [WorkerDirectoryRead.model_validate(row) for row in cursor.fetchall()]
    return WorkerDirectoryPage(items=items, total=total, limit=limit, offset=offset)


@router.get("/workers/{id_trabajador}/details", response_model=WorkerDetailRead)
def get_worker_details(
    id_trabajador: int,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> WorkerDetailRead:
    worker_scope = (
        ""
        if entity_scope is None
        else """ AND EXISTS (
                    SELECT 1
                      FROM cobranzas.contrato c
                     WHERE c.id_trabajador = w.id_trabajador
                       AND c.id_ue = ANY(%s)
                )"""
    )
    contract_scope = "" if entity_scope is None else " AND c.id_ue = ANY(%s)"
    worker_parameters = [id_trabajador]
    contract_parameters = [id_trabajador]
    if entity_scope is not None:
        worker_parameters.append(entity_scope)
        contract_parameters.append(entity_scope)
    with connection.cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(
            """SELECT w.id_trabajador, btrim(w.dni) AS dni, w.apellido_paterno,
                      apellido_materno, nombres, activo
                 FROM cobranzas.trabajador w
                WHERE w.id_trabajador = %s
                """
            + worker_scope,
            worker_parameters,
        )
        worker = cursor.fetchone()
        if worker is None:
            raise HTTPException(status_code=404, detail="No se encontró el usuario")
        cursor.execute(
            """SELECT c.id_contrato, o.id_operacion,
                      COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato,
                      ue.nombre AS entidad, COALESCE(c.regimen, ue.regimen) AS regimen,
                      c.fecha_inicio AS fecha_contrato, o.cuotas_total,
                      CASE WHEN o.requiere_revision THEN NULL ELSE o.cuotas_pagadas END AS cuotas_pagadas,
                      CASE WHEN o.id_operacion IS NULL OR o.requiere_revision THEN NULL
                           ELSE GREATEST(o.cuotas_total - o.cuotas_pagadas, 0) END AS cuotas_pendientes,
                      COALESCE(o.requiere_revision, false) AS requiere_revision,
                      o.monto_total::text AS monto_total, o.saldo_pendiente::text AS saldo_pendiente,
                      o.estado
                 FROM cobranzas.contrato c
                 LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue
                 LEFT JOIN cobranzas.operacion o ON o.id_contrato = c.id_contrato
                WHERE c.id_trabajador = %s"""
            + contract_scope
            + """
                ORDER BY c.fecha_inicio DESC NULLS LAST, c.id_contrato""",
            contract_parameters,
        )
        contracts = [
            WorkerRelatedContractRead.model_validate(row)
            for row in cursor.fetchall()
        ]
    return WorkerDetailRead(**worker, contratos=contracts)


@router.post(
    "/contracts",
    response_model=ContractCreateRead,
    status_code=201,
    dependencies=[Depends(require_admin)],
)
def create_contract(
    data: ContractCreate,
    request: Request,
    connection=Depends(get_write_connection),
) -> ContractCreateRead:
    contract_key = normalize(data.contrato).replace(" ", "")
    entity_key = normalize(data.entidad)
    total = data.importe_cuota * data.cuotas_total
    row = {
        "dni": data.dni,
        "paternal_surname": "",
        "maternal_surname": "",
        "names": data.nombre.strip(),
        "entity": data.entidad.strip(),
        "entity_key": entity_key,
        "regimen": data.regimen,
        "contract": data.contrato.strip(),
        "contract_key": contract_key,
        "worker_code": "",
        "contract_date": data.fecha_contrato,
        "installments_total": data.cuotas_total,
        "installment_amount": data.importe_cuota,
        "credit_total": total,
        "saldo_pendiente": total,
        "operation_state": "VIGENTE",
    }
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                entity_state = load_entity_state(cursor)
                id_worker, _ = upsert_worker(cursor, row)
                id_ue = get_or_create_entity(cursor, row, entity_state)
                cursor.execute(
                    "SELECT id_contrato FROM cobranzas.contrato "
                    "WHERE id_trabajador = %s AND id_ue = %s AND codigo_contrato = %s",
                    (id_worker, id_ue, contract_key),
                )
                if cursor.fetchone():
                    raise HTTPException(
                        status_code=409,
                        detail="Ya existe ese contrato para el trabajador y la entidad",
                    )
                id_contract, _ = upsert_contract(cursor, row, id_worker, id_ue)
                id_operation, _ = upsert_operation(
                    cursor, row, id_contract, requiere_revision=False
                )
                cursor.execute(
                    """INSERT INTO cobranzas.erp_operacion_config
                           (id_operacion, tipo_venta)
                       VALUES (%s, %s)""",
                    (id_operation, data.tipo_venta),
                )
                _record_erp_audit(
                    cursor,
                    "CONTRATO_CREADO",
                    {
                        "id_contrato": id_contract,
                        "id_operacion": id_operation,
                        "dni": data.dni,
                    },
                    request.state.auth_user["username"],
                )
    except ImportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=409,
            detail="El contrato o trabajador ya existe",
        ) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="No se encontró el esquema base de contratos en PostgreSQL",
        ) from exc
    return ContractCreateRead(
        id_contrato=id_contract,
        id_operacion=id_operation,
        dni=data.dni,
        contrato=data.contrato,
        entidad=data.entidad,
        cuotas_total=data.cuotas_total,
        monto_total=total,
    )


@router.post(
    "/remittances/preview",
    response_model=RemesaPreviewRead,
    dependencies=[Depends(require_admin)],
)
def preview_remittance(file: UploadFile = File(...)) -> RemesaPreviewRead:
    _, parsed = _read_remesa(file)
    return _preview_response(file.filename or "remesa.xlsx", parsed)


@router.post(
    "/remittances/import",
    response_model=RemesaImportRead,
    dependencies=[Depends(require_admin)],
)
def import_remittance(
    request: Request,
    expected_sha256: Annotated[str, Form(min_length=64, max_length=64)],
    file: UploadFile = File(...),
    confirm: Annotated[bool, Form()] = False,
    connection=Depends(get_write_connection),
) -> RemesaImportRead:
    if not confirm:
        raise HTTPException(status_code=400, detail="Confirma la importación después de revisar la vista previa")
    _, parsed = _read_remesa(file)
    if parsed.digest != expected_sha256:
        raise HTTPException(status_code=409, detail="El archivo cambió desde la vista previa; vuelve a validarlo")
    if not parsed.valid:
        raise HTTPException(status_code=422, detail=_preview_response(file.filename or "remesa.xlsx", parsed).model_dump())

    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                result = import_remesa(cursor, parsed, file.filename or "remesa.xlsx")
                _record_erp_audit(
                    cursor,
                    "REMESA_IMPORTADA",
                    {
                        "archivo": file.filename or "remesa.xlsx",
                        "periodo": parsed.period,
                        "sha256": parsed.digest,
                    },
                    request.state.auth_user["username"],
                )
        return RemesaImportRead(**result)
    except RemesaImportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="La remesa ya fue importada") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/001_remesas.sql en PostgreSQL",
        ) from exc


@router.post("/historical/base4/preview", response_model=Base4PreviewRead)
def preview_base4(file: UploadFile = File(...)) -> Base4PreviewRead:
    parsed = _read_base4(file)
    return _base4_preview_response(file.filename or "base4.xlsm", parsed)


@router.post(
    "/historical/base4/batch-preview",
    response_model=Base4BatchPreviewRead,
    dependencies=[Depends(require_admin)],
)
def preview_current_base4_batch(
    files: list[UploadFile] = File(...),
) -> Base4BatchPreviewRead:
    sources = _read_current_base4_batch(files)
    return _base4_batch_preview_response(sources)


@router.get("/historical/base4/records", response_model=Base4RecordsPage)
def list_base4_records(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    search: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Base4RecordsPage:
    conditions = []
    parameters: list[object] = []
    scope_condition, scope_parameters = _entity_filter(entity_scope, "c.id_ue")
    if scope_condition:
        conditions.append(scope_condition)
        parameters.extend(scope_parameters)
    if search:
        conditions.append(
            "(w.dni::text ILIKE %s OR w.apellido_paterno ILIKE %s "
            "OR w.apellido_materno ILIKE %s OR w.nombres ILIKE %s "
            "OR c.codigo_contrato ILIKE %s OR ue.nombre ILIKE %s "
            "OR b4.condicion_origen ILIKE %s)"
        )
        parameters.extend([f"%{search.strip()}%"] * 7)

    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    from_clause = (
        " FROM cobranzas.base4_registro b4 "
        "LEFT JOIN cobranzas.trabajador w ON w.id_trabajador = b4.id_trabajador "
        "LEFT JOIN cobranzas.contrato c ON c.id_contrato = b4.id_contrato "
        "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue"
    )
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT count(*) AS total" + from_clause + where_clause,
                parameters,
            )
            total = cursor.fetchone()["total"]
            cursor.execute(
                "SELECT COALESCE(b4.datos_corregidos, b4.datos_origen) AS datos_origen"
                + from_clause
                + where_clause
                + " ORDER BY b4.fila_excel, b4.id_base4_registro LIMIT %s OFFSET %s",
                parameters + [limit, offset],
            )
            items = [Base4RecordRead.model_validate(row) for row in cursor.fetchall()]
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/002_base4_historico.sql en PostgreSQL",
        ) from exc

    return Base4RecordsPage(items=items, total=total, limit=limit, offset=offset)


@router.get("/historical/base4/alerts", response_model=Base4AlertsPage)
def list_base4_alerts(
    request: Request,
    connection=Depends(get_connection),
    search: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Base4AlertsPage:
    conditions = [
        "b4.estado_migracion = 'PENDIENTE_REVISION'",
        "jsonb_array_length(b4.observaciones) > 0",
    ]
    parameters: list[object] = []
    user = request.state.auth_user
    is_admin = user["role"] == ROLE_ADMIN
    if user["role"] != ROLE_ADMIN:
        conditions.append("bi.usuario_asignado = %s")
        parameters.append(user["username"])
    if search:
        conditions.append(
            "(COALESCE(w.dni::text, "
            "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>17, '') ILIKE %s "
            "OR concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres, "
            "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>11, "
            "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>12, "
            "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>13) ILIKE %s "
            "OR COALESCE(c.texto_original, c.codigo_contrato, "
            "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>8, '') ILIKE %s "
            "OR COALESCE(ue.nombre, "
            "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>31, '') ILIKE %s)"
        )
        parameters.extend([f"%{search.strip()}%"] * 4)
    where_clause = " WHERE " + " AND ".join(conditions)
    from_clause = (
        " FROM cobranzas.base4_registro b4 "
        "JOIN cobranzas.base4_importacion bi "
        "ON bi.id_base4_importacion = b4.id_base4_importacion "
        "LEFT JOIN cobranzas.trabajador w ON w.id_trabajador = b4.id_trabajador "
        "LEFT JOIN cobranzas.contrato c ON c.id_contrato = b4.id_contrato "
        "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue"
    )
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT cobranzas.can_edit_base4_review(%s) AS can_edit",
                (user["username"],),
            )
            can_edit = bool(cursor.fetchone()["can_edit"])
            cursor.execute(
                "SELECT count(*) AS total" + from_clause + where_clause,
                parameters,
            )
            total = cursor.fetchone()["total"]
            cursor.execute(
                "SELECT b4.id_base4_registro, bi.gestor_actual AS current_manager, "
                "bi.usuario_asignado AS assigned_username, bi.nombre_archivo AS filename, "
                "b4.fila_excel AS excel_row, b4.observaciones AS observations, "
                "COALESCE(b4.datos_corregidos, b4.datos_origen) AS current_source, "
                "b4.correccion_pendiente_admin AS correction_pending_admin, "
                "COALESCE(NULLIF(btrim(w.dni::text), ''), "
                "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>17, '') AS dni, "
                "COALESCE(NULLIF(concat_ws(' ', w.apellido_paterno, "
                "w.apellido_materno, w.nombres), ''), "
                "concat_ws(' ', "
                "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>11, "
                "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>12, "
                "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>13)) AS name, "
                "COALESCE(NULLIF(c.texto_original, ''), c.codigo_contrato, "
                "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>8, '') AS contract, "
                "COALESCE(ue.nombre, "
                "COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>31, '') AS entity"
                + from_clause
                + where_clause
                + " ORDER BY bi.gestor_actual, b4.fila_excel, b4.id_base4_registro "
                "LIMIT %s OFFSET %s",
                parameters + [limit, offset],
            )
            items = []
            for row in cursor.fetchall():
                source_values = row.pop("current_source")["values"]
                row["source_values"] = {
                    field: (
                        None
                        if source_values[index] is None
                        else str(source_values[index])
                    )
                    for field, index in BASE4_CORRECTION_FIELDS.items()
                }
                row["can_edit"] = can_edit
                row["can_approve"] = is_admin and row["correction_pending_admin"]
                items.append(Base4AlertRead.model_validate(row))
    except psycopg2.errors.UndefinedFunction as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/011_base4_review_permissions.sql en PostgreSQL",
        ) from exc
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn) as exc:
        raise HTTPException(
            status_code=503,
            detail=(
                "Falta aplicar migrations/011_base4_review_permissions.sql en PostgreSQL"
                if getattr(exc.diag, "table_name", None) in {
                    "base4_revision_permiso",
                    "base4_revision_historial",
                }
                else "Falta aplicar migrations/010_base4_review_alerts.sql en PostgreSQL"
            ),
        ) from exc

    return Base4AlertsPage(items=items, total=total, limit=limit, offset=offset)


@router.put(
    "/historical/base4/alerts/{id_base4_registro}/correction",
    response_model=Base4AlertRead,
)
def save_base4_alert_correction(
    id_base4_registro: int,
    data: Base4CorrectionUpdate,
    request: Request,
    connection=Depends(get_write_connection),
) -> Base4AlertRead:
    user = request.state.auth_user
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT cobranzas.save_base4_correction(%s, %s)",
                    (id_base4_registro, Json(data.changes)),
                )
                cursor.execute(
                    """SELECT b4.id_base4_registro,
                              i.gestor_actual AS current_manager,
                              i.usuario_asignado AS assigned_username,
                              i.nombre_archivo AS filename,
                              b4.fila_excel AS excel_row,
                              b4.observaciones AS observations,
                              COALESCE(b4.datos_corregidos, b4.datos_origen) AS current_source,
                              b4.correccion_pendiente_admin AS correction_pending_admin,
                              COALESCE(w.dni::text,
                                  COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>17,
                                  '') AS dni,
                              COALESCE(NULLIF(concat_ws(' ', w.apellido_paterno,
                                  w.apellido_materno, w.nombres), ''),
                                  concat_ws(' ',
                                    COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>11,
                                    COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>12,
                                    COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>13
                                  )) AS name,
                              COALESCE(NULLIF(c.texto_original, ''), c.codigo_contrato,
                                  COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>8,
                                  '') AS contract,
                              COALESCE(ue.nombre,
                                  COALESCE(b4.datos_corregidos, b4.datos_origen)->'values'->>31,
                                  '') AS entity
                         FROM cobranzas.base4_registro b4
                         JOIN cobranzas.base4_importacion i
                           ON i.id_base4_importacion = b4.id_base4_importacion
                         LEFT JOIN cobranzas.trabajador w
                           ON w.id_trabajador = b4.id_trabajador
                         LEFT JOIN cobranzas.contrato c
                           ON c.id_contrato = b4.id_contrato
                         LEFT JOIN cobranzas.unidad_ejecutora ue
                           ON ue.id_ue = c.id_ue
                        WHERE b4.id_base4_registro = %s""",
                    (id_base4_registro,),
                )
                row = cursor.fetchone()
                if row is None:
                    raise HTTPException(status_code=404, detail="No se encontró la alerta BASE4")
                row["source_values"] = {
                    field: (
                        None
                        if row["current_source"]["values"][index] is None
                        else str(row["current_source"]["values"][index])
                    )
                    for field, index in BASE4_CORRECTION_FIELDS.items()
                }
                row.pop("current_source")
                row["can_edit"] = True
                row["can_approve"] = user["role"] == ROLE_ADMIN
                return Base4AlertRead.model_validate(row)
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="No tienes permiso para corregir esta alerta BASE4") from exc
    except psycopg2.errors.NoDataFound as exc:
        raise HTTPException(status_code=409, detail="La alerta ya no está pendiente de revisión") from exc
    except psycopg2.errors.InvalidParameterValue as exc:
        raise HTTPException(status_code=422, detail=str(exc).splitlines()[0]) from exc
    except (psycopg2.errors.UndefinedFunction, psycopg2.errors.UndefinedTable) as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/011_base4_review_permissions.sql en PostgreSQL",
        ) from exc


@router.post(
    "/historical/base4/alerts/{id_base4_registro}/approve",
    dependencies=[Depends(require_admin)],
)
def approve_base4_alert_correction(
    id_base4_registro: int,
    request: Request,
    connection=Depends(get_write_connection),
) -> dict[str, str | int]:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """SELECT b4.datos_origen,
                              b4.datos_corregidos,
                              b4.observaciones,
                              b4.fila_excel,
                              b4.estado_migracion
                         FROM cobranzas.base4_registro b4
                        WHERE b4.id_base4_registro = %s
                        FOR UPDATE""",
                    (id_base4_registro,),
                )
                record = cursor.fetchone()
                if record is None:
                    raise HTTPException(status_code=404, detail="No se encontró la alerta BASE4")
                if record["estado_migracion"] != "PENDIENTE_REVISION":
                    raise HTTPException(status_code=409, detail="La alerta ya no está pendiente")
                if record["datos_corregidos"] is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Esta fila todavía no tiene una corrección propuesta",
                    )

                parsed = parse_base4_source_row(record["datos_corregidos"])
                if len(parsed.rows) != 1:
                    raise HTTPException(status_code=422, detail="No se pudo validar la fila corregida")
                row = parsed.rows[0]
                if row["observations"]:
                    raise HTTPException(
                        status_code=422,
                        detail={"observaciones": row["observations"]},
                    )

                cursor.execute(
                    """SELECT w.dni::text AS dni,
                              ue.nombre AS entity,
                              COALESCE(NULLIF(btrim(c.texto_original), ''),
                                       c.codigo_contrato) AS contract
                         FROM cobranzas.base4_registro b4
                         JOIN cobranzas.trabajador w ON w.id_trabajador = b4.id_trabajador
                         JOIN cobranzas.contrato c ON c.id_contrato = b4.id_contrato
                         JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue
                        WHERE b4.estado_migracion = 'NORMALIZADO'
                          AND b4.id_base4_registro <> %s""",
                    (id_base4_registro,),
                )
                current_keys = {
                    (
                        re.sub(r"\D", "", existing["dni"] or "").zfill(8),
                        normalize(existing["entity"]),
                        normalize(existing["contract"] or "").replace(" ", ""),
                    )
                    for existing in cursor.fetchall()
                }
                corrected_key = (
                    row["dni"],
                    row["entity_key"],
                    row["contract_key"],
                )
                if corrected_key in current_keys:
                    raise HTTPException(
                        status_code=409,
                        detail="Ya existe una fila BASE4 normalizada con esa clave; revisa el duplicado.",
                    )

                cursor.execute("SAVEPOINT base4_review_approve")
                try:
                    entity_state = load_entity_state(cursor)
                    id_worker, _ = upsert_worker(cursor, row)
                    id_ue = get_or_create_entity(cursor, row, entity_state)
                    id_contract, _ = upsert_contract(cursor, row, id_worker, id_ue)
                    id_operation, _ = upsert_operation(
                        cursor, row, id_contract, requiere_revision=True
                    )
                except ImportConflict as exc:
                    cursor.execute("ROLLBACK TO SAVEPOINT base4_review_approve")
                    cursor.execute("RELEASE SAVEPOINT base4_review_approve")
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                else:
                    cursor.execute("RELEASE SAVEPOINT base4_review_approve")

                cursor.execute(
                    """UPDATE cobranzas.base4_registro
                          SET estado_migracion = 'NORMALIZADO',
                              observaciones = '[]'::jsonb,
                              correccion_pendiente_admin = false,
                              id_trabajador = %s,
                              id_contrato = %s,
                              id_operacion = %s
                        WHERE id_base4_registro = %s""",
                    (id_worker, id_contract, id_operation, id_base4_registro),
                )
                cursor.execute(
                    """INSERT INTO cobranzas.base4_revision_historial
                           (id_base4_registro, usuario, accion, cambios)
                       VALUES (%s, %s, 'CORRECCION_APROBADA', %s)""",
                    (
                        id_base4_registro,
                        request.state.auth_user["username"],
                        Json({"observaciones_originales": record["observaciones"]}),
                    ),
                )
        return {"id_base4_registro": id_base4_registro, "estado": "NORMALIZADO"}
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/011_base4_review_permissions.sql en PostgreSQL",
        ) from exc


@router.get(
    "/reports/account-statements/contracts",
    response_model=AccountStatementCandidatesPage,
)
def list_account_statement_contracts(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    search: Annotated[str | None, Query(max_length=100)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AccountStatementCandidatesPage:
    conditions = []
    parameters: list[object] = []
    scope_condition, scope_parameters = _entity_filter(entity_scope, "c.id_ue")
    if scope_condition:
        conditions.append(scope_condition)
        parameters.extend(scope_parameters)
    if search:
        conditions.append(
            "(w.dni::text ILIKE %s OR w.apellido_paterno ILIKE %s "
            "OR w.apellido_materno ILIKE %s OR w.nombres ILIKE %s "
            "OR c.codigo_contrato ILIKE %s OR c.texto_original ILIKE %s "
            "OR ue.nombre ILIKE %s OR ue.codigo ILIKE %s)"
        )
        search_pattern = f"%{search.strip()}%"
        parameters.extend([search_pattern] * 8)

    source = (
        " FROM cobranzas.operacion o "
        "JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato "
        "JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador "
        "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue "
        "JOIN LATERAL ("
        "  SELECT b4.id_base4_registro FROM cobranzas.base4_registro b4 "
        "  WHERE b4.id_operacion = o.id_operacion "
        "    AND b4.id_contrato = c.id_contrato "
        "    AND b4.estado_migracion = 'NORMALIZADO' "
        "  ORDER BY b4.creado_en DESC, b4.id_base4_registro DESC LIMIT 1"
        ") b4 ON TRUE"
    )
    where_clause = f" WHERE {' AND '.join(conditions)}" if conditions else ""
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT count(DISTINCT o.id_operacion) AS total" + source + where_clause,
                parameters,
            )
            total = cursor.fetchone()["total"]
            cursor.execute(
                "SELECT c.id_contrato, o.id_operacion, btrim(w.dni) AS dni, "
                "concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres) AS nombre, "
                "ue.nombre AS entidad, "
                "COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato, "
                "c.fecha_inicio AS fecha_contrato, COALESCE(c.regimen, ue.regimen) AS regimen, "
                "o.cuotas_total, o.monto_total::text AS monto_total, "
                "o.requiere_revision"
                + source
                + where_clause
                + " ORDER BY w.apellido_paterno NULLS LAST, w.apellido_materno NULLS LAST, "
                "w.nombres NULLS LAST, btrim(w.dni), c.fecha_inicio DESC NULLS LAST, "
                "o.id_operacion LIMIT %s OFFSET %s",
                parameters + [limit, offset],
            )
            items = [
                AccountStatementCandidateRead.model_validate(row)
                for row in cursor.fetchall()
            ]
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/002_base4_historico.sql en PostgreSQL",
        ) from exc

    return AccountStatementCandidatesPage(
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/reports/account-statements/{id_operacion}",
    response_model=AccountStatementRead,
)
def get_account_statement(
    id_operacion: int,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> AccountStatementRead:
    scope_sql = "" if entity_scope is None else " AND c.id_ue = ANY(%s)"
    scope_params = [] if entity_scope is None else [entity_scope]
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT c.id_contrato, o.id_operacion, btrim(w.dni) AS dni, "
                "concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres) AS nombre, "
                "ue.nombre AS entidad, "
                "COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato, "
                "c.fecha_inicio AS fecha_contrato, COALESCE(c.regimen, ue.regimen) AS regimen, "
                "o.cuotas_total, o.importe_cuota::text AS importe_cuota, "
                "o.monto_total::text AS monto_total, o.requiere_revision, b4.datos_origen "
                "FROM cobranzas.operacion o "
                "JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato "
                "JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador "
                "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue "
                "JOIN LATERAL ("
                "  SELECT b4.id_base4_registro, b4.datos_origen "
                "  FROM cobranzas.base4_registro b4 "
                "  WHERE b4.id_operacion = o.id_operacion "
                "    AND b4.id_contrato = c.id_contrato "
                "    AND b4.estado_migracion = 'NORMALIZADO' "
                "  ORDER BY b4.creado_en DESC, b4.id_base4_registro DESC LIMIT 1"
                ") b4 ON TRUE "
                "WHERE o.id_operacion = %s" + scope_sql,
                [id_operacion, *scope_params],
            )
            operation = cursor.fetchone()
            if operation is None:
                raise HTTPException(
                    status_code=404,
                    detail="No se encontró un contrato importado desde BASE4 con esa operación",
                )
            cursor.execute(
                "SELECT periodo, estimado, detalle, resultado "
                "FROM cobranzas.base4_historial_periodo "
                "WHERE id_base4_registro = %s ORDER BY periodo",
                (operation["id_base4_registro"],),
            )
            history = cursor.fetchall()
    except psycopg2.errors.UndefinedTable as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/002_base4_historico.sql en PostgreSQL",
        ) from exc

    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT cobranzas.periodo_norm(periodo) AS periodo, "
                "tipo_venta AS estimado, "
                "detalle, importe AS resultado "
                "FROM cobranzas.erp_operacion_movimiento "
                "WHERE id_operacion = %s ORDER BY periodo, id_movimiento",
                (id_operacion,),
            )
            history.extend(cursor.fetchall())
    except psycopg2.errors.UndefinedFunction as exc:
        raise _period_norm_migration_error(exc) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc

    values = (operation.get("datos_origen") or {}).get("values") or []
    first_discount_date = values[41] if len(values) > 41 else None
    try:
        statement = build_account_statement(operation, history, first_discount_date)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return AccountStatementRead.model_validate(statement)


def _record_erp_audit(
    cursor,
    action: str,
    detail: dict[str, object],
    username: str | None = None,
) -> None:
    audit_detail = {**detail}
    if username:
        audit_detail["usuario"] = username
    cursor.execute(
        "INSERT INTO cobranzas.erp_auditoria (accion, detalle) VALUES (%s, %s)",
        (action, Json(audit_detail)),
    )


def _erp_migration_error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Falta aplicar migrations/003_erp_operaciones.sql en PostgreSQL",
    )


def _period_norm_migration_error(exc: Exception) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Falta aplicar migrations/004_periodo_norm.sql en PostgreSQL",
    )


def _cheque_read(row: dict) -> ChequeRead:
    withholding = (row["importe_bruto"] * row["retencion_pct"] / Decimal("100")).quantize(
        Decimal("0.01")
    )
    net = row["importe_bruto"] - withholding
    return ChequeRead(
        **row,
        importe_neto=net,
        diferencia=net - row["importe_depositado"],
    )


@router.get(
    "/collections/lots/preview",
    response_model=CollectionLotPreviewRead,
)
def preview_collection_lot(
    periodo: Annotated[str, Query(pattern=r"^\d{4}-(0[1-9]|1[0-2])$")],
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> CollectionLotPreviewRead:
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            items = collection_lot_candidates(cursor, periodo, entity_scope)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc
    return CollectionLotPreviewRead(
        periodo=periodo,
        items=[CollectionLotPreviewItem.model_validate(item) for item in items],
        cantidad=len(items),
        monto_total=sum((Decimal(str(item["monto_enviar"])) for item in items), Decimal("0")),
    )


@router.post(
    "/collections/lots",
    response_model=CollectionLotSummaryRead,
    dependencies=[Depends(require_admin)],
)
def create_collection_lot(
    data: CollectionLotCreate,
    request: Request,
    connection=Depends(get_write_connection),
) -> CollectionLotSummaryRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                items = collection_lot_candidates(cursor, data.periodo)
                if not items:
                    raise HTTPException(
                        status_code=409,
                        detail="No hay contratos de planilla habilitados para este periodo",
                    )
                cursor.execute(
                    "INSERT INTO cobranzas.erp_lote_descuento (periodo) "
                    "VALUES (%s) RETURNING id_lote, creado_en",
                    (data.periodo,),
                )
                lot = cursor.fetchone()
                for item in items:
                    cursor.execute(
                        """INSERT INTO cobranzas.erp_lote_descuento_detalle
                               (id_lote, id_operacion, periodo, tipo_venta, monto_enviado)
                           VALUES (%s, %s, %s, %s, %s)""",
                        (
                            lot["id_lote"],
                            item["id_operacion"],
                            data.periodo,
                            item["tipo_venta"],
                            item["monto_enviar"],
                        ),
                    )
                _record_erp_audit(
                    cursor,
                    "LOTE_CREADO",
                    {
                        "id_lote": lot["id_lote"],
                        "periodo": data.periodo,
                        "cantidad": len(items),
                    },
                    request.state.auth_user["username"],
                )
        return CollectionLotSummaryRead(
            id_lote=lot["id_lote"],
            periodo=data.periodo,
            estado="PENDIENTE",
            creado_en=lot["creado_en"],
            cantidad=len(items),
            monto_enviado=sum(
                (Decimal(str(item["monto_enviar"])) for item in items),
                Decimal("0"),
            ),
            monto_descontado=None,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=409,
            detail="Uno o más contratos ya están incluidos en un lote para este periodo",
        ) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.get(
    "/collections/lots",
    response_model=Page[CollectionLotSummaryRead],
)
def list_collection_lots(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[CollectionLotSummaryRead]:
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            if entity_scope is None:
                cursor.execute("SELECT count(*) AS total FROM cobranzas.erp_lote_descuento")
                total = cursor.fetchone()["total"]
                cursor.execute(
                    """SELECT l.id_lote, l.periodo, l.estado, l.creado_en,
                              count(d.id_detalle) AS cantidad,
                              COALESCE(sum(d.monto_enviado), 0) AS monto_enviado,
                              CASE WHEN l.estado = 'CONCILIADO'
                                   THEN COALESCE(sum(d.monto_descontado), 0)
                                   ELSE NULL END AS monto_descontado
                         FROM cobranzas.erp_lote_descuento l
                         LEFT JOIN cobranzas.erp_lote_descuento_detalle d
                           ON d.id_lote = l.id_lote
                        GROUP BY l.id_lote
                        ORDER BY l.creado_en DESC, l.id_lote DESC
                        LIMIT %s OFFSET %s""",
                    (limit, offset),
                )
            else:
                cursor.execute(
                    """SELECT count(DISTINCT l.id_lote) AS total
                         FROM cobranzas.erp_lote_descuento l
                         JOIN cobranzas.erp_lote_descuento_detalle d
                           ON d.id_lote = l.id_lote
                         JOIN cobranzas.operacion o ON o.id_operacion = d.id_operacion
                         JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato
                        WHERE c.id_ue = ANY(%s)""",
                    (entity_scope,),
                )
                total = cursor.fetchone()["total"]
                cursor.execute(
                    """SELECT l.id_lote, l.periodo, l.estado, l.creado_en,
                              count(d.id_detalle) AS cantidad,
                              COALESCE(sum(d.monto_enviado), 0) AS monto_enviado,
                              CASE WHEN l.estado = 'CONCILIADO'
                                   THEN COALESCE(sum(d.monto_descontado), 0)
                                   ELSE NULL END AS monto_descontado
                         FROM cobranzas.erp_lote_descuento l
                         JOIN cobranzas.erp_lote_descuento_detalle d
                           ON d.id_lote = l.id_lote
                         JOIN cobranzas.operacion o ON o.id_operacion = d.id_operacion
                         JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato
                        WHERE c.id_ue = ANY(%s)
                        GROUP BY l.id_lote
                        ORDER BY l.creado_en DESC, l.id_lote DESC
                        LIMIT %s OFFSET %s""",
                    (entity_scope, limit, offset),
                )
            items = [
                CollectionLotSummaryRead.model_validate(row)
                for row in cursor.fetchall()
            ]
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc
    return Page[CollectionLotSummaryRead](
        items=items,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/collections/lots/{id_lote}/details",
    response_model=list[CollectionLotDetailRead],
)
def list_collection_lot_details(
    id_lote: int,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> list[CollectionLotDetailRead]:
    scope_sql = "" if entity_scope is None else " AND c.id_ue = ANY(%s)"
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                "SELECT d.id_detalle, d.id_operacion, btrim(w.dni) AS dni, "
                "concat_ws(' ', w.apellido_paterno, w.apellido_materno, w.nombres) AS nombre, "
                "ue.nombre AS entidad, "
                "COALESCE(NULLIF(btrim(c.texto_original), ''), c.codigo_contrato) AS contrato, "
                "d.tipo_venta, d.monto_enviado, d.monto_descontado, d.motivo_diferencia "
                "FROM cobranzas.erp_lote_descuento_detalle d "
                "JOIN cobranzas.operacion o ON o.id_operacion = d.id_operacion "
                "JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato "
                "JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador "
                "LEFT JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = c.id_ue "
                "WHERE d.id_lote = %s" + scope_sql + " ORDER BY w.apellido_paterno NULLS LAST, "
                "w.apellido_materno NULLS LAST, w.nombres NULLS LAST, d.id_detalle",
                [id_lote] + ([] if entity_scope is None else [entity_scope]),
            )
            return [
                CollectionLotDetailRead.model_validate(
                    {
                        **row,
                        "sobre_descuento": (
                            row["monto_descontado"] is not None
                            and row["monto_descontado"] > row["monto_enviado"]
                        ),
                    }
                )
                for row in cursor.fetchall()
            ]
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.post(
    "/collections/lots/{id_lote}/results",
    response_model=CollectionLotSummaryRead,
    dependencies=[Depends(require_admin)],
)
def reconcile_collection_lot(
    id_lote: int,
    data: CollectionLotResultsRequest,
    request: Request,
    connection=Depends(get_write_connection),
) -> CollectionLotSummaryRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT id_lote, periodo, estado, creado_en "
                    "FROM cobranzas.erp_lote_descuento WHERE id_lote = %s FOR UPDATE",
                    (id_lote,),
                )
                lot = cursor.fetchone()
                if lot is None:
                    raise HTTPException(status_code=404, detail="No se encontró el lote")
                if lot["estado"] != "PENDIENTE":
                    raise HTTPException(status_code=409, detail="El lote ya fue conciliado")

                cursor.execute(
                    "SELECT id_detalle, id_operacion, tipo_venta, monto_enviado "
                    "FROM cobranzas.erp_lote_descuento_detalle "
                    "WHERE id_lote = %s ORDER BY id_detalle FOR UPDATE",
                    (id_lote,),
                )
                details = cursor.fetchall()
                submitted = {item.id_detalle: item for item in data.items}
                expected_ids = {row["id_detalle"] for row in details}
                if len(submitted) != len(data.items) or set(submitted) != expected_ids:
                    raise HTTPException(
                        status_code=422,
                        detail="Debes registrar el resultado de cada contrato del lote una sola vez",
                    )

                total_result = Decimal("0")
                for detail in details:
                    result = submitted[detail["id_detalle"]]
                    sent = Decimal(str(detail["monto_enviado"]))
                    reason = result.motivo_diferencia.strip()
                    if result.monto_descontado > sent and not reason:
                        raise HTTPException(
                            status_code=422,
                            detail=(
                                "El descuento supera el monto enviado en el detalle "
                                f"{detail['id_detalle']}; indica el motivo del sobre-descuento"
                            ),
                        )
                    if result.monto_descontado != sent and not reason:
                        raise HTTPException(
                            status_code=422,
                            detail=f"Indica el motivo de la diferencia en el detalle {detail['id_detalle']}",
                        )
                    cursor.execute(
                        "UPDATE cobranzas.erp_lote_descuento_detalle "
                        "SET monto_descontado = %s, motivo_diferencia = NULLIF(%s, '') "
                        "WHERE id_detalle = %s",
                        (
                            result.monto_descontado,
                            result.motivo_diferencia.strip(),
                            detail["id_detalle"],
                        ),
                    )
                    if result.monto_descontado > 0:
                        try:
                            apply_operation_payment(
                                cursor,
                                detail["id_operacion"],
                                result.monto_descontado,
                            )
                        except ValueError as exc:
                            raise HTTPException(status_code=409, detail=str(exc)) from exc
                        cursor.execute(
                            """INSERT INTO cobranzas.erp_operacion_movimiento
                                   (id_operacion, id_lote_detalle, periodo,
                                    tipo_venta, importe, detalle)
                               VALUES (%s, %s, %s, %s, %s, %s)""",
                            (
                                detail["id_operacion"],
                                detail["id_detalle"],
                                lot["periodo"],
                                detail["tipo_venta"],
                                result.monto_descontado,
                                result.motivo_diferencia.strip(),
                            ),
                        )
                    total_result += result.monto_descontado

                cursor.execute(
                    "UPDATE cobranzas.erp_lote_descuento "
                    "SET estado = 'CONCILIADO', conciliado_en = now() "
                    "WHERE id_lote = %s",
                    (id_lote,),
                )
                _record_erp_audit(
                    cursor,
                    "LOTE_CONCILIADO",
                    {
                        "id_lote": id_lote,
                        "periodo": lot["periodo"],
                        "monto_descontado": str(total_result),
                    },
                    request.state.auth_user["username"],
                )
                cursor.execute(
                    "SELECT count(*) AS cantidad, COALESCE(sum(monto_enviado), 0) AS monto_enviado "
                    "FROM cobranzas.erp_lote_descuento_detalle WHERE id_lote = %s",
                    (id_lote,),
                )
                totals = cursor.fetchone()
        return CollectionLotSummaryRead(
            id_lote=id_lote,
            periodo=lot["periodo"],
            estado="CONCILIADO",
            creado_en=lot["creado_en"],
            cantidad=totals["cantidad"],
            monto_enviado=totals["monto_enviado"],
            monto_descontado=total_result,
        )
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.post(
    "/collections/payments",
    response_model=DirectPaymentRead,
    dependencies=[Depends(require_admin)],
)
def register_direct_payment(
    data: DirectPaymentCreate,
    request: Request,
    connection=Depends(get_write_connection),
) -> DirectPaymentRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT id_operacion, importe_cuota, cuotas_total, cuotas_pagadas, "
                    "monto_total, saldo_pendiente, estado, requiere_revision "
                    "FROM cobranzas.operacion WHERE id_operacion = %s FOR UPDATE",
                    (data.id_operacion,),
                )
                operation = cursor.fetchone()
                if operation is None:
                    raise HTTPException(status_code=404, detail="No se encontró el contrato")
                try:
                    balance = apply_operation_payment(cursor, data.id_operacion, data.importe)
                except ValueError as exc:
                    raise HTTPException(status_code=409, detail=str(exc)) from exc
                cursor.execute(
                    """INSERT INTO cobranzas.erp_operacion_movimiento
                           (id_operacion, periodo, tipo_venta, importe, detalle)
                       VALUES (%s, %s, 'PAGO DIRECTO', %s, %s)
                       RETURNING id_movimiento""",
                    (
                        data.id_operacion,
                        data.periodo,
                        data.importe,
                        data.referencia.strip(),
                    ),
                )
                movement = cursor.fetchone()
                _record_erp_audit(
                    cursor,
                    "PAGO_DIRECTO",
                    {
                        "id_operacion": data.id_operacion,
                        "periodo": data.periodo,
                        "importe": str(data.importe),
                    },
                    request.state.auth_user["username"],
                )
        return DirectPaymentRead(
            id_movimiento=movement["id_movimiento"],
            id_operacion=data.id_operacion,
            periodo=data.periodo,
            tipo_venta="PAGO DIRECTO",
            importe=data.importe,
            saldo_pendiente=balance,
        )
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.get("/checks", response_model=Page[ChequeRead])
def list_checks(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[ChequeRead]:
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            scope_sql = ""
            scope_params: list[object] = []
            if entity_scope is not None:
                scope_sql = (
                    " WHERE EXISTS (SELECT 1 FROM cobranzas.unidad_ejecutora ue "
                    "WHERE ue.nombre = q.entidad AND ue.id_ue = ANY(%s)) "
                    "AND NOT EXISTS (SELECT 1 FROM cobranzas.unidad_ejecutora other_ue "
                    "WHERE other_ue.nombre = q.entidad "
                    "AND NOT (other_ue.id_ue = ANY(%s)))"
                )
                scope_params.extend((entity_scope, entity_scope))
            cursor.execute(
                "SELECT count(*) AS total FROM cobranzas.erp_cheque_deposito q"
                + scope_sql,
                scope_params,
            )
            total = cursor.fetchone()["total"]
            cursor.execute(
                "SELECT id_cheque, entidad, numero_cheque, importe_bruto, retencion_pct, "
                "importe_depositado, numero_operacion, creado_en "
                "FROM cobranzas.erp_cheque_deposito q"
                + scope_sql
                + " ORDER BY creado_en DESC, id_cheque DESC LIMIT %s OFFSET %s",
                scope_params + [limit, offset],
            )
            items = [_cheque_read(row) for row in cursor.fetchall()]
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc
    return Page[ChequeRead](items=items, total=total, limit=limit, offset=offset)


@router.post(
    "/checks",
    response_model=ChequeRead,
    dependencies=[Depends(require_admin)],
)
def create_check(
    data: ChequeCreate,
    request: Request,
    connection=Depends(get_write_connection),
) -> ChequeRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """INSERT INTO cobranzas.erp_cheque_deposito
                           (entidad, numero_cheque, importe_bruto, retencion_pct,
                            importe_depositado, numero_operacion)
                       VALUES (%s, %s, %s, %s, %s, %s)
                       RETURNING id_cheque, entidad, numero_cheque, importe_bruto,
                                 retencion_pct, importe_depositado, numero_operacion, creado_en""",
                    (
                        data.entidad.strip(),
                        data.numero_cheque.strip(),
                        data.importe_bruto,
                        data.retencion_pct,
                        data.importe_depositado,
                        data.numero_operacion.strip(),
                    ),
                )
                row = cursor.fetchone()
                _record_erp_audit(
                    cursor,
                    "CHEQUE_REGISTRADO",
                    {
                        "id_cheque": row["id_cheque"],
                        "numero_cheque": row["numero_cheque"],
                    },
                    request.state.auth_user["username"],
                )
        return _cheque_read(row)
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(
            status_code=409,
            detail="Ese cheque ya está registrado para esta entidad",
        ) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.get("/alerts", response_model=list[AlertRead])
def list_erp_alerts(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> list[AlertRead]:
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            items = collection_alerts(cursor, allowed_entity_ids=entity_scope)
    except psycopg2.errors.UndefinedFunction as exc:
        raise _period_norm_migration_error(exc) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc
    return [AlertRead.model_validate(item) for item in items]


@router.get("/alerts/{id_operacion}/review", response_model=AlertReviewRead)
def get_erp_alert_review(
    id_operacion: int,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> AlertReviewRead:
    current_periods = _previous_months(date.today().strftime("%Y-%m"))
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            alert = next(
                (
                    item
                    for item in collection_alerts(
                        cursor,
                        allowed_entity_ids=entity_scope,
                    )
                    if item["id_operacion"] == id_operacion
                ),
                None,
            )
            if alert is None or not alert["requiere_revision"]:
                raise HTTPException(
                    status_code=409,
                    detail="La sugerencia BASE4 ya no requiere revisión",
                )
            cursor.execute(
                """SELECT DISTINCT ON (cobranzas.periodo_norm(h.periodo))
                          cobranzas.periodo_norm(h.periodo) AS periodo,
                          h.estimado #>> '{}' AS estimado,
                          h.detalle #>> '{}' AS detalle,
                          h.resultado #>> '{}' AS resultado
                     FROM cobranzas.base4_registro b4
                     JOIN cobranzas.base4_importacion i
                       ON i.id_base4_importacion = b4.id_base4_importacion
                     JOIN cobranzas.base4_historial_periodo h
                       ON h.id_base4_registro = b4.id_base4_registro
                    WHERE b4.id_operacion = %s
                      AND b4.estado_migracion = 'NORMALIZADO'
                      AND cobranzas.periodo_norm(h.periodo) IN (%s, %s)
                      AND (
                            COALESCE(NULLIF(btrim(h.estimado #>> '{}'), ''), '') <> ''
                            OR COALESCE(NULLIF(btrim(h.resultado #>> '{}'), ''), '') <> ''
                          )
                    ORDER BY cobranzas.periodo_norm(h.periodo),
                             i.creado_en DESC, b4.id_base4_registro DESC""",
                (id_operacion, *current_periods),
            )
            periods = cursor.fetchall()
            if len(periods) != 2:
                raise HTTPException(
                    status_code=409,
                    detail="El historial BASE4 cambió; actualiza las alertas",
                )
    except psycopg2.errors.UndefinedFunction as exc:
        raise _period_norm_migration_error(exc) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc

    return AlertReviewRead(
        alerta=AlertRead.model_validate(alert),
        periodos=[AlertReviewPeriodRead.model_validate(row) for row in periods],
    )


@router.put(
    "/alerts/{id_operacion}/review/periods",
    response_model=AlertReviewUpdateRead,
    dependencies=[Depends(require_admin)],
)
def update_erp_alert_review_periods(
    id_operacion: int,
    data: AlertReviewPeriodsUpdate,
    request: Request,
    connection=Depends(get_write_connection),
) -> AlertReviewUpdateRead:
    current_periods = _previous_months(date.today().strftime("%Y-%m"))
    updates = {item.periodo: item for item in data.periodos}
    if len(updates) != len(data.periodos) or set(updates) != set(current_periods):
        raise HTTPException(
            status_code=422,
            detail="Debes enviar una corrección para cada uno de los dos periodos evaluados",
        )

    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT requiere_revision FROM cobranzas.operacion "
                    "WHERE id_operacion = %s FOR UPDATE",
                    (id_operacion,),
                )
                operation = cursor.fetchone()
                if operation is None or not operation["requiere_revision"]:
                    raise HTTPException(
                        status_code=409,
                        detail="La operación ya no requiere revisión",
                    )

                saved_periods = []
                for period in current_periods:
                    update = updates[period]
                    cursor.execute(
                        """SELECT h.id_base4_registro,
                                  h.estimado #>> '{}' AS estimado,
                                  h.detalle #>> '{}' AS detalle,
                                  h.resultado #>> '{}' AS resultado
                             FROM cobranzas.base4_registro b4
                             JOIN cobranzas.base4_importacion i
                               ON i.id_base4_importacion = b4.id_base4_importacion
                             JOIN cobranzas.base4_historial_periodo h
                               ON h.id_base4_registro = b4.id_base4_registro
                            WHERE b4.id_operacion = %s
                              AND b4.estado_migracion = 'NORMALIZADO'
                              AND cobranzas.periodo_norm(h.periodo) = %s
                            ORDER BY i.creado_en DESC, b4.id_base4_registro DESC
                            LIMIT 1
                            FOR UPDATE OF h""",
                        (id_operacion, period),
                    )
                    existing = cursor.fetchone()
                    if existing is None:
                        raise HTTPException(
                            status_code=409,
                            detail=f"No hay historial BASE4 para el periodo {period}",
                        )

                    amount = format(update.resultado, ".2f")
                    detail = update.detalle.strip()
                    cursor.execute(
                        """UPDATE cobranzas.base4_historial_periodo
                              SET resultado = to_jsonb(%s::text),
                                  detalle = to_jsonb(%s::text)
                            WHERE id_base4_registro = %s
                              AND cobranzas.periodo_norm(periodo) = %s""",
                        (amount, detail, existing["id_base4_registro"], period),
                    )
                    _record_erp_audit(
                        cursor,
                        "BASE4_RESULTADO_CORREGIDO",
                        {
                            "id_operacion": id_operacion,
                            "periodo": period,
                            "antes": {
                                "resultado": existing["resultado"],
                                "detalle": existing["detalle"],
                            },
                            "despues": {"resultado": amount, "detalle": detail},
                        },
                        request.state.auth_user["username"],
                    )
                    saved_periods.append(
                        AlertReviewPeriodRead(
                            periodo=period,
                            estimado=existing["estimado"],
                            detalle=detail,
                            resultado=amount,
                        )
                    )

                alert = next(
                    (
                        item
                        for item in collection_alerts(cursor)
                        if item["id_operacion"] == id_operacion
                        and item["requiere_revision"]
                    ),
                    None,
                )
    except psycopg2.errors.UndefinedFunction as exc:
        raise _period_norm_migration_error(exc) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc

    return AlertReviewUpdateRead(
        alerta=AlertRead.model_validate(alert) if alert else None,
        periodos=saved_periods,
    )


@router.post(
    "/alerts/{id_operacion}/review",
    response_model=AlertRead,
    dependencies=[Depends(require_admin)],
)
def confirm_erp_alert_review(
    id_operacion: int,
    data: AlertReviewRequest,
    request: Request,
    connection=Depends(get_write_connection),
) -> AlertRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT requiere_revision FROM cobranzas.operacion "
                    "WHERE id_operacion = %s FOR UPDATE",
                    (id_operacion,),
                )
                operation = cursor.fetchone()
                if operation is None or not operation["requiere_revision"]:
                    raise HTTPException(
                        status_code=409,
                        detail="La operación ya no requiere revisión",
                    )

                alert = next(
                    (
                        item
                        for item in collection_alerts(cursor)
                        if item["id_operacion"] == id_operacion
                    ),
                    None,
                )
                if alert is None or not alert["requiere_revision"]:
                    raise HTTPException(
                        status_code=409,
                        detail="La sugerencia BASE4 ya no está vigente",
                    )

                cursor.execute(
                    """INSERT INTO cobranzas.erp_operacion_config
                           (id_operacion, tipo_venta, situacion, actualizado_en)
                       VALUES (%s, %s, %s, now())
                       ON CONFLICT (id_operacion) DO UPDATE
                           SET tipo_venta = EXCLUDED.tipo_venta,
                               situacion = EXCLUDED.situacion,
                               actualizado_en = now()""",
                    (
                        id_operacion,
                        alert["tipo_venta_sugerido"],
                        alert["situacion_sugerida"],
                    ),
                )
                cursor.execute(
                    "UPDATE cobranzas.operacion SET requiere_revision = false "
                    "WHERE id_operacion = %s",
                    (id_operacion,),
                )
                if alert["situacion_sugerida"] == "SUSPENDIDO_CONVENIO":
                    cursor.execute(
                        "UPDATE cobranzas.operacion SET estado = 'SUSPENDIDA' "
                        "WHERE id_operacion = %s",
                        (id_operacion,),
                    )
                _record_erp_audit(
                    cursor,
                    "ALERTA_BASE4_REVISADA",
                    {
                        "id_operacion": id_operacion,
                        "tipo_venta": alert["tipo_venta_sugerido"],
                        "situacion": alert["situacion_sugerida"],
                        "motivo": alert["motivo"],
                        "confirmada": data.confirmar,
                    },
                    request.state.auth_user["username"],
                )
        return AlertRead.model_validate({**alert, "requiere_revision": False})
    except psycopg2.errors.UndefinedFunction as exc:
        raise _period_norm_migration_error(exc) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.post(
    "/alerts/{id_operacion}/apply",
    response_model=AlertRead,
    dependencies=[Depends(require_admin)],
)
def apply_erp_alert(
    id_operacion: int,
    data: AlertApplyRequest,
    request: Request,
    connection=Depends(get_write_connection),
) -> AlertRead:
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                alert = next(
                    (
                        item
                        for item in collection_alerts(cursor)
                        if item["id_operacion"] == id_operacion
                    ),
                    None,
                )
                if alert is None:
                    raise HTTPException(status_code=409, detail="La alerta ya no está vigente")
                if alert["requiere_revision"]:
                    raise HTTPException(
                        status_code=409,
                        detail="La sugerencia histórica BASE4 es informativa y requiere revisión manual",
                    )
                if (
                    data.tipo_venta != alert["tipo_venta_sugerido"]
                    or data.situacion != alert["situacion_sugerida"]
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="La sugerencia cambió; actualiza las alertas antes de confirmar",
                    )
                cursor.execute(
                    """INSERT INTO cobranzas.erp_operacion_config
                           (id_operacion, tipo_venta, situacion, actualizado_en)
                       VALUES (%s, %s, %s, now())
                       ON CONFLICT (id_operacion) DO UPDATE
                           SET tipo_venta = EXCLUDED.tipo_venta,
                               situacion = EXCLUDED.situacion,
                               actualizado_en = now()""",
                    (id_operacion, data.tipo_venta, data.situacion),
                )
                if data.situacion == "SUSPENDIDO_CONVENIO":
                    cursor.execute(
                        "UPDATE cobranzas.operacion SET estado = 'SUSPENDIDA' "
                        "WHERE id_operacion = %s",
                        (id_operacion,),
                    )
                _record_erp_audit(
                    cursor,
                    "ALERTA_APLICADA",
                    {
                        "id_operacion": id_operacion,
                        "tipo_venta": data.tipo_venta,
                        "situacion": data.situacion,
                        "motivo": alert["motivo"],
                    },
                    request.state.auth_user["username"],
                )
        return AlertRead.model_validate(alert)
    except psycopg2.errors.UndefinedFunction as exc:
        raise _period_norm_migration_error(exc) from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _erp_migration_error(exc) from exc


@router.post(
    "/historical/base4/import",
    response_model=Base4ImportRead,
    dependencies=[Depends(require_admin)],
)
def import_base4_file(
    request: Request,
    expected_sha256: Annotated[str, Form(min_length=64, max_length=64)],
    file: UploadFile = File(...),
    confirm: Annotated[bool, Form()] = False,
    connection=Depends(get_write_connection),
) -> Base4ImportRead:
    if not confirm:
        raise HTTPException(status_code=400, detail="Confirma la importación después de revisar la vista previa")
    parsed = _read_base4(file)
    if parsed.digest != expected_sha256:
        raise HTTPException(status_code=409, detail="El archivo cambió desde la vista previa; vuelve a validarlo")
    if not parsed.valid:
        raise HTTPException(
            status_code=422,
            detail=_base4_preview_response(file.filename or "base4.xlsm", parsed).model_dump(),
        )

    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                source = resolve_current_base4_source(file.filename or "")
                current_manager = source[0] if source else None
                result = import_base4(
                    cursor,
                    parsed,
                    file.filename or "base4.xlsm",
                    current_manager=current_manager,
                    assigned_username=(
                        _manager_username(current_manager)
                        if current_manager is not None
                        else None
                    ),
                )
                _record_erp_audit(
                    cursor,
                    "BASE4_IMPORTADA",
                    {
                        "archivo": file.filename or "base4.xlsm",
                        "sha256": parsed.digest,
                        "filas": result["filas_importadas"],
                    },
                    request.state.auth_user["username"],
                )
        return Base4ImportRead(**result)
    except ImportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="La base histórica ya fue importada") from exc
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn) as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/002_base4_historico.sql y migrations/010_base4_review_alerts.sql en PostgreSQL",
        ) from exc


@router.post(
    "/historical/base4/batch-import",
    response_model=Base4BatchImportRead,
    dependencies=[Depends(require_admin)],
)
def import_current_base4_batch(
    request: Request,
    expected_sha256: Annotated[str, Form(min_length=64, max_length=64)],
    duplicate_resolutions: Annotated[str, Form(max_length=10000)] = "[]",
    files: list[UploadFile] = File(...),
    confirm: Annotated[bool, Form()] = False,
    connection=Depends(get_write_connection),
) -> Base4BatchImportRead:
    if not confirm:
        raise HTTPException(
            status_code=400,
            detail="Confirma la importación después de revisar la vista previa.",
        )
    sources = _read_current_base4_batch(files)
    preview = _base4_batch_preview_response(sources)
    if preview.sha256 != expected_sha256:
        raise HTTPException(
            status_code=409,
            detail="Las bases cambiaron desde la vista previa; vuelve a validarlas.",
        )
    if not preview.valid:
        raise HTTPException(
            status_code=422,
            detail=preview.model_dump(),
        )
    duplicate_review_rows, resolved_duplicates = _base4_batch_duplicate_reviews(
        preview,
        duplicate_resolutions,
    )

    totals = {
        "filas_leidas": 0,
        "filas_importadas": 0,
        "filas_en_revision": 0,
        "trabajadores_nuevos": 0,
        "contratos_nuevos": 0,
        "operaciones_nuevas": 0,
        "historial_periodos": 0,
    }
    results = []
    audit_files = []
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                for source in sources:
                    parsed_source = parse_current_base4(source.filename, source.content)
                    if parsed_source is None or not parsed_source.parsed.valid:
                        raise HTTPException(
                            status_code=409,
                            detail="Una base cambió o dejó de ser válida durante la importación.",
                        )
                    parsed = parsed_source.parsed
                    rows_to_import = []
                    duplicate_observations = []
                    for row in parsed.rows:
                        if (source.current_manager, row["excel_row"]) in duplicate_review_rows:
                            row = {
                                **row,
                                "observations": [
                                    *row["observations"],
                                    "Clave DNI + unidad ejecutora + contrato repetida entre bases",
                                ],
                            }
                            duplicate_observations.append(
                                Base4Issue(
                                    row=row["excel_row"],
                                    message="Clave DNI + unidad ejecutora + contrato repetida entre bases",
                                )
                            )
                        rows_to_import.append(row)
                    if duplicate_observations:
                        parsed = ParsedBase4(
                            digest=parsed.digest,
                            rows_seen=parsed.rows_seen,
                            rows=rows_to_import,
                            observations=parsed.observations + duplicate_observations,
                        )
                    result = import_base4(
                        cursor,
                        parsed,
                        source.filename,
                        current_manager=source.current_manager,
                        assigned_username=_manager_username(source.current_manager),
                    )
                    audit_files.append(
                        {
                            "archivo": source.filename,
                            "gestor_actual": source.current_manager,
                            "sha256": parsed.digest,
                            "filas": result["filas_importadas"],
                        }
                    )
                    results.append(
                        Base4BatchImportFileRead(
                            current_manager=source.current_manager,
                            assigned_username=_manager_username(source.current_manager),
                            filename=source.filename,
                            result=Base4ImportRead(**result),
                        )
                    )
                    for field in totals:
                        totals[field] += result[field]
                    del parsed_source
                _record_erp_audit(
                    cursor,
                    "BASES_GESTOR_IMPORTADAS",
                    {
                        "archivos": audit_files,
                        "duplicados_resueltos": resolved_duplicates,
                    },
                    request.state.auth_user["username"],
                )
        return Base4BatchImportRead(
            files=results,
            totals=Base4BatchImportTotalsRead(**totals),
        )
    except ImportConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="Una o más bases ya fueron importadas") from exc
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn) as exc:
        raise HTTPException(
            status_code=503,
            detail="Falta aplicar migrations/002_base4_historico.sql y migrations/010_base4_review_alerts.sql en PostgreSQL",
        ) from exc


def _require_month_supervisor(
    user: dict[str, str] = Depends(require_session),
) -> dict[str, str]:
    if user["role"] != ROLE_SUPERVISOR:
        raise HTTPException(
            status_code=403,
            detail="Solo un supervisor puede aperturar o cerrar meses.",
        )
    return user


def _validate_month_period(period: str) -> None:
    if (
        len(period) != 6
        or not period.isdigit()
        or not 1 <= int(period[4:]) <= 12
    ):
        raise HTTPException(
            status_code=422,
            detail="El periodo debe tener formato AAAAMM, por ejemplo 202612.",
        )


def _previous_month_period(period: str) -> str:
    year = int(period[:4])
    month = int(period[4:])
    if month == 1:
        return f"{year - 1}12"
    return f"{year}{month - 1:02d}"


def _next_month_period(period: str) -> str:
    year = int(period[:4])
    month = int(period[4:])
    if month == 12:
        return f"{year + 1}01"
    return f"{year}{month + 1:02d}"


def _month_scope_sql(
    entity_scope: list[int] | None,
    column: str,
) -> tuple[str, list[object]]:
    if entity_scope is None:
        return "", []
    return f" AND {column} = ANY(%s)", [entity_scope]


def _ensure_month_exists(cursor, period: str) -> str:
    cursor.execute(
        "SELECT estado FROM cobranzas.mes_cobranza WHERE periodo = %s",
        (period,),
    )
    month = cursor.fetchone()
    if month is None:
        raise HTTPException(status_code=404, detail="No se encontró el mes de cobranza")
    return month["estado"]


def _ensure_month_open(cursor, period: str) -> None:
    if _ensure_month_exists(cursor, period) == "CERRADO":
        raise HTTPException(
            status_code=409,
            detail="El mes está cerrado y solo se puede modificar después de reabrirlo.",
        )


def _month_schema_error(exc: psycopg2.Error) -> HTTPException:
    return HTTPException(
        status_code=503,
        detail="Falta aplicar migrations/008_month_closure.sql en PostgreSQL.",
    )


def _fetch_month_units(
    cursor,
    period: str,
    entity_scope: list[int] | None,
) -> list[dict[str, object]]:
    send_scope_sql, send_scope_params = _month_scope_sql(entity_scope, "e.id_ue")
    deposit_scope_sql, deposit_scope_params = _month_scope_sql(entity_scope, "r.id_ue")
    cursor.execute(
        """WITH detail_totals AS (
               SELECT e.id_envio, e.id_ue, e.periodo,
                      count(d.id_detalle) AS contratos,
                      count(*) FILTER (
                          WHERE d.estado_trabajador = 'INCLUIDO'
                      ) AS contratos_descontados,
                      count(*) FILTER (
                          WHERE d.estado_trabajador = 'EXCLUIDO'
                      ) AS contratos_no_descontados,
                      count(*) FILTER (
                          WHERE d.estado_trabajador = 'SIN_CONFIRMAR'
                      ) AS contratos_pendientes,
                      COALESCE(sum(d.importe_enviado), 0) AS total_enviado,
                      COALESCE(sum(
                          CASE WHEN d.estado_trabajador = 'INCLUIDO'
                               THEN COALESCE(d.importe_descontado, 0)
                               ELSE 0 END
                      ), 0) AS importe_descontado
                 FROM cobranzas.envio e
                 LEFT JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
                WHERE e.periodo = %s AND e.es_vigente"""
        + send_scope_sql
        + """ GROUP BY e.id_envio, e.id_ue, e.periodo
           ), deposit_totals AS (
               SELECT r.id_ue, r.periodo,
                      count(*) FILTER (
                          WHERE r.importe_depositado IS NOT NULL
                      ) AS depositos,
                      COALESCE(sum(r.importe_recibido), 0) AS importe_recibido,
                      COALESCE(sum(r.importe_depositado), 0) AS importe_depositado,
                      COALESCE(sum(r.comision), 0) AS comision,
                      string_agg(DISTINCT r.gestion_por, ', ' ORDER BY r.gestion_por)
                          AS gestion
                 FROM cobranzas.recaudacion r
                WHERE r.periodo = %s"""
        + deposit_scope_sql
        + """ GROUP BY r.id_ue, r.periodo
           )
           SELECT ue.id_ue, ue.codigo, ue.nombre, e.id_envio, e.codigo_envio,
                  e.numero_documento, e.fecha_envio::date AS fecha_envio,
                  COALESCE(s.estado_recepcion, 'PENDIENTE') AS estado_recepcion,
                  s.fecha_recepcion::date AS fecha_recepcion,
                  COALESCE(s.estado_procesamiento, 'PENDIENTE') AS estado_procesamiento,
                  s.fecha_cobranza,
                  d.contratos, d.contratos_descontados,
                  d.contratos_no_descontados, d.contratos_pendientes,
                  d.total_enviado, d.importe_descontado,
                  COALESCE(r.importe_recibido, 0) AS importe_recibido,
                  COALESCE(r.importe_depositado, 0) AS importe_depositado,
                  COALESCE(r.depositos, 0) AS depositos,
                  COALESCE(r.comision, 0) AS comision,
                  r.gestion,
                  rep.id_representante AS representante_id,
                  rep.nombre AS representante,
                  rep.comision_pactada
             FROM detail_totals d
             JOIN cobranzas.envio e ON e.id_envio = d.id_envio
             JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = e.id_ue
             LEFT JOIN cobranzas.seguimiento s ON s.id_envio = e.id_envio
             LEFT JOIN deposit_totals r
                    ON r.id_ue = e.id_ue AND r.periodo = e.periodo
             LEFT JOIN LATERAL (
                 SELECT r_ue.id_representante, r_data.nombre,
                        r_ue.comision_pactada
                   FROM cobranzas.representante_ue r_ue
                   JOIN cobranzas.representante r_data
                     ON r_data.id_representante = r_ue.id_representante
                  WHERE r_ue.id_ue = e.id_ue AND r_ue.hasta IS NULL
                  ORDER BY r_ue.desde DESC
                  LIMIT 1
             ) rep ON TRUE
            ORDER BY ue.nombre, ue.codigo, ue.id_ue""",
        [period, *send_scope_params, period, *deposit_scope_params],
    )
    return cursor.fetchall()


def _month_unit_stage(row: dict[str, object]) -> tuple[str, str]:
    if row["fecha_envio"] is None:
        return "Por presentar", "Registrar presentación"
    if row["estado_recepcion"] != "CONFIRMADA":
        return "Presentada", "Confirmar recepción"
    if row["estado_procesamiento"] == "PENDIENTE":
        return "Recibida", "Registrar respuesta"
    if (
        row["importe_descontado"] > 0
        and row["depositos"] == 0
    ):
        return "Con respuesta", "Registrar depósito"
    if row["depositos"] > 0:
        return "Depositada", "Revisar diferencia del depósito"
    return "Con respuesta", "Completo"


@router.get("/months", response_model=list[MonthRead])
def list_months(
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> list[MonthRead]:
    if entity_scope == []:
        return []
    deposit_scope_sql, deposit_scope_params = _month_scope_sql(entity_scope, "r.id_ue")
    send_scope_sql, send_scope_params = _month_scope_sql(entity_scope, "e.id_ue")
    visible_scope_sql = ""
    visible_scope_params: list[object] = []
    if entity_scope is not None:
        visible_scope_sql = (
            " AND EXISTS (SELECT 1 FROM cobranzas.envio scope_envio "
            "WHERE scope_envio.periodo = m.periodo AND scope_envio.es_vigente "
            "AND scope_envio.id_ue = ANY(%s))"
        )
        visible_scope_params = [entity_scope]
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            cursor.execute(
                """SELECT m.periodo, m.estado,
                          count(DISTINCT e.id_ue) AS unidades,
                          count(DISTINCT d.id_detalle) AS contratos,
                          COALESCE(sum(d.importe_enviado), 0) AS total_enviado,
                          COALESCE(sum(
                              CASE WHEN d.estado_trabajador = 'INCLUIDO'
                                   THEN COALESCE(d.importe_descontado, 0)
                                   ELSE 0 END
                          ), 0) AS total_descontado,
                          COALESCE((
                              SELECT sum(r.importe_depositado)
                                FROM cobranzas.recaudacion r
                               WHERE r.periodo = m.periodo"""
                + deposit_scope_sql
                + """), 0) AS total_depositado
                     FROM cobranzas.mes_cobranza m
                     LEFT JOIN cobranzas.envio e
                       ON e.periodo = m.periodo AND e.es_vigente"""
                + send_scope_sql
                + """ LEFT JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
                    WHERE true"""
                + visible_scope_sql
                + """ GROUP BY m.periodo, m.estado
                    ORDER BY m.periodo DESC""",
                [
                    *deposit_scope_params,
                    *send_scope_params,
                    *visible_scope_params,
                ],
            )
            return [MonthRead.model_validate(row) for row in cursor.fetchall()]
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.post(
    "/months",
    response_model=MonthRead,
    status_code=201,
    dependencies=[Depends(_require_month_supervisor)],
)
def open_month(
    data: MonthCreate,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> MonthRead:
    scope_sql, scope_params = _month_scope_sql(entity_scope, "ue.id_ue")
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    "SELECT estado FROM cobranzas.mes_cobranza WHERE periodo = %s",
                    (data.periodo,),
                )
                if cursor.fetchone() is not None:
                    raise HTTPException(
                        status_code=409,
                        detail="Ese mes ya está aperturado o tiene envíos registrados.",
                    )

                cursor.execute(
                    """SELECT ue.id_ue, ue.regimen,
                              c.id_contrato, o.id_operacion,
                              btrim(w.dni) AS dni,
                              concat_ws(' ', w.apellido_paterno,
                                        w.apellido_materno, w.nombres) AS nombre,
                              COALESCE(NULLIF(btrim(c.texto_original), ''),
                                       c.codigo_contrato) AS codigo_contrato,
                              o.importe_cuota
                         FROM cobranzas.unidad_ejecutora ue
                         JOIN cobranzas.contrato c ON c.id_ue = ue.id_ue
                         JOIN cobranzas.trabajador w
                           ON w.id_trabajador = c.id_trabajador
                         JOIN cobranzas.operacion o
                           ON o.id_contrato = c.id_contrato
                        WHERE ue.activo
                          AND c.vigente
                          AND o.estado = 'VIGENTE'
                          AND o.autorizacion_descuento
                          AND o.requiere_revision = false"""
                    + scope_sql
                    + """ ORDER BY ue.id_ue, c.id_contrato, o.id_operacion""",
                    scope_params,
                )
                operations = cursor.fetchall()
                if not operations:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            "No hay operaciones vigentes y autorizadas para crear los envíos. "
                            "Carga y revisa primero la base de contratos."
                        ),
                    )

                cursor.execute(
                    """INSERT INTO cobranzas.mes_cobranza (periodo, estado)
                       VALUES (%s, 'ABIERTO')
                       ON CONFLICT (periodo) DO NOTHING
                       RETURNING periodo""",
                    (data.periodo,),
                )
                if cursor.fetchone() is None:
                    raise HTTPException(
                        status_code=409,
                        detail="Ese mes fue aperturado por otra persona.",
                    )

                cursor.execute(
                    """SELECT id_usuario
                         FROM cobranzas.usuario
                        WHERE login = session_user AND activo
                        ORDER BY id_usuario
                        LIMIT 1"""
                )
                registered_by = cursor.fetchone()
                registered_by_id = registered_by["id_usuario"] if registered_by else None

                grouped: dict[int, list[dict[str, object]]] = {}
                for operation in operations:
                    grouped.setdefault(operation["id_ue"], []).append(operation)
                total_sent = Decimal("0")
                for id_ue, unit_operations in grouped.items():
                    unit_total = sum(
                        (Decimal(row["importe_cuota"]) for row in unit_operations),
                        Decimal("0"),
                    )
                    total_sent += unit_total
                    cursor.execute(
                        """INSERT INTO cobranzas.envio
                               (id_ue, periodo, id_analista, cantidad_registros,
                                importe_total, estado_liberacion)
                           VALUES (%s, %s, %s, %s, %s, 'BORRADOR')
                           RETURNING id_envio""",
                        (
                            id_ue,
                            data.periodo,
                            registered_by_id,
                            len(unit_operations),
                            unit_total,
                        ),
                    )
                    id_envio = cursor.fetchone()["id_envio"]
                    cursor.execute(
                        "INSERT INTO cobranzas.seguimiento (id_envio) VALUES (%s) "
                        "ON CONFLICT (id_envio) DO NOTHING",
                        (id_envio,),
                    )
                    for row in unit_operations:
                        amount = Decimal(row["importe_cuota"])
                        cursor.execute(
                            """INSERT INTO cobranzas.envio_detalle
                                   (id_envio, id_operacion, dni, nombre_completo,
                                    importe_enviado, cuotas_a_descontar,
                                    importe_proyectado, registrado_por)
                               VALUES (%s, %s, %s, %s, %s, 1, %s, %s)""",
                            (
                                id_envio,
                                row["id_operacion"],
                                row["dni"],
                                row["nombre"],
                                amount,
                                amount,
                                registered_by_id,
                            ),
                        )

        return MonthRead(
            periodo=data.periodo,
            estado="ABIERTO",
            unidades=len(grouped),
            contratos=len(operations),
            total_enviado=total_sent,
            total_descontado=Decimal("0"),
            total_depositado=Decimal("0"),
        )
    except HTTPException:
        raise
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Tu cuenta no tiene permisos para aperturar meses.") from exc
    except psycopg2.errors.UniqueViolation as exc:
        raise HTTPException(status_code=409, detail="El mes ya contiene envíos.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.get(
    "/months/{period}/options",
    response_model=MonthOptionsRead,
)
def get_month_options(
    period: str,
    connection=Depends(get_connection),
) -> MonthOptionsRead:
    _validate_month_period(period)
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            _ensure_month_exists(cursor, period)
            cursor.execute(
                """SELECT id_motivo, codigo, descripcion
                     FROM cobranzas.motivo
                    WHERE activo AND tipo IN ('EXCLUSION', 'AMBOS')
                    ORDER BY descripcion, id_motivo"""
            )
            reasons = [MonthMotiveRead.model_validate(row) for row in cursor.fetchall()]
            cursor.execute(
                "SELECT nombre FROM cobranzas.courier WHERE activo ORDER BY nombre"
            )
            couriers = [row["nombre"] for row in cursor.fetchall()]
            return MonthOptionsRead(
                motivos=reasons,
                couriers=couriers,
                estados_mensuales=[
                    MonthClassificationOptionRead.model_validate(option)
                    for option in MONTH_OPERATIONAL_STATUS_OPTIONS
                ],
                detalles_mes=[
                    MonthClassificationOptionRead.model_validate(option)
                    for option in MONTH_DETAIL_OPTIONS
                ],
            )
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.get(
    "/months/{period}/contracts",
    response_model=Page[MonthContractRead],
)
def get_month_contracts(
    period: str,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    search: Annotated[str | None, Query(max_length=100)] = None,
    id_ue: Annotated[int | None, Query(ge=1)] = None,
    only_pending: bool = False,
    limit: Annotated[int, Query(ge=1, le=50)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> Page[MonthContractRead]:
    _validate_month_period(period)
    conditions = ["e.periodo = %s", "e.es_vigente"]
    parameters: list[object] = [period]
    _, scope_params = _month_scope_sql(entity_scope, "e.id_ue")
    if entity_scope is not None:
        conditions.append("e.id_ue = ANY(%s)")
        parameters.extend(scope_params)
    if id_ue is not None:
        conditions.append("e.id_ue = %s")
        parameters.append(id_ue)
    if search:
        conditions.append(
            "(w.dni::text ILIKE %s OR c.codigo_contrato ILIKE %s "
            "OR c.texto_original ILIKE %s OR concat_ws(' ', w.apellido_paterno, "
            "w.apellido_materno, w.nombres) ILIKE %s)"
        )
        pattern = f"%{search.strip()}%"
        parameters.extend([pattern] * 4)
    if only_pending:
        conditions.append("d.estado_trabajador = 'SIN_CONFIRMAR'")
    where_clause = " WHERE " + " AND ".join(conditions)
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            _ensure_month_exists(cursor, period)
            cursor.execute(
                """SELECT count(*) AS total
                     FROM cobranzas.envio e
                     JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
                     JOIN cobranzas.operacion o ON o.id_operacion = d.id_operacion
                     JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato
                     JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador"""
                + where_clause,
                parameters,
            )
            total = cursor.fetchone()["total"]
            cursor.execute(
                """SELECT d.id_detalle, d.id_operacion, e.id_ue,
                          ue.nombre AS unidad, COALESCE(c.regimen, ue.regimen) AS regimen,
                          COALESCE(NULLIF(btrim(c.texto_original), ''),
                                   c.codigo_contrato) AS codigo_contrato,
                          btrim(w.dni) AS dni,
                          concat_ws(' ', w.apellido_paterno, w.apellido_materno,
                                    w.nombres) AS nombre,
                          c.situacion_laboral, d.importe_enviado,
                          d.cuotas_a_descontar, d.estado_trabajador,
                          d.estado_mensual, d.mes_detalle,
                          d.importe_descontado, d.id_motivo,
                          m.descripcion AS motivo
                     FROM cobranzas.envio e
                     JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
                     JOIN cobranzas.operacion o ON o.id_operacion = d.id_operacion
                     JOIN cobranzas.contrato c ON c.id_contrato = o.id_contrato
                     JOIN cobranzas.trabajador w ON w.id_trabajador = c.id_trabajador
                     JOIN cobranzas.unidad_ejecutora ue ON ue.id_ue = e.id_ue
                     LEFT JOIN cobranzas.motivo m ON m.id_motivo = d.id_motivo"""
                + where_clause
                + """ ORDER BY ue.nombre, codigo_contrato, d.id_detalle
                     LIMIT %s OFFSET %s""",
                parameters + [limit, offset],
            )
            items = [
                MonthContractRead.model_validate(row)
                for row in cursor.fetchall()
            ]
            return Page[MonthContractRead](
                items=items,
                total=total,
                limit=limit,
                offset=offset,
            )
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn) as exc:
        raise _month_schema_error(exc) from exc


@router.put(
    "/months/{period}/contracts/{id_detalle}",
    status_code=200,
)
def update_month_contract(
    period: str,
    id_detalle: int,
    data: MonthContractUpdate,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> dict[str, str]:
    _validate_month_period(period)
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                _ensure_month_open(cursor, period)
                scope_sql, scope_params = _month_scope_sql(entity_scope, "e.id_ue")
                cursor.execute(
                    """SELECT d.id_operacion, d.importe_enviado,
                              d.estado_mensual, d.mes_detalle
                         FROM cobranzas.envio_detalle d
                         JOIN cobranzas.envio e ON e.id_envio = d.id_envio
                        WHERE d.id_detalle = %s
                          AND e.periodo = %s
                          AND e.es_vigente"""
                    + scope_sql,
                    [id_detalle, period, *scope_params],
                )
                detail = cursor.fetchone()
                if detail is None:
                    raise HTTPException(status_code=404, detail="No se encontró el contrato del envío")

                if data.estado_trabajador == "EXCLUIDO":
                    if data.id_motivo is None:
                        raise HTTPException(status_code=422, detail="Selecciona el motivo obligatorio")
                    cursor.execute(
                        """SELECT 1 FROM cobranzas.motivo
                            WHERE id_motivo = %s AND activo
                              AND tipo IN ('EXCLUSION', 'AMBOS')""",
                        (data.id_motivo,),
                    )
                    if cursor.fetchone() is None:
                        raise HTTPException(status_code=422, detail="Selecciona un motivo de exclusión válido")
                    discounted = Decimal("0")
                    reason_id = data.id_motivo
                    projected_sql_value = Decimal("0")
                elif data.estado_trabajador == "INCLUIDO":
                    discounted = (
                        data.importe_descontado
                        if data.importe_descontado is not None
                        else Decimal(detail["importe_enviado"])
                    )
                    reason_id = None
                    projected_sql_value = Decimal(detail["importe_enviado"])
                else:
                    discounted = None
                    reason_id = None
                    projected_sql_value = Decimal(detail["importe_enviado"])
                monthly_status = (
                    data.estado_mensual
                    if "estado_mensual" in data.model_fields_set
                    else detail["estado_mensual"]
                )
                month_detail = (
                    data.mes_detalle
                    if "mes_detalle" in data.model_fields_set
                    else detail["mes_detalle"]
                )
                if (
                    "estado_mensual" in data.model_fields_set
                    and data.estado_mensual == "PAGO_DIRECTO_OBSERVADO"
                    and data.estado_mensual != detail["estado_mensual"]
                ):
                    cursor.execute(
                        """SELECT 1
                             FROM cobranzas.envio e
                             JOIN cobranzas.envio_detalle d
                               ON d.id_envio = e.id_envio
                            WHERE e.periodo IN (%s, %s)
                              AND e.es_vigente
                              AND d.id_operacion = %s
                              AND d.estado_mensual = 'PAGO_DIRECTO_OBSERVADO'
                            LIMIT 1""",
                        (
                            _previous_month_period(period),
                            _next_month_period(period),
                            detail["id_operacion"],
                        ),
                    )
                    if cursor.fetchone() is not None:
                        raise HTTPException(
                            status_code=409,
                            detail=(
                                "PAGO DIRECTO - OBSERVADO no puede mantenerse "
                                "en meses consecutivos; máximo un mes."
                            ),
                        )

                cursor.execute(
                    """UPDATE cobranzas.envio_detalle
                          SET estado_trabajador = %s,
                              importe_descontado = %s,
                              importe_proyectado = %s,
                              id_motivo = %s,
                              estado_mensual = %s,
                              mes_detalle = %s,
                              fecha_estado = clock_timestamp(),
                              registrado_por = (
                                  SELECT id_usuario FROM cobranzas.usuario
                                   WHERE login = session_user AND activo
                                   ORDER BY id_usuario LIMIT 1
                              )
                        WHERE id_detalle = %s""",
                    (
                        data.estado_trabajador,
                        discounted,
                        projected_sql_value,
                        reason_id,
                        monthly_status,
                        month_detail,
                        id_detalle,
                    ),
                )
        return {"status": "ok"}
    except HTTPException:
        raise
    except psycopg2.errors.CheckViolation as exc:
        raise HTTPException(status_code=409, detail="El mes está cerrado o el resultado no es válido.") from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Tu rol no puede modificar estos cobros.") from exc
    except (psycopg2.errors.UndefinedTable, psycopg2.errors.UndefinedColumn) as exc:
        raise _month_schema_error(exc) from exc


@router.post(
    "/months/{period}/units/{id_ue}/contracts/discounted",
)
def mark_month_unit_discounted(
    period: str,
    id_ue: int,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> dict[str, int]:
    _validate_month_period(period)
    try:
        with connection:
            with connection.cursor() as cursor:
                _ensure_month_open(cursor, period)
                scope_sql, scope_params = _month_scope_sql(entity_scope, "e.id_ue")
                cursor.execute(
                    """UPDATE cobranzas.envio_detalle d
                          SET estado_trabajador = 'INCLUIDO',
                              importe_descontado = d.importe_enviado,
                              importe_proyectado = d.importe_enviado,
                              id_motivo = NULL,
                              fecha_estado = clock_timestamp(),
                              registrado_por = (
                                  SELECT id_usuario FROM cobranzas.usuario
                                   WHERE login = session_user AND activo
                                   ORDER BY id_usuario LIMIT 1
                              )
                         FROM cobranzas.envio e
                        WHERE e.id_envio = d.id_envio
                          AND e.periodo = %s
                          AND e.es_vigente
                          AND e.id_ue = %s"""
                    + scope_sql,
                    [period, id_ue, *scope_params],
                )
                updated = cursor.rowcount
                if updated == 0:
                    raise HTTPException(status_code=404, detail="La unidad no tiene contratos en este envío")
        return {"actualizados": updated}
    except HTTPException:
        raise
    except psycopg2.errors.CheckViolation as exc:
        raise HTTPException(status_code=409, detail="El mes está cerrado; no se modificaron los cobros.") from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Tu rol no puede modificar estos cobros.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.get(
    "/months/{period}/units",
    response_model=list[MonthUnitRead],
)
def get_month_units(
    period: str,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
    status: str | None = None,
) -> list[MonthUnitRead]:
    _validate_month_period(period)
    if status is not None and status not in {
        "Por presentar", "Presentada", "Recibida", "Con respuesta", "Depositada"
    }:
        raise HTTPException(status_code=422, detail="El estado de unidad no es válido")
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            _ensure_month_exists(cursor, period)
            rows = _fetch_month_units(cursor, period, entity_scope)
            units = []
            for row in rows:
                stage, next_step = _month_unit_stage(row)
                if status is None or stage == status:
                    units.append(
                        MonthUnitRead.model_validate(
                            {**row, "estado": stage, "siguiente": next_step}
                        )
                    )
            return units
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.get(
    "/months/{period}/summary",
    response_model=MonthSummaryRead,
)
def get_month_summary(
    period: str,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> MonthSummaryRead:
    _validate_month_period(period)
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            _ensure_month_exists(cursor, period)
            rows = _fetch_month_units(cursor, period, entity_scope)
            units = [
                MonthSummaryUnitRead(
                    id_ue=row["id_ue"],
                    codigo=row["codigo"],
                    unidad=row["nombre"],
                    contratos=row["contratos"],
                    total_enviado=row["total_enviado"],
                    contratos_descontados=row["contratos_descontados"],
                    importe_descontado=row["importe_descontado"],
                    contratos_no_descontados=row["contratos_no_descontados"],
                    deposito=row["importe_depositado"],
                    diferencia=row["importe_descontado"] - row["importe_depositado"],
                    gestion=row["gestion"],
                    comision=row["comision"],
                )
                for row in rows
            ]
            return MonthSummaryRead(
                periodo=period,
                unidades=units,
                contratos=sum(item.contratos for item in units),
                total_enviado=sum(
                    (item.total_enviado for item in units), Decimal("0")
                ),
                contratos_descontados=sum(
                    item.contratos_descontados for item in units
                ),
                importe_descontado=sum(
                    (item.importe_descontado for item in units), Decimal("0")
                ),
                contratos_no_descontados=sum(
                    item.contratos_no_descontados for item in units
                ),
                deposito=sum((item.deposito for item in units), Decimal("0")),
                diferencia=sum((item.diferencia for item in units), Decimal("0")),
                comision=sum((item.comision for item in units), Decimal("0")),
            )
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.patch(
    "/months/{period}/units/{id_ue}/tracking",
)
def update_month_tracking(
    period: str,
    id_ue: int,
    data: MonthTrackingUpdate,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> dict[str, str]:
    _validate_month_period(period)
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Indica al menos un dato de seguimiento")

    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                _ensure_month_open(cursor, period)
                scope_sql, scope_params = _month_scope_sql(entity_scope, "e.id_ue")
                cursor.execute(
                    """SELECT e.id_envio, s.estado_recepcion,
                              s.fecha_recepcion::date AS fecha_recepcion
                         FROM cobranzas.envio e
                         LEFT JOIN cobranzas.seguimiento s ON s.id_envio = e.id_envio
                        WHERE e.periodo = %s AND e.id_ue = %s AND e.es_vigente"""
                    + scope_sql,
                    [period, id_ue, *scope_params],
                )
                send = cursor.fetchone()
                if send is None:
                    raise HTTPException(status_code=404, detail="No se encontró el envío de esa unidad")

                reception_state = changes.get(
                    "estado_recepcion", send["estado_recepcion"] or "PENDIENTE"
                )
                reception_date = changes.get(
                    "fecha_recepcion", send["fecha_recepcion"]
                )
                processing_state = changes.get("estado_procesamiento")
                if (
                    reception_state == "CONFIRMADA"
                    and reception_date is None
                ):
                    raise HTTPException(
                        status_code=422,
                        detail="Indica la fecha de recepción al confirmar el recibo.",
                    )
                if (
                    processing_state not in (None, "PENDIENTE")
                    and reception_state != "CONFIRMADA"
                ):
                    raise HTTPException(
                        status_code=409,
                        detail="Confirma primero la recepción antes de registrar la respuesta.",
                    )

                envio_fields = {
                    key: changes.pop(key)
                    for key in ("fecha_envio", "numero_documento")
                    if key in changes
                }
                if envio_fields:
                    columns = ", ".join(f"{key} = %s" for key in envio_fields)
                    cursor.execute(
                        f"UPDATE cobranzas.envio SET {columns} WHERE id_envio = %s",
                        [*envio_fields.values(), send["id_envio"]],
                    )

                if changes:
                    columns = list(changes)
                    insert_columns = ", ".join(["id_envio", *columns])
                    placeholders = ", ".join(["%s"] * (len(columns) + 1))
                    update_columns = ", ".join(
                        f"{column} = EXCLUDED.{column}" for column in columns
                    )
                    cursor.execute(
                        f"""INSERT INTO cobranzas.seguimiento ({insert_columns})
                            VALUES ({placeholders})
                            ON CONFLICT (id_envio) DO UPDATE SET {update_columns}""",
                        [send["id_envio"], *changes.values()],
                    )
        return {"status": "ok"}
    except HTTPException:
        raise
    except psycopg2.errors.CheckViolation as exc:
        raise HTTPException(
            status_code=409,
            detail="No se puede avanzar el seguimiento sin recepción confirmada.",
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Tu rol no puede modificar el seguimiento.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.get(
    "/months/{period}/units/{id_ue}/deposits",
    response_model=list[MonthDepositRead],
)
def get_month_deposits(
    period: str,
    id_ue: int,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> list[MonthDepositRead]:
    _validate_month_period(period)
    scope_sql, scope_params = _month_scope_sql(entity_scope, "r.id_ue")
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            _ensure_month_exists(cursor, period)
            cursor.execute(
                """SELECT r.id_recaudacion, r.id_ue, r.periodo,
                          r.fecha_recepcion, r.medio, r.referencia,
                          r.importe_recibido, r.importe_depositado,
                          r.banco, r.codigo_oficina, r.gestion_por,
                          r.id_representante, rep.nombre AS representante,
                          r.modalidad, r.courier, r.guia_envio,
                          r.fecha_recojo, r.fecha_deposito, r.comision,
                          r.comision_pagada, r.fecha_pago_comision,
                          r.observaciones
                     FROM cobranzas.recaudacion r
                     LEFT JOIN cobranzas.representante rep
                       ON rep.id_representante = r.id_representante
                    WHERE r.periodo = %s AND r.id_ue = %s"""
                + scope_sql
                + " ORDER BY r.fecha_recepcion, r.id_recaudacion",
                [period, id_ue, *scope_params],
            )
            return [
                MonthDepositRead.model_validate(row)
                for row in cursor.fetchall()
            ]
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


def _validate_representative_assignment(
    cursor,
    id_ue: int,
    management: str,
    representative_id: int | None,
) -> None:
    if management != "REPRESENTANTE":
        return
    cursor.execute(
        """SELECT 1
             FROM cobranzas.representante_ue
            WHERE id_ue = %s
              AND id_representante = %s
              AND hasta IS NULL""",
        (id_ue, representative_id),
    )
    if cursor.fetchone() is None:
        raise HTTPException(
            status_code=422,
            detail="El representante no está asignado actualmente a esta unidad.",
        )


def _register_courier(cursor, courier: str | None) -> None:
    if courier and courier.strip():
        cursor.execute(
            """INSERT INTO cobranzas.courier (nombre)
               VALUES (%s)
               ON CONFLICT (nombre) DO NOTHING""",
            (courier.strip(),),
        )


def _fetch_month_deposit(cursor, id_recaudacion: int) -> MonthDepositRead:
    cursor.execute(
        """SELECT r.id_recaudacion, r.id_ue, r.periodo,
                  r.fecha_recepcion, r.medio, r.referencia,
                  r.importe_recibido, r.importe_depositado,
                  r.banco, r.codigo_oficina, r.gestion_por,
                  r.id_representante, rep.nombre AS representante,
                  r.modalidad, r.courier, r.guia_envio,
                  r.fecha_recojo, r.fecha_deposito, r.comision,
                  r.comision_pagada, r.fecha_pago_comision,
                  r.observaciones
             FROM cobranzas.recaudacion r
             LEFT JOIN cobranzas.representante rep
               ON rep.id_representante = r.id_representante
            WHERE r.id_recaudacion = %s""",
        (id_recaudacion,),
    )
    return MonthDepositRead.model_validate(cursor.fetchone())


@router.post(
    "/months/{period}/units/{id_ue}/deposits",
    response_model=MonthDepositRead,
    status_code=201,
)
def create_month_deposit(
    period: str,
    id_ue: int,
    data: MonthDepositCreate,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> MonthDepositRead:
    _validate_month_period(period)
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                _ensure_month_open(cursor, period)
                scope_sql, scope_params = _month_scope_sql(entity_scope, "e.id_ue")
                cursor.execute(
                    """SELECT e.id_envio
                         FROM cobranzas.envio e
                        WHERE e.periodo = %s AND e.id_ue = %s AND e.es_vigente"""
                    + scope_sql,
                    [period, id_ue, *scope_params],
                )
                if cursor.fetchone() is None:
                    raise HTTPException(status_code=404, detail="No se encontró el envío de esa unidad")
                _validate_representative_assignment(
                    cursor, id_ue, data.gestion_por, data.id_representante
                )
                _register_courier(cursor, data.courier)
                cursor.execute(
                    """INSERT INTO cobranzas.recaudacion
                           (id_ue, periodo, fecha_recepcion, medio, referencia,
                            importe_recibido, importe_depositado, banco, codigo_oficina,
                            gestion_por, id_representante, modalidad, courier,
                            guia_envio, fecha_recojo, fecha_deposito, comision,
                            comision_pagada, fecha_pago_comision, registrado_por,
                            observaciones)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                               %s, %s, %s, %s, %s, %s, %s,
                               (SELECT id_usuario FROM cobranzas.usuario
                                 WHERE login = session_user AND activo
                                 ORDER BY id_usuario LIMIT 1), %s)
                       RETURNING id_recaudacion""",
                    (
                        id_ue,
                        period,
                        data.fecha_recepcion,
                        data.medio,
                        data.referencia,
                        data.importe_recibido,
                        data.importe_depositado,
                        data.banco,
                        data.codigo_oficina,
                        data.gestion_por,
                        data.id_representante,
                        data.modalidad,
                        data.courier.strip() if data.courier else None,
                        data.guia_envio,
                        data.fecha_recojo,
                        data.fecha_deposito,
                        data.comision,
                        data.comision_pagada,
                        data.fecha_pago_comision,
                        data.observaciones,
                    ),
                )
                id_recaudacion = cursor.fetchone()["id_recaudacion"]
                deposit = _fetch_month_deposit(cursor, id_recaudacion)
        return deposit
    except HTTPException:
        raise
    except psycopg2.errors.CheckViolation as exc:
        raise HTTPException(status_code=409, detail="El mes está cerrado o los datos del depósito no son coherentes.") from exc
    except psycopg2.errors.ForeignKeyViolation as exc:
        raise HTTPException(status_code=422, detail="El representante seleccionado no existe.") from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Tu rol no puede registrar depósitos.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.patch(
    "/months/{period}/units/{id_ue}/deposits/{id_recaudacion}",
    response_model=MonthDepositRead,
)
def update_month_deposit(
    period: str,
    id_ue: int,
    id_recaudacion: int,
    data: MonthDepositUpdate,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> MonthDepositRead:
    _validate_month_period(period)
    changes = data.model_dump(exclude_unset=True)
    if not changes:
        raise HTTPException(status_code=422, detail="Indica al menos un campo para actualizar")
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                _ensure_month_open(cursor, period)
                scope_sql, scope_params = _month_scope_sql(entity_scope, "r.id_ue")
                cursor.execute(
                    """SELECT r.id_recaudacion, r.id_ue, r.periodo,
                              r.fecha_recepcion, r.medio, r.referencia,
                              r.importe_recibido, r.importe_depositado,
                              r.banco, r.codigo_oficina, r.gestion_por,
                              r.id_representante, r.modalidad, r.courier,
                              r.guia_envio, r.fecha_recojo, r.fecha_deposito,
                              r.comision, r.comision_pagada, r.fecha_pago_comision,
                              r.observaciones
                         FROM cobranzas.recaudacion r
                        WHERE r.id_recaudacion = %s
                          AND r.id_ue = %s
                          AND r.periodo = %s"""
                    + scope_sql
                    + " FOR UPDATE",
                    [id_recaudacion, id_ue, period, *scope_params],
                )
                current = cursor.fetchone()
                if current is None:
                    raise HTTPException(status_code=404, detail="No se encontró ese depósito")

                merged = {**current, **changes}
                validated = MonthDepositCreate.model_validate(merged)
                _validate_representative_assignment(
                    cursor,
                    id_ue,
                    validated.gestion_por,
                    validated.id_representante,
                )
                _register_courier(cursor, validated.courier)

                fields = dict(changes)
                if (
                    validated.gestion_por == "REPRESENTANTE"
                    and validated.comision is None
                ):
                    cursor.execute(
                        """SELECT comision_pactada
                             FROM cobranzas.representante_ue
                            WHERE id_ue = %s
                              AND id_representante = %s
                              AND hasta IS NULL""",
                        (id_ue, validated.id_representante),
                    )
                    pact = cursor.fetchone()
                    if pact is not None and pact["comision_pactada"] is not None:
                        fields["comision"] = pact["comision_pactada"]
                columns = list(fields)
                assignments = ", ".join(f"{column} = %s" for column in columns)
                values = list(fields.values())
                cursor.execute(
                    f"""UPDATE cobranzas.recaudacion
                            SET {assignments},
                                registrado_por = (
                                    SELECT id_usuario FROM cobranzas.usuario
                                     WHERE login = session_user AND activo
                                     ORDER BY id_usuario LIMIT 1
                                )
                          WHERE id_recaudacion = %s""",
                    [*values, id_recaudacion],
                )
                deposit = _fetch_month_deposit(cursor, id_recaudacion)
        return deposit
    except HTTPException:
        raise
    except psycopg2.errors.CheckViolation as exc:
        raise HTTPException(status_code=409, detail="El mes está cerrado o los datos del depósito no son coherentes.") from exc
    except psycopg2.errors.ForeignKeyViolation as exc:
        raise HTTPException(status_code=422, detail="El representante seleccionado no existe.") from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Tu rol no puede modificar depósitos.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


def _month_closing_check(
    cursor,
    period: str,
    entity_scope: list[int] | None,
) -> MonthClosingCheckRead:
    scope_sql, scope_params = _month_scope_sql(entity_scope, "e.id_ue")
    cursor.execute(
        """SELECT count(*) AS contratos,
                  count(*) FILTER (
                      WHERE d.estado_trabajador = 'SIN_CONFIRMAR'
                         OR (
                             d.estado_trabajador = 'INCLUIDO'
                             AND d.importe_descontado IS NULL
                         )
                  ) AS contratos_pendientes
             FROM cobranzas.envio e
             JOIN cobranzas.envio_detalle d ON d.id_envio = e.id_envio
            WHERE e.periodo = %s AND e.es_vigente"""
        + scope_sql,
        [period, *scope_params],
    )
    counts = cursor.fetchone()
    rows = _fetch_month_units(cursor, period, entity_scope)
    units_with_discount = [
        row for row in rows if row["importe_descontado"] > 0
    ]
    missing_deposit = [
        row for row in units_with_discount if row["depositos"] == 0
    ]
    differences = [
        MonthClosingDifference(
            id_ue=row["id_ue"],
            unidad=row["nombre"],
            descontado=row["importe_descontado"],
            deposito=row["importe_depositado"],
            diferencia=row["importe_descontado"] - row["importe_depositado"],
        )
        for row in rows
        if row["importe_descontado"] != row["importe_depositado"]
    ]
    return MonthClosingCheckRead(
        periodo=period,
        contratos=counts["contratos"],
        contratos_pendientes=counts["contratos_pendientes"],
        unidades_con_descuento=len(units_with_discount),
        unidades_sin_deposito=len(missing_deposit),
        puede_cerrar=(
            counts["contratos_pendientes"] == 0
            and len(missing_deposit) == 0
        ),
        unidades_sin_presentacion=[
            row["nombre"] for row in rows if row["fecha_envio"] is None
        ],
        diferencias=differences,
    )


@router.get(
    "/months/{period}/closing-check",
    response_model=MonthClosingCheckRead,
)
def get_month_closing_check(
    period: str,
    connection=Depends(get_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> MonthClosingCheckRead:
    _validate_month_period(period)
    try:
        with connection.cursor(cursor_factory=RealDictCursor) as cursor:
            _ensure_month_exists(cursor, period)
            return _month_closing_check(cursor, period, entity_scope)
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.post(
    "/months/{period}/close",
    response_model=MonthStateRead,
    dependencies=[Depends(_require_month_supervisor)],
)
def close_month(
    period: str,
    connection=Depends(get_write_connection),
    entity_scope: list[int] | None = Depends(get_entity_scope),
) -> MonthStateRead:
    _validate_month_period(period)
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                status = _ensure_month_exists(cursor, period)
                if status == "CERRADO":
                    raise HTTPException(status_code=409, detail="El mes ya está cerrado.")
                check = _month_closing_check(cursor, period, entity_scope)
                if not check.puede_cerrar:
                    raise HTTPException(
                        status_code=409,
                        detail={
                            "message": "El mes todavía tiene requisitos de cierre pendientes.",
                            "check": check.model_dump(mode="json"),
                        },
                    )
                cursor.execute(
                    """UPDATE cobranzas.mes_cobranza
                          SET estado = 'CERRADO'
                        WHERE periodo = %s AND estado = 'ABIERTO'
                        RETURNING periodo, estado, cerrado_en, cerrado_por""",
                    (period,),
                )
                month = cursor.fetchone()
                if month is None:
                    raise HTTPException(status_code=409, detail="El mes cambió de estado; vuelve a revisar el cierre.")
                return MonthStateRead.model_validate(month)
    except HTTPException:
        raise
    except psycopg2.errors.CheckViolation as exc:
        raise HTTPException(
            status_code=409,
            detail="El mes cambió durante la operación y ya no cumple los requisitos de cierre.",
        ) from exc
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Solo un supervisor puede cerrar meses.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc


@router.post(
    "/months/{period}/reopen",
    response_model=MonthStateRead,
    dependencies=[Depends(require_admin)],
)
def reopen_month(
    period: str,
    connection=Depends(get_write_connection),
) -> MonthStateRead:
    _validate_month_period(period)
    try:
        with connection:
            with connection.cursor(cursor_factory=RealDictCursor) as cursor:
                cursor.execute(
                    """UPDATE cobranzas.mes_cobranza
                          SET estado = 'ABIERTO'
                        WHERE periodo = %s AND estado = 'CERRADO'
                        RETURNING periodo, estado, cerrado_en, cerrado_por""",
                    (period,),
                )
                month = cursor.fetchone()
                if month is None:
                    raise HTTPException(
                        status_code=409,
                        detail="El mes no existe o ya está abierto.",
                    )
                return MonthStateRead.model_validate(month)
    except HTTPException:
        raise
    except psycopg2.errors.InsufficientPrivilege as exc:
        raise HTTPException(status_code=403, detail="Solo un administrador puede reabrir el mes.") from exc
    except psycopg2.errors.UndefinedTable as exc:
        raise _month_schema_error(exc) from exc
