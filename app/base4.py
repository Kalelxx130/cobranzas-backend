import hashlib
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Any
from zipfile import BadZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.utils.exceptions import InvalidFileException

from app.remesa import clean_text, json_value, normalize, normalize_regimen, parse_date, parse_decimal

MAX_FILE_BYTES = 30 * 1024 * 1024
MAX_BATCH_BYTES = 100 * 1024 * 1024
MAX_BATCH_FILES = 6
MAX_SOURCE_COLUMNS = 281
FIRST_HISTORY_COLUMN = 52
HISTORY_PERIODS = 60
CURRENT_BASE_SHEETS = {
    "MARIA JOSE": "BaseDatos",
    "MATHIAS": "BaseDatos actualizada",
    "CRISTIAN": "BaseDatos",
    "EDUARDO": "BaseDatos",
    "ANGIE": "BASE",
    "MERCEDES": "BD0",
}


@dataclass(frozen=True)
class Base4Issue:
    row: int
    message: str


@dataclass(frozen=True)
class ParsedBase4:
    digest: str
    rows_seen: int
    rows: list[dict[str, Any]]
    observations: list[Base4Issue]

    @property
    def valid(self) -> bool:
        return bool(self.rows) and not any(issue.row == 0 for issue in self.observations)


@dataclass(frozen=True)
class ParsedCurrentBase4:
    filename: str
    current_manager: str
    sheet_name: str
    parsed: ParsedBase4


@dataclass(frozen=True)
class CurrentBase4Upload:
    filename: str
    current_manager: str
    sheet_name: str
    content: bytes


def resolve_current_base4_source(filename: str) -> tuple[str, str] | None:
    normalized_name = normalize(Path(filename).stem)
    matches = [
        (manager, sheet_name)
        for manager, sheet_name in CURRENT_BASE_SHEETS.items()
        if normalize(manager) in normalized_name
    ]
    return matches[0] if len(matches) == 1 else None


def parse_current_base4(filename: str, content: bytes) -> ParsedCurrentBase4 | None:
    source = resolve_current_base4_source(filename)
    if source is None:
        return None
    manager, sheet_name = source
    parsed = parse_base4(
        filename,
        content,
        sheet_name=sheet_name,
        allow_xlsx=True,
        max_columns=MAX_SOURCE_COLUMNS,
        strict_headers=True,
    )
    return ParsedCurrentBase4(filename, manager, sheet_name, parsed)


def parse_base4_source_row(source: dict[str, Any]) -> ParsedBase4:
    headers = source.get("headers")
    values = source.get("values")
    if not isinstance(headers, list) or not isinstance(values, list):
        raise ValueError("No se pudieron leer los datos BASE4 originales")

    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "BaseDatos"
    sheet.append(headers)
    sheet.append(values)
    stream = BytesIO()
    workbook.save(stream)
    workbook.close()
    return parse_base4("correccion.xlsx", stream.getvalue(), allow_xlsx=True)


