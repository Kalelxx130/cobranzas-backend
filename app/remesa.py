import hashlib
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation
from io import BytesIO
from typing import Any
from zipfile import BadZipFile

from openpyxl import load_workbook
from openpyxl.utils.exceptions import InvalidFileException

MAX_FILE_BYTES = 10 * 1024 * 1024
MONTHS = {
    "ENERO": 1,
    "FEBRERO": 2,
    "MARZO": 3,
    "ABRIL": 4,
    "MAYO": 5,
    "JUNIO": 6,
    "JULIO": 7,
    "AGOSTO": 8,
    "SEPTIEMBRE": 9,
    "SETIEMBRE": 9,
    "OCTUBRE": 10,
    "NOVIEMBRE": 11,
    "DICIEMBRE": 12,
}
REQUIRED_HEADERS = {
    "CTTO",
    "FECHA",
    "EMPRESA",
    "AP PATERNO",
    "AP MATERNO",
    "NOMBRES",
    "DNI",
    "UNIDAD EJECUTORA",
    "N CUOTAS",
    "IMPORTE DE CUOTA",
    "TOTAL DE CREDITO",
    "CONDICION LABORAL",
    "TIPO DE VENTA",
    "ESTADO",
    "ANO DE PRODUCCION",
    "MES DE PRODUCCION",
}


@dataclass(frozen=True)
class RowIssue:
    row: int
    message: str


@dataclass(frozen=True)
class ParsedRemesa:
    digest: str
    period: str | None
    rows: list[dict[str, Any]]
    issues: list[RowIssue]
    summary: list[dict[str, Any]]
    rows_seen: int = 0

    @property
    def valid(self) -> bool:
        return bool(self.rows) and not self.issues and self.period is not None


def normalize(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or ""))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    return re.sub(r"[^A-Z0-9]+", " ", text.upper()).strip()


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    return re.sub(r"\s+", " ", str(value)).strip()