def digest_current_base4_batch(sources: list[CurrentBase4Upload]) -> str:
    digest = hashlib.sha256()
    for source in sorted(sources, key=lambda item: item.current_manager):
        digest.update(source.current_manager.encode("utf-8"))
        digest.update(b"\0")
        digest.update(source.filename.encode("utf-8"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(source.content).hexdigest().encode("ascii"))
        digest.update(b"\0")
    return digest.hexdigest()


def _periods_from_row(values: list[Any]) -> list[dict[str, Any]]:
    history = []
    year, month = 2021, 12
    for period_index in range(HISTORY_PERIODS):
        start = FIRST_HISTORY_COLUMN + period_index * 3
        group = values[start : start + 3]
        group += [None] * (3 - len(group))
        estimated, detail, result = group
        history.append(
            {
                "period": f"{year}{month:02d}",
                "estimated": json_value(estimated),
                "detail": json_value(detail),
                "result": json_value(result),
            }
        )
        month += 1
        if month == 13:
            year += 1
            month = 1
    return history


def parse_base4(
    filename: str,
    content: bytes,
    *,
    sheet_name: str | None = None,
    allow_xlsx: bool = False,
    max_columns: int | None = None,
    strict_headers: bool = False,
) -> ParsedBase4:
    digest = hashlib.sha256(content).hexdigest()
    observations: list[Base4Issue] = []
    rows: list[dict[str, Any]] = []

    if len(content) > MAX_FILE_BYTES:
        return ParsedBase4(digest, 0, [], [Base4Issue(0, "El archivo supera el límite de 30 MB")])
    allowed_extensions = (".xlsm", ".xlsx") if allow_xlsx else (".xlsm",)
    if not filename.lower().endswith(allowed_extensions):
        message = (
            "La base debe ser un archivo .xlsx o .xlsm"
            if allow_xlsx
            else "La base histórica debe ser un archivo .xlsm"
        )
        return ParsedBase4(digest, 0, [], [Base4Issue(0, message)])
    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True, keep_vba=False)
    except (BadZipFile, InvalidFileException, OSError, ValueError):
        return ParsedBase4(digest, 0, [], [Base4Issue(0, "No se pudo leer el libro Excel")])

    try:
        selected_sheet = sheet_name or "BaseDatos"
        if selected_sheet not in workbook.sheetnames:
            return ParsedBase4(
                digest,
                0,
                [],
                [Base4Issue(0, f"No se encontró la hoja {selected_sheet}")],
            )
        sheet = workbook[selected_sheet]
        iterator = (
            sheet.iter_rows(values_only=True)
            if max_columns is None
            else sheet.iter_rows(max_col=max_columns, values_only=True)
        )
        headers = next(iterator, ())
        if len(headers) < FIRST_HISTORY_COLUMN + HISTORY_PERIODS * 3:
            return ParsedBase4(
                digest,
                0,
                [],
                [Base4Issue(1, "La hoja BaseDatos no contiene las columnas históricas BA:HX")],
            )
        if strict_headers:
            expected_headers = {
                8: "CTTO",
                17: "DNI",
                31: "UNIDAD EJECUTORA",
                32: "N CUOTAS",
                33: "IMPORTE DE CUOTA",
                34: "TOTAL CREDITO",
                37: "CONDICION LABORAL",
            }
            if any(
                index >= len(headers) or normalize(clean_text(headers[index])) != expected
                for index, expected in expected_headers.items()
            ):
                return ParsedBase4(
                    digest,
                    0,
                    [],
                    [Base4Issue(1, "La hoja no corresponde al formato esperado de la base")],
                )

        seen: set[tuple[str, str, str]] = set()
        rows_seen = 0
        for excel_row, values in enumerate(iterator, start=2):
            if not any(value is not None and clean_text(value) for value in values):
                continue
            rows_seen += 1
            values = list(values)
            values.extend([None] * max(0, len(headers) - len(values)))
            dni_value = values[17]
            contract = clean_text(values[8])
            unit = clean_text(values[31])
            dni = re.sub(r"\D", "", clean_text(dni_value))
            if isinstance(dni_value, (int, float)) and float(dni_value).is_integer():
                dni = str(int(dni_value)).zfill(8)
            elif dni and len(dni) <= 8:
                dni = dni.zfill(8)

            issues = []
            if not re.fullmatch(r"\d{8}", dni):
                issues.append("DNI no válido")
            if not contract:
                issues.append("Falta CTTO")
            if not unit:
                issues.append("Falta UNIDAD EJECUTORA")

            contract_date = parse_date(values[9])
            installments = parse_decimal(values[32])
            installment_amount = parse_decimal(values[33])
            credit_total = parse_decimal(values[34])
            if contract_date is None:
                issues.append("FECHA_CTO no válida")
            if installments is None or installments <= 0 or installments != installments.to_integral_value():
                issues.append("N° CUOTAS no válido")
            if installment_amount is None or installment_amount < 0:
                issues.append("IMPORTE DE CUOTA no válido")
            if credit_total is None or credit_total < 0:
                issues.append("TOTAL CREDITO no válido")

            condition = clean_text(values[37])
            regimen = normalize_regimen(condition)
            if regimen is None:
                issues.append("Régimen laboral no reconocido")
            final_status = normalize(values[266])
            operation_states = {
                "PLANILLA": "VIGENTE",
                "PLANILLA CAS": "VIGENTE",
                "PAGO DIRECTO": "VIGENTE",
                "ANULADO": "ANULADA",
                "CANCELADO": "CANCELADA",
                "SUSPENDIDO": "SUSPENDIDA",
            }
            operation_state = operation_states.get(final_status, "PENDIENTE_REVISION")
            if final_status not in operation_states:
                issues.append("ESTADO FINAL no reconocido")

            duplicate_key = None
            if re.fullmatch(r"\d{8}", dni) and contract and unit:
                key = (dni, normalize(unit), normalize(contract).replace(" ", ""))
                if key in seen:
                    issues.append("Clave DNI + unidad ejecutora + contrato repetida en esta base")
                else:
                    seen.add(key)
                    duplicate_key = key

            if issues:
                observations.append(Base4Issue(excel_row, "; ".join(issues)))

            source_data = {
                "headers": [clean_text(header) for header in headers],
                "values": [json_value(value) for value in values[: len(headers)]],
            }
            installments_total = (
                int(installments)
                if installments is not None
                and installments > 0
                and installments == installments.to_integral_value()
                else None
            )
            rows.append(
                {
                    "excel_row": excel_row,
                    "dni": dni,
                    "contract": contract,
                    "contract_key": normalize(contract).replace(" ", ""),
                    "contract_date": contract_date,
                    "worker_code": clean_text(values[15]),
                    "paternal_surname": clean_text(values[11]),
                    "maternal_surname": clean_text(values[12]),
                    "names": clean_text(values[13]),
                    "entity": unit,
                    "entity_key": normalize(unit),
                    "regimen": regimen,
                    "condition": condition,
                    "installments_total": installments_total,
                    "installment_amount": installment_amount,
                    "credit_total": credit_total,
                    "saldo_pendiente": parse_decimal(values[263]),
                    "operation_state": operation_state,
                    "sale_type": clean_text(values[40]).upper(),
                    "observations": issues,
                    "duplicate_key": duplicate_key,
                    "raw": source_data,
                    "history": _periods_from_row(values),
                }
            )

        return ParsedBase4(digest, rows_seen, rows, observations)
    finally:
        workbook.close()