def parse_date(value: Any) -> date | None:
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = clean_text(value)
    if not text:
        return None
    try:
        return datetime.fromisoformat(text).date()
    except ValueError:
        pass
    for pattern in ("%d/%m/%Y", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(text, pattern).date()
        except ValueError:
            continue
    return None


def parse_decimal(value: Any) -> Decimal | None:
    text = clean_text(value).replace("S/", "").replace(" ", "")
    if not text:
        return None
    if isinstance(value, (int, float, Decimal)):
        text = str(value)
    if "," in text and "." not in text:
        text = text.replace(",", ".")
    elif "," in text:
        text = text.replace(",", "")
    try:
        number = Decimal(text)
    except InvalidOperation:
        return None
    if not number.is_finite():
        return None
    return number.quantize(Decimal("0.01"))


def parse_dni(value: Any) -> str:
    text = clean_text(value)
    if isinstance(value, (int, float)) and float(value).is_integer():
        text = str(int(value))
    digits = re.sub(r"\D", "", text)
    if not digits:
        return ""
    return digits.zfill(8) if len(digits) <= 8 else digits


def normalize_regimen(value: Any) -> str | None:
    regimen = normalize(value)
    if regimen == "CAS":
        return "CAS"
    if regimen == "SERUMS":
        return "SERUMS"
    if regimen in {"NOMBRADO", "NOM", "276"}:
        return "NOM"
    return None


def period_from_values(year: Any, month: Any) -> str | None:
    year_text = clean_text(year)
    month_number = parse_decimal(month)
    if month_number is not None and month_number == month_number.to_integral_value():
        month_value = int(month_number)
    else:
        month_value = MONTHS.get(normalize(month))
    if not re.fullmatch(r"\d{4}", year_text) or month_value is None or not 1 <= month_value <= 12:
        return None
    return f"{year_text}{month_value:02d}"


def json_value(value: Any) -> Any:
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return format(value, "f")
    if isinstance(value, float):
        return format(Decimal(str(value)), "f")
    return value


def parse_remesa(filename: str, content: bytes) -> ParsedRemesa:
    digest = hashlib.sha256(content).hexdigest()
    issues: list[RowIssue] = []
    records: list[dict[str, Any]] = []
    period_values: set[str] = set()
    summary_counts: Counter[tuple[str, str, str]] = Counter()

    if len(content) > MAX_FILE_BYTES:
        return ParsedRemesa(digest, None, [], [RowIssue(0, "El archivo supera el límite de 10 MB")], [])
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        return ParsedRemesa(digest, None, [], [RowIssue(0, "El archivo debe ser .xlsx o .xlsm")], [])

    try:
        workbook = load_workbook(BytesIO(content), read_only=True, data_only=True)
    except (BadZipFile, InvalidFileException, OSError, ValueError):
        return ParsedRemesa(digest, None, [], [RowIssue(0, "No se pudo leer el libro Excel")], [])

    try:
        sheet = workbook[workbook.sheetnames[0]]
        iterator = sheet.iter_rows(values_only=True)
        headers = next(iterator, ())
        normalized_headers = [normalize(header) for header in headers]
        if len(normalized_headers) != len(set(normalized_headers)):
            issues.append(RowIssue(1, "Hay encabezados vacíos o repetidos"))
        header_indexes = {header: index for index, header in enumerate(normalized_headers) if header}
        missing = sorted(REQUIRED_HEADERS - set(header_indexes))
        if missing:
            issues.append(RowIssue(1, "Faltan columnas requeridas: " + ", ".join(missing)))
            return ParsedRemesa(digest, None, [], issues, [])

        seen: set[tuple[str, str, str]] = set()
        rows_seen = 0
        for excel_row, values in enumerate(iterator, start=2):
            if not any(value is not None and clean_text(value) for value in values):
                continue
            rows_seen += 1
            row_values = list(values) + [None] * max(0, len(headers) - len(values))
            raw = {
                clean_text(header): json_value(row_values[index])
                for index, header in enumerate(headers)
                if header is not None and clean_text(header)
            }

            def value(header: str) -> Any:
                index = header_indexes.get(header)
                return row_values[index] if index is not None else None

            record_issues: list[str] = []
            dni = parse_dni(value("DNI"))
            contract = clean_text(value("CTTO"))
            unit = clean_text(value("UNIDAD EJECUTORA"))
            regime = normalize_regimen(value("CONDICION LABORAL"))
            contract_date = parse_date(value("FECHA"))
            cuotas = parse_decimal(value("N CUOTAS"))
            installment = parse_decimal(value("IMPORTE DE CUOTA"))
            credit_total = parse_decimal(value("TOTAL DE CREDITO"))
            period = period_from_values(value("ANO DE PRODUCCION"), value("MES DE PRODUCCION"))

            if not re.fullmatch(r"\d{8}", dni):
                record_issues.append("DNI debe tener 8 dígitos")
            if not contract:
                record_issues.append("Falta CTTO")
            if not unit:
                record_issues.append("Falta UNIDAD EJECUTORA")
            if regime is None:
                record_issues.append("CONDICION LABORAL no reconocida")
            if contract_date is None:
                record_issues.append("FECHA no válida")
            if cuotas is None or cuotas <= 0 or cuotas != cuotas.to_integral_value():
                record_issues.append("N° CUOTAS debe ser un entero positivo")
            if installment is None or installment < 0:
                record_issues.append("IMPORTE DE CUOTA no válido")
            if credit_total is None or credit_total < 0:
                record_issues.append("TOTAL DE CREDITO no válido")
            if normalize(value("ESTADO")) != "APROBADO":
                record_issues.append("Solo se pueden importar filas con ESTADO APROBADO")
            if period is None:
                record_issues.append("AÑO/MES DE PRODUCCIÓN no válidos")

            key = (dni, normalize(unit), normalize(contract))
            if key in seen:
                record_issues.append("DNI, unidad ejecutora y contrato repetidos en el archivo")
            if record_issues:
                issues.append(RowIssue(excel_row, "; ".join(record_issues)))
                continue

            seen.add(key)
            period_values.add(period)
            row = {
                "excel_row": excel_row,
                "period": period,
                "contract": contract,
                "contract_key": normalize(contract).replace(" ", ""),
                "contract_date": contract_date,
                "company": clean_text(value("EMPRESA")),
                "dni": dni,
                "paternal_surname": clean_text(value("AP PATERNO")),
                "maternal_surname": clean_text(value("AP MATERNO")),
                "names": clean_text(value("NOMBRES")),
                "worker_code": clean_text(value("COD DSCTO CIP MODULAR PLANILLA ESCALAFON NSA")),
                "entity": unit,
                "entity_key": normalize(unit),
                "regimen": regime,
                "installments_total": int(cuotas),
                "installment_amount": installment,
                "credit_total": credit_total,
                "sale_type": clean_text(value("TIPO DE VENTA")).upper(),
                "source_status": clean_text(value("ESTADO")).upper(),
                "raw": raw,
            }
            records.append(row)
            summary_counts[(unit, regime, row["sale_type"])] += 1

        if len(period_values) > 1:
            issues.append(RowIssue(0, "El archivo contiene más de un año/mes de producción"))
        period = next(iter(period_values)) if len(period_values) == 1 else None
        summary = [
            {"unidad_ejecutora": unit, "regimen": regimen, "tipo_venta": sale_type, "cantidad": count}
            for (unit, regimen, sale_type), count in sorted(summary_counts.items())
        ]
        return ParsedRemesa(digest, period, records, issues, summary, rows_seen)
    finally:
        workbook.close()
