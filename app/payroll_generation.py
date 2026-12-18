import logging
import re
import tempfile
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from io import BytesIO
from pathlib import Path
from typing import Any, Callable
from zipfile import BadZipFile, ZIP_DEFLATED, ZipFile

from openpyxl import Workbook, load_workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils.exceptions import InvalidFileException

logger = logging.getLogger(__name__)

MAX_WORKBOOK_BYTES = 20 * 1024 * 1024
MAX_TEMPLATE_BYTES = 10 * 1024 * 1024
W1, W2, W3, W4, W5, W6, W7, W8, WT = 17, 45, 10, 3, 3, 9, 9, 9, 9
MONTHS = (
    "ENERO", "FEBRERO", "MARZO", "ABRIL", "MAYO", "JUNIO",
    "JULIO", "AGOSTO", "SEPTIEMBRE", "OCTUBRE", "NOVIEMBRE", "DICIEMBRE",
)
PARTICLES = {"DE", "DEL", "LA", "LAS", "LOS", "Y"}
NBSP = "\u00a0"


class PayrollInputError(ValueError):
    pass


class WordUnavailableError(RuntimeError):
    pass


@dataclass
class PayrollPerson:
    excel_row: int
    unit: str
    regimen: str
    dni: str
    paternal: str = ""
    maternal: str = ""
    names: str = ""
    full_name: str = ""
    amount: Decimal = Decimal("0")
    identifier: str = ""
    contract_date: str = ""
    installments_paid: Decimal = Decimal("0")
    installments_total: Decimal = Decimal("0")
    pension: Decimal = Decimal("0")
    discount: Decimal = Decimal("0")
    pension_total: Decimal = Decimal("0")
    contract: str = ""


@dataclass
class PayrollGroup:
    unit: str
    regimen: str
    people: list[PayrollPerson] = field(default_factory=list)
    letter_number: str = ""
    reported_total: Decimal | None = None

    @property
    def total(self) -> Decimal:
        return sum((person.amount for person in self.people), Decimal("0"))


MCT_COLUMNS = (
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
)


@dataclass
class PayrollMctGroup:
    unit: str
    plan_type: str
    period: str
    company: str
    casillero: str
    rows: list[tuple[Any, ...]] = field(default_factory=list)


@dataclass
class PayrollWorkbook:
    letter_groups: list[PayrollGroup]
    prn_groups: list[PayrollGroup]
    warnings: list[str]
    skipped_rows: int
    mct_groups: list[PayrollMctGroup] = field(default_factory=list)
    has_prn_sheet: bool = True


def normalize(value: Any) -> str:
    text = unicodedata.normalize("NFD", str(value or ""))
    text = "".join(char for char in text if unicodedata.category(char) != "Mn")
    return re.sub(r"[\s._,\-°º]+", "", text).upper()


def regimen_key(value: Any) -> str:
    normalized = normalize(value)
    if "CAS" in normalized:
        return "CAS"
    if "SERUM" in normalized:
        return "SERUMS"
    if "NOM" in normalized:
        return "NOM"
    return ""


def text_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y/%m/%d")
    return str(value).replace(NBSP, " ").strip()


def _decimal(value: Any, row: int, column: str) -> Decimal:
    if value in (None, ""):
        return Decimal("0")
    if isinstance(value, bool):
        raise PayrollInputError(f"Fila {row}: {column} debe ser numérico.")
    if isinstance(value, (int, float, Decimal)):
        raw = str(value)
    else:
        raw = str(value).replace("S/.", "").replace("S/", "")
        raw = raw.replace(NBSP, "").replace(" ", "").replace(",", "")
    try:
        amount = Decimal(raw)
    except InvalidOperation as exc:
        raise PayrollInputError(f"Fila {row}: {column} tiene un valor no numérico.") from exc
    if not amount.is_finite():
        raise PayrollInputError(f"Fila {row}: {column} debe ser un valor finito.")
    return amount


def _row_group(unit: Any, regimen: Any, row_number: int) -> tuple[str, str, str]:
    unit_text = text_value(unit)
    regimen_text = text_value(regimen).upper()
    canonical_regimen = regimen_key(regimen_text)
    if not unit_text:
        raise PayrollInputError(f"Fila {row_number}: falta la unidad ejecutora.")
    if not canonical_regimen:
        raise PayrollInputError(
            f"Fila {row_number}: el régimen debe ser CAS, NOMBRADO o SERUMS."
        )
    return unit_text, regimen_text, canonical_regimen


def _column_map(sheet, required: tuple[str, ...]) -> dict[str, int]:
    try:
        headers = next(sheet.iter_rows(min_row=1, max_row=1, values_only=True))
    except StopIteration as exc:
        raise PayrollInputError(f"La hoja «{sheet.title}» está vacía.") from exc
    columns = {normalize(value): index for index, value in enumerate(headers) if value}
    missing = [name for name in required if normalize(name) not in columns]
    if missing:
        raise PayrollInputError(
            f"La hoja «{sheet.title}» no tiene las columnas requeridas: "
            + ", ".join(missing)
        )
    return {name: columns[normalize(name)] for name in required}


def _cell(row: tuple[Any, ...], columns: dict[str, int], name: str) -> Any:
    index = columns[name]
    return row[index] if index < len(row) else None


def _dni(value: Any) -> str:
    dni = text_value(value)
    if dni.isdigit() and len(dni) < 8:
        return dni.zfill(8)
    return dni


def _read_rows(sheet, columns: dict[str, int]):
    if sheet is None:
        return
    for row_number, row in enumerate(
        sheet.iter_rows(min_row=2, values_only=True), start=2
    ):
        if not any(value not in (None, "") for value in row):
            continue
        yield row_number, row


def _mct_date(value: Any, row_number: int, warnings: list[str]) -> str:
    if isinstance(value, (datetime, date)):
        return value.strftime("%Y%m%d")
    raw = text_value(value)
    digits = re.sub(r"\D", "", raw)
    if len(digits) == 8:
        return digits
    if raw:
        warnings.append(
            f"PLANTILLA_MCT, fila {row_number}: finicre no tiene formato AAAAMMDD; "
            "se conservará como texto."
        )
    return raw


def _parse_mct_groups(
    sheet, warnings: list[str]
) -> list[PayrollMctGroup]:
    columns = _column_map(sheet, MCT_COLUMNS + ("UNIDAD EJECUTORA",))
    groups: dict[tuple[str, str, str, str, str], PayrollMctGroup] = {}
    for row_number, row in _read_rows(sheet, columns):
        unit = text_value(_cell(row, columns, "UNIDAD EJECUTORA"))
        period = text_value(_cell(row, columns, "periodo"))
        company = text_value(_cell(row, columns, "empresa"))
        plan_type = text_value(_cell(row, columns, "t_plani"))
        casillero = text_value(_cell(row, columns, "coddes"))
        if not unit:
            raise PayrollInputError(
                f"PLANTILLA_MCT, fila {row_number}: falta la unidad ejecutora."
            )
        if not re.fullmatch(r"\d{6}", period) or not 1 <= int(period[4:]) <= 12:
            raise PayrollInputError(
                f"PLANTILLA_MCT, fila {row_number}: periodo debe tener formato AAAAMM."
            )
        if not plan_type or not company or not casillero:
            raise PayrollInputError(
                f"PLANTILLA_MCT, fila {row_number}: falta tipo de planilla, empresa o casillero."
            )

        amount = _decimal(_cell(row, columns, "mtodes"), row_number, "mtodes")
        if amount < 0:
            raise PayrollInputError(
                f"PLANTILLA_MCT, fila {row_number}: mtodes no puede ser negativo."
            )
        employee_number = _dni(_cell(row, columns, "nro"))
        if not (employee_number.isdigit() and len(employee_number) == 8):
            warnings.append(
                f"PLANTILLA_MCT, fila {row_number}: nro no tiene 8 dígitos; "
                "se conservará como texto."
            )

        values: list[Any] = []
        for column in MCT_COLUMNS:
            value = _cell(row, columns, column)
            if column == "periodo":
                values.append(period)
            elif column == "empresa":
                values.append(company)
            elif column == "t_plani":
                values.append(plan_type)
            elif column == "coddes":
                values.append(casillero)
            elif column == "mtodes":
                values.append(float(amount))
            elif column == "finicre":
                values.append(_mct_date(value, row_number, warnings))
            elif column == "nro":
                values.append(employee_number)
            else:
                values.append(text_value(value))

        key = (normalize(unit), plan_type, period, company, casillero)
        group = groups.setdefault(
            key,
            PayrollMctGroup(
                unit=unit,
                plan_type=plan_type,
                period=period,
                company=company,
                casillero=casillero,
            ),
        )
        group.rows.append(tuple(values))
    return list(groups.values())


def parse_payroll_workbook(filename: str, content: bytes) -> PayrollWorkbook:
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise PayrollInputError("El archivo de datos debe ser .xlsx o .xlsm.")
    if len(content) > MAX_WORKBOOK_BYTES:
        raise PayrollInputError("El archivo de datos supera el límite de 20 MB.")
    try:
        workbook = load_workbook(
            BytesIO(content), data_only=True, read_only=True, keep_vba=False
        )
    except (BadZipFile, InvalidFileException, OSError, ValueError) as exc:
        raise PayrollInputError("No se pudo leer el libro Excel.") from exc

    try:
        sheet_names = {sheet.title.strip().upper(): sheet for sheet in workbook.worksheets}
        list_sheet = sheet_names.get("PARA LISTADO") or sheet_names.get("LISTADO")
        letter_sheet = sheet_names.get("PARA CARTA") or sheet_names.get("CARTA")
        prn_sheet = sheet_names.get("PRN Y TXT")
        mct_sheet = sheet_names.get("PLANTILLA_MCT")
        missing_sheets = []
        if list_sheet is None:
            missing_sheets.append("PARA LISTADO o LISTADO")
        if letter_sheet is None:
            missing_sheets.append("PARA CARTA o CARTA")
        if missing_sheets:
            raise PayrollInputError(
                "Faltan hojas del libro: " + ", ".join(missing_sheets) + "."
            )

        list_columns = _column_map(
            list_sheet,
            ("PATERNO", "MATERNO", "NOMBRES", "UNIDADEJECUTORA", "NRO", "REGIMEN", "MTODES"),
        )
        letter_columns = _column_map(
            letter_sheet, ("NCARTA", "ENTIDAD", "MONTO", "REGIMEN")
        )
        prn_columns = (
            _column_map(
                prn_sheet,
                (
                    "ID", "DNI", "NOMBRE", "FECHADECONTRATO", "CUOTASPAGADAS",
                    "CUOTATOTAL", "PENSION", "DESCUENTO", "PENSIONTOTAL",
                    "CONTRATO", "REGIMEN", "UNIDADEJECUTORA",
                ),
            )
            if prn_sheet is not None
            else {}
        )

        warnings: list[str] = []
        list_groups: dict[tuple[str, str], PayrollGroup] = {}
        skipped_rows = 0
        for row_number, row in _read_rows(list_sheet, list_columns):
            unit, regimen, canonical = _row_group(
                _cell(row, list_columns, "UNIDADEJECUTORA"),
                _cell(row, list_columns, "REGIMEN"),
                row_number,
            )
            dni = _dni(_cell(row, list_columns, "NRO"))
            if not (dni.isdigit() and len(dni) == 8):
                warnings.append(
                    f"Listado, fila {row_number}: el DNI no tiene 8 dígitos; "
                    "se conservará como está."
                )
            person = PayrollPerson(
                excel_row=row_number,
                unit=unit,
                regimen=regimen,
                dni=dni,
                paternal=text_value(_cell(row, list_columns, "PATERNO")),
                maternal=text_value(_cell(row, list_columns, "MATERNO")),
                names=text_value(_cell(row, list_columns, "NOMBRES")),
                amount=_decimal(_cell(row, list_columns, "MTODES"), row_number, "MTODES"),
            )
            person.full_name = " ".join(
                part for part in (person.paternal, person.maternal, person.names) if part
            )
            if not person.full_name:
                warnings.append(f"Listado, fila {row_number}: falta el nombre.")
            if person.amount < 0:
                raise PayrollInputError(
                    f"Listado, fila {row_number}: MTODES no puede ser negativo."
                )
            key = (normalize(unit), canonical)
            group = list_groups.setdefault(
                key, PayrollGroup(unit=unit, regimen=regimen)
            )
            group.people.append(person)

        carta_totals: dict[tuple[str, str], tuple[str, Decimal]] = {}
        for row_number, row in _read_rows(letter_sheet, letter_columns):
            unit, regimen, canonical = _row_group(
                _cell(row, letter_columns, "ENTIDAD"),
                _cell(row, letter_columns, "REGIMEN"),
                row_number,
            )
            key = (normalize(unit), canonical)
            if key in carta_totals:
                raise PayrollInputError(
                    f"Cartas, fila {row_number}: unidad y régimen repetidos."
                )
            carta_totals[key] = (
                text_value(_cell(row, letter_columns, "NCARTA")),
                _decimal(_cell(row, letter_columns, "MONTO"), row_number, "MONTO"),
            )

        for key, group in list_groups.items():
            carta = carta_totals.pop(key, None)
            if carta is None:
                warnings.append(
                    f"«{group.unit}» ({group.regimen}): no tiene número ni total "
                    "en la hoja PARA CARTA."
                )
            else:
                group.letter_number, group.reported_total = carta
                if abs(group.total - carta[1]) > Decimal("0.005"):
                    warnings.append(
                        f"«{group.unit}» ({group.regimen}): el total del listado "
                        f"({group.total:.2f}) no coincide con PARA CARTA ({carta[1]:.2f})."
                    )
            duplicate_count = len(group.people) - len(
                {person.dni for person in group.people}
            )
            if duplicate_count:
                warnings.append(
                    f"«{group.unit}» ({group.regimen}) tiene "
                    f"{duplicate_count} DNI repetido(s) en PARA LISTADO."
                )
        for unit_key, _ in carta_totals:
            warnings.append(
                f"PARA CARTA contiene una unidad/régimen sin registros en PARA LISTADO "
                f"(clave {unit_key})."
            )

        prn_groups: dict[tuple[str, str], PayrollGroup] = {}
        for row_number, row in _read_rows(prn_sheet, prn_columns):
            unit, regimen, canonical = _row_group(
                _cell(row, prn_columns, "UNIDADEJECUTORA"),
                _cell(row, prn_columns, "REGIMEN"),
                row_number,
            )
            dni = _dni(_cell(row, prn_columns, "DNI"))
            if not (dni.isdigit() and len(dni) == 8):
                warnings.append(
                    f"PRN/TXT, fila {row_number}: el DNI no tiene 8 dígitos; "
                    "se conservará como está."
                )
            identifier = text_value(_cell(row, prn_columns, "ID"))
            if not identifier:
                warnings.append(
                    f"PRN/TXT, fila {row_number}: falta el ID; el registro se omitió."
                )
                skipped_rows += 1
                continue
            person = PayrollPerson(
                excel_row=row_number,
                unit=unit,
                regimen=regimen,
                dni=dni,
                full_name=text_value(_cell(row, prn_columns, "NOMBRE")),
                identifier=identifier,
                contract_date=text_value(_cell(row, prn_columns, "FECHADECONTRATO")),
                installments_paid=_decimal(
                    _cell(row, prn_columns, "CUOTASPAGADAS"), row_number, "CUOTASPAGADAS"
                ),
                installments_total=_decimal(
                    _cell(row, prn_columns, "CUOTATOTAL"), row_number, "CUOTATOTAL"
                ),
                pension=_decimal(_cell(row, prn_columns, "PENSION"), row_number, "PENSION"),
                discount=_decimal(
                    _cell(row, prn_columns, "DESCUENTO"), row_number, "DESCUENTO"
                ),
                pension_total=_decimal(
                    _cell(row, prn_columns, "PENSIONTOTAL"), row_number, "PENSIONTOTAL"
                ),
                contract=text_value(_cell(row, prn_columns, "CONTRATO")),
            )
            if not person.full_name:
                warnings.append(f"PRN/TXT, fila {row_number}: falta el nombre.")
            if len(" ".join(person.full_name.split())) > W2 - 1:
                warnings.append(
                    f"PRN/TXT, fila {row_number}: el nombre supera 44 caracteres "
                    "y se ajustará para el archivo."
                )
            key = (normalize(unit), canonical)
            group = prn_groups.setdefault(
                key, PayrollGroup(unit=unit, regimen=regimen)
            )
            group.people.append(person)

        mct_groups = (
            _parse_mct_groups(mct_sheet, warnings) if mct_sheet is not None else []
        )

        if not list_groups:
            raise PayrollInputError("No hay registros en PARA LISTADO/LISTADO.")
        if prn_sheet is not None and not prn_groups and not skipped_rows:
            raise PayrollInputError("No hay registros en PRN Y TXT.")
        if prn_sheet is None:
            warnings.append(
                "La fuente no contiene la hoja PRN Y TXT; no se pueden generar esos archivos."
            )

        if prn_sheet is not None:
            list_keys = set(list_groups)
            prn_keys = set(prn_groups)
            for key in sorted(list_keys - prn_keys):
                group = list_groups[key]
                warnings.append(
                    f"«{group.unit}» ({group.regimen}) tiene listado pero no registros PRN/TXT."
                )
            for key in sorted(prn_keys - list_keys):
                group = prn_groups[key]
                warnings.append(
                    f"«{group.unit}» ({group.regimen}) tiene registros PRN/TXT "
                    "pero no listado para carta."
                )
            for group in prn_groups.values():
                duplicate_count = len(group.people) - len(
                    {person.dni for person in group.people}
                )
                if duplicate_count:
                    warnings.append(
                        f"«{group.unit}» ({group.regimen}) tiene "
                        f"{duplicate_count} DNI repetido(s) en PRN/TXT."
                    )

            listed_identities: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
            prn_identities: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
            for group in list_groups.values():
                canonical = regimen_key(group.regimen)
                for person in group.people:
                    listed_identities[person.dni].add(
                        (normalize(person.full_name), normalize(group.unit), canonical)
                    )
            for group in prn_groups.values():
                canonical = regimen_key(group.regimen)
                for person in group.people:
                    prn_identities[person.dni].add(
                        (normalize(person.full_name), normalize(group.unit), canonical)
                    )
            listed_dnis = set(listed_identities)
            prn_dnis = set(prn_identities)
            mismatched_dnis = sum(
                not (listed_identities[dni] & prn_identities[dni])
                for dni in listed_dnis & prn_dnis
            )
            only_listed = len(listed_dnis - prn_dnis)
            only_prn = len(prn_dnis - listed_dnis)
            if only_listed or only_prn or mismatched_dnis:
                warnings.append(
                    "Las hojas PARA LISTADO y PRN Y TXT difieren: "
                    f"{only_listed} DNI del listado no aparecen en PRN/TXT, "
                    f"{only_prn} DNI de PRN/TXT no aparecen en el listado y "
                    f"{mismatched_dnis} DNI tienen nombre, unidad o régimen distinto. "
                    "Se procesan por separado y no se corrigen automáticamente."
                )

        return PayrollWorkbook(
            letter_groups=sorted(
                list_groups.values(), key=lambda group: (normalize(group.unit), group.regimen)
            ),
            prn_groups=sorted(
                prn_groups.values(), key=lambda group: (normalize(group.unit), group.regimen)
            ),
            warnings=warnings,
            skipped_rows=skipped_rows,
            mct_groups=mct_groups,
            has_prn_sheet=prn_sheet is not None,
        )
    finally:
        workbook.close()


def _round_int(value: Decimal) -> int:
    return int(value.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _amount(value: Decimal) -> str:
    return f"{value.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP):.2f}"


def _cents(value: Decimal) -> int:
    return int((value * 100).quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _pad_left(value: str, width: int) -> str:
    return (value + " " * width)[:width]


def _pad_right(value: str, width: int) -> str:
    return (" " * width + value)[-width:]


def _adjust_name(name: str, abbreviate: bool) -> str:
    name = " ".join(name.split())
    if len(name) <= W2 - 1:
        return name
    if abbreviate:
        words = name.split()
        for index in range(len(words) - 1, 0, -1):
            if words[index] in PARTICLES or len(words[index]) <= 1:
                continue
            words[index] = words[index][0]
            if len(" ".join(words)) <= W2 - 1:
                return " ".join(words)
        name = " ".join(words)
    return name[: W2 - 1].rstrip()


def _safe_filename(value: str) -> str:
    for char in '\\/:*?"<>|':
        value = value.replace(char, "-")
    return value.strip(" .")[:100].rstrip(" .") or "archivo"


def mct_archive_path(group: PayrollMctGroup) -> str:
    filename = (
        f"{group.plan_type}{group.period[2:]}{group.company}.{group.casillero}.xlsx"
    )
    return f"{_safe_filename(group.unit)}/{_safe_filename(filename)}"


def _build_mct_excel(group: PayrollMctGroup) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "PLANTILLA_MCT"
    sheet.append(MCT_COLUMNS)
    for cell in sheet[1]:
        cell.font = Font(bold=True)
        cell.fill = PatternFill(fill_type="solid", fgColor="D3D3D3")

    column_widths = {
        "A": 9,
        "B": 9,
        "C": 9,
        "D": 9,
        "E": 9,
        "F": 9,
        "G": 9,
        "H": 9,
        "I": 12,
        "J": 14,
        "K": 23,
        "L": 10,
        "M": 10,
        "N": 10,
        "O": 10,
    }
    for column, width in column_widths.items():
        sheet.column_dimensions[column].width = width

    for row_values in group.rows:
        row_number = sheet.max_row + 1
        for column_number, value in enumerate(row_values, start=1):
            cell = sheet.cell(row=row_number, column=column_number)
            if column_number == MCT_COLUMNS.index("mtodes") + 1:
                cell.value = value
                cell.number_format = "0.00"
            else:
                cell.value = str(value)
                cell.data_type = "s"
                cell.number_format = "@"

    output = BytesIO()
    workbook.save(output)
    return output.getvalue()


def _prn_line(person: PayrollPerson, abbreviate: bool) -> tuple[str, str]:
    name = _adjust_name(person.full_name, abbreviate)
    identity = person.identifier + person.dni
    prn = (
        _pad_left(identity, W1)
        + _pad_left(name, W2)
        + _pad_left(person.contract_date, W3)
        + _pad_right(str(_round_int(person.installments_paid)), W4)
        + _pad_right(str(_round_int(person.installments_total)), W5)
        + _pad_right(_amount(person.pension), W6)
        + _pad_right(_amount(person.discount), W7)
        + _pad_right(_amount(person.pension_total), W8)
        + person.contract
    )
    txt = (
        _pad_left(identity, W1)
        + _pad_left(name, W2)
        + _pad_right(str(_cents(person.pension)), WT)
    )
    return prn, txt


def _safe_word_name(value: str) -> str:
    value = value.strip()
    for char in '\\/:*?"<>|':
        value = value.replace(char, "-")
    return value.rstrip(". ")[:120].rstrip(". ") or "Carta"


def _build_word_archive(
    workbook: PayrollWorkbook,
    letter_template: tuple[str, bytes],
    list_template: tuple[str, bytes] | None,
    period: str,
    output_format: str,
    include_list: bool,
    abbreviate_names: bool,
    replace_bare_period: bool,
    on_letter_generated: Callable[[int, int], None] | None = None,
) -> dict[str, bytes]:
    letter_extension = Path(letter_template[0]).suffix.lower()
    if letter_extension not in {".doc", ".docx"}:
        raise PayrollInputError("La plantilla de carta debe ser .doc o .docx.")
    if include_list:
        if list_template is None:
            raise PayrollInputError("Falta la plantilla del listado.")
        if Path(list_template[0]).suffix.lower() not in {".doc", ".docx"}:
            raise PayrollInputError("La plantilla del listado debe ser .doc o .docx.")

    try:
        import pythoncom
        import win32com.client
    except ImportError as exc:
        raise WordUnavailableError(
            "La generación de cartas requiere Microsoft Word y pywin32 en Windows."
        ) from exc

    pythoncom.CoInitialize()
    engine = None
    try:
        try:
            engine = _WordEngine(win32com.client)
        except Exception as exc:
            raise WordUnavailableError(
                "Microsoft Word no está disponible en este servidor."
            ) from exc
        with tempfile.TemporaryDirectory(prefix="cobranzas-planillas-") as directory:
            letter_path = Path(directory) / ("carta" + letter_extension)
            letter_path.write_bytes(letter_template[1])
            list_path = None
            if include_list and list_template is not None:
                list_path = Path(directory) / ("listado" + Path(list_template[0]).suffix.lower())
                list_path.write_bytes(list_template[1])

            generated: dict[str, bytes] = {}
            for index, group in enumerate(workbook.letter_groups, start=1):
                output_extension = ".pdf" if output_format == "PDF" else ".docx"
                if group.letter_number:
                    basename = (
                        f"{group.letter_number.split('/')[-1].strip()} - {group.unit} - "
                        f"{group.regimen}"
                    )
                else:
                    basename = f"{group.unit}_{group.regimen}"
                output_name = _safe_word_name(basename) + output_extension
                archive_path = f"{_safe_filename(group.unit)}/{output_name}"
                output_path = Path(directory) / output_name
                suffix = 1
                while archive_path.lower() in {name.lower() for name in generated}:
                    suffix += 1
                    output_name = f"{_safe_word_name(basename)} ({suffix}){output_extension}"
                    archive_path = f"{_safe_filename(group.unit)}/{output_name}"
                    output_path = Path(directory) / output_name

                total = "S/" + NBSP + f"{group.total:,.2f}"
                rows = [
                    {
                        "n": str(index),
                        "pat": person.paternal,
                        "mat": person.maternal,
                        "nom": person.names,
                        "full": person.full_name,
                        "dni": person.dni,
                        "monto": "S/" + NBSP + f"{person.amount:,.2f}",
                    }
                    for index, person in enumerate(group.people, start=1)
                ]
                engine.generate_letter(
                    str(letter_path),
                    str(list_path) if list_path else None,
                    str(output_path),
                    output_format,
                    group.unit.upper(),
                    group.regimen,
                    period,
                    total,
                    rows,
                    replace_bare_period,
                    group.letter_number,
                )
                generated[archive_path] = output_path.read_bytes()
                if on_letter_generated is not None:
                    on_letter_generated(index, len(workbook.letter_groups))
            return generated
    finally:
        if engine is not None:
            engine.close()
        pythoncom.CoUninitialize()


def generate_payroll_archive(
    workbook: PayrollWorkbook,
    letter_template: tuple[str, bytes] | None,
    list_template: tuple[str, bytes] | None,
    period: str,
    include_prn: bool,
    include_txt: bool,
    include_letters: bool,
    output_format: str,
    include_list: bool,
    abbreviate_names: bool = True,
    replace_bare_period: bool = True,
    progress_callback: Callable[[int, int, str], None] | None = None,
    include_mct: bool = False,
) -> bytes:
    if not (include_prn or include_txt or include_letters or include_mct):
        raise PayrollInputError("Selecciona al menos un tipo de archivo para generar.")
    if include_letters and letter_template is None:
        raise PayrollInputError("Falta la plantilla de carta.")
    if output_format not in {"PDF", "WORD"}:
        raise PayrollInputError("El formato de carta debe ser PDF o WORD.")
    if (include_prn or include_txt) and not workbook.has_prn_sheet:
        raise PayrollInputError(
            "La fuente no contiene PRN Y TXT; desmarca esas salidas para continuar."
        )
    if include_mct and not workbook.mct_groups:
        raise PayrollInputError(
            "No se encontraron registros en la hoja PLANTILLA_MCT."
        )

    prn_file_groups = [
        (group, identifier)
        for group in workbook.prn_groups
        for identifier in {person.identifier for person in group.people}
    ]
    prn_txt_output_count = len(prn_file_groups) * (
        int(include_prn) + int(include_txt)
    )
    output_count = prn_txt_output_count + (
        len(workbook.letter_groups) if include_letters else 0
    ) + (len(workbook.mct_groups) if include_mct else 0)
    total_steps = output_count * 2 + 1
    completed_steps = 0

    def advance(message: str) -> None:
        nonlocal completed_steps
        completed_steps += 1
        if progress_callback is not None:
            progress_callback(completed_steps, total_steps, message)

    if progress_callback is not None:
        progress_callback(0, total_steps, "Preparando los archivos...")

    files: dict[str, bytes] = {}
    prn_txt_completed = 0
    if include_prn or include_txt:
        for group in workbook.prn_groups:
            by_identifier: dict[str, list[PayrollPerson]] = defaultdict(list)
            for person in group.people:
                by_identifier[person.identifier].append(person)
            for identifier, people in by_identifier.items():
                base = _safe_filename(f"{identifier} {regimen_key(group.regimen)}")
                folder = _safe_filename(group.unit) + "/"
                prn_lines: list[str] = []
                txt_lines: list[str] = []
                for person in people:
                    prn_line, txt_line = _prn_line(person, abbreviate_names)
                    prn_lines.append(prn_line)
                    txt_lines.append(txt_line)
                if include_prn:
                    files[folder + base + ".prn"] = (
                        ("\r\n".join(prn_lines) + "\r\n").encode("cp1252", errors="replace")
                    )
                    prn_txt_completed += 1
                    advance(
                        f"Generando PRN/TXT {prn_txt_completed} de {prn_txt_output_count}"
                    )
                if include_txt:
                    files[folder + base + ".txt"] = (
                        ("\r\n".join(txt_lines) + "\r\n").encode("cp1252", errors="replace")
                    )
                    prn_txt_completed += 1
                    advance(
                        f"Generando PRN/TXT {prn_txt_completed} de {prn_txt_output_count}"
                    )

    if include_mct:
        for index, group in enumerate(workbook.mct_groups, start=1):
            archive_path = mct_archive_path(group)
            if archive_path in files:
                raise PayrollInputError(
                    "Dos salidas MCT generan el mismo nombre de archivo; "
                    "revisa empresa, unidad y casillero."
                )
            files[archive_path] = _build_mct_excel(group)
            advance(f"Generando Excel MCT {index} de {len(workbook.mct_groups)}")

    if include_letters:
        if letter_template is None:
            raise PayrollInputError("Falta la plantilla de carta.")
        files.update(
            _build_word_archive(
                workbook,
                letter_template,
                list_template,
                period,
                output_format,
                include_list,
                abbreviate_names,
                replace_bare_period,
                lambda index, total: advance(
                    f"Generando carta {index} de {total}"
                ),
            )
        )

    output = BytesIO()
    with ZipFile(output, "w", compression=ZIP_DEFLATED) as archive:
        for index, (path, content) in enumerate(files.items(), start=1):
            archive.writestr(path, content)
            advance(f"Empaquetando ZIP {index} de {len(files)}")
    advance("Paquete listo")
    return output.getvalue()


class _WordEngine:
    def __init__(self, client):
        self.app = client.DispatchEx("Word.Application")
        self.app.Visible = False
        self.app.DisplayAlerts = 0
        self.app.AutomationSecurity = 3

    def close(self) -> None:
        try:
            self.app.Quit(0)
        except Exception:
            logger.exception("No se pudo cerrar la instancia de Microsoft Word")

    @staticmethod
    def _story_ranges(document):
        for story in document.StoryRanges:
            current = story
            while current is not None:
                yield current
                try:
                    current = current.NextStoryRange
                except Exception:
                    current = None

    def _open(self, path: str):
        return self.app.Documents.Open(
            FileName=path,
            ReadOnly=True,
            AddToRecentFiles=False,
            Visible=False,
        )

    @staticmethod
    def _find(
        story,
        find_text: str,
        replacement: str,
        whole_word: bool = False,
        match_case: bool = False,
    ):
        finder = story.Duplicate.Find
        finder.ClearFormatting()
        finder.Replacement.ClearFormatting()
        finder.Execute(
            FindText=find_text,
            MatchCase=match_case,
            MatchWholeWord=whole_word,
            MatchWildcards=False,
            MatchSoundsLike=False,
            MatchAllWordForms=False,
            Forward=True,
            Wrap=0,
            Format=False,
            ReplaceWith=replacement,
            Replace=2,
        )

    def _replace(self, document, unit, regimen, period, total, bare, letter_number):
        replacements = [
            ("[[ENTIDAD]]", unit),
            ("«UNIDAD_EJECUTORA»", unit),
            ("<<UNIDAD_EJECUTORA>>", unit),
            (
                "[[REGIMENES]]",
                regimen
                + ("S" if regimen.endswith(("A", "E", "I", "O", "U")) else "ES"),
            ),
            ("[[REGIMEN]]", regimen),
            ("«REGIMEN»", regimen),
            ("[[PERIODO]]", period),
            ("«PERIODO»", period),
            ("<<PERIODO>>", period),
            ("{{PERIODO}}", period),
            ("[[NCARTA]]", letter_number),
            ("«NCARTA»", letter_number),
            ("<<NCARTA>>", letter_number),
            ("[[TOTAL]]", total),
        ]
        for story in self._story_ranges(document):
            for index in range(story.Fields.Count, 0, -1):
                field_item = story.Fields.Item(index)
                if field_item.Type != 59:
                    continue
                code = normalize(field_item.Code.Text)
                if "EJECUTORA" in code or "ENTIDAD" in code:
                    field_item.Result.Text = unit
                    field_item.Unlink()
                elif "REGIMEN" in code and regimen:
                    field_item.Result.Text = regimen
                    field_item.Unlink()
                elif "NCARTA" in code and letter_number:
                    field_item.Result.Text = letter_number
                    field_item.Unlink()
                elif "MONTO" in code:
                    field_item.Result.Text = total
                    field_item.Unlink()
                elif "PERIODO" in code:
                    field_item.Result.Text = period
                    field_item.Unlink()
            for source, target in replacements:
                self._find(story, source, target)
            month_year = re.compile(
                r"\b(?:" + "|".join(MONTHS) + r")\s+\d{4}\b",
                flags=re.IGNORECASE,
            )
            for match in reversed(list(month_year.finditer(story.Text or ""))):
                self._find(story, match.group(0), period)
            if bare:
                self._find(story, "PERIODO", period, whole_word=True, match_case=True)

    @staticmethod
    def _clean_cell(value: str) -> str:
        return (value or "").replace("\r", "").replace("\x07", "").strip()

    def _fill_table(self, table, rows, total):
        roles = []
        for column in range(1, table.Columns.Count + 1):
            heading = normalize(self._clean_cell(table.Cell(1, column).Range.Text))
            if any(term in heading for term in ("APELLIDOSYNOMBRE", "NOMBRECOMPLETO")):
                role = "full"
            elif "PATERNO" in heading or heading in {"APELL1", "APELLIDO1"}:
                role = "pat"
            elif "MATERNO" in heading or heading in {"APELL2", "APELLIDO2"}:
                role = "mat"
            elif heading in {"NOMBRES", "NOMBRE"}:
                role = "nom"
            elif "DNI" in heading or "DOCUMENTO" in heading:
                role = "dni"
            elif any(term in heading for term in ("CUOTA", "MONTO", "IMPORTE", "DESCUENTO")):
                role = "monto"
            elif heading in {"N", "NRO", "ITEM", "NUM", "NUMERO", "NO"}:
                role = "n"
            else:
                role = None
            roles.append(role)
        if "monto" not in roles:
            raise PayrollInputError("La tabla del listado no tiene columna CUOTA o MONTO.")

        while table.Rows.Count < len(rows) + 1:
            table.Rows.Add()
        while table.Rows.Count > len(rows) + 1:
            table.Rows.Item(table.Rows.Count).Delete()
        table.Rows.Item(1).HeadingFormat = True
        for index, values in enumerate(rows, start=2):
            for column, role in enumerate(roles, start=1):
                if role:
                    table.Cell(index, column).Range.Text = values.get(role, "")

        total_row = table.Rows.Add()
        amount_column = roles.index("monto") + 1
        total_cell = total_row.Cells.Item(amount_column)
        total_cell.Range.Text = total
        total_cell.Range.Font.Bold = True
        total_cell.Range.ParagraphFormat.Alignment = 1
        for column in range(1, len(roles) + 1):
            if column != amount_column:
                total_row.Cells.Item(column).Borders.Enable = False
        total_cell.Borders.Enable = True
        total_row.AllowBreakAcrossPages = False

    @staticmethod
    def _append_document(destination, source):
        end = destination.Content
        end.Collapse(0)
        end.InsertBreak(2)
        paragraph = destination.Sections.Item(
            destination.Sections.Count
        ).Range.Paragraphs.Last
        if not paragraph.Range.Text.replace("\r", "").strip():
            paragraph.Range.Font.Size = 1
            paragraph.SpaceBefore = 0
            paragraph.SpaceAfter = 0
            paragraph.LineSpacingRule = 4
            paragraph.LineSpacing = 1
        end = destination.Content
        end.Collapse(0)
        end.FormattedText = source.Content.FormattedText
        destination_section = destination.Sections.Item(destination.Sections.Count)
        source_section = source.Sections.Item(1)
        for prop in (
            "DifferentFirstPageHeaderFooter", "TopMargin", "BottomMargin",
            "LeftMargin", "RightMargin", "HeaderDistance", "FooterDistance",
        ):
            setattr(destination_section.PageSetup, prop, getattr(source_section.PageSetup, prop))
        for index in range(1, 4):
            header = destination_section.Headers.Item(index)
            footer = destination_section.Footers.Item(index)
            header.LinkToPrevious = False
            footer.LinkToPrevious = False
            if source_section.Headers.Item(index).Exists:
                header.Range.FormattedText = source_section.Headers.Item(index).Range.FormattedText
            if source_section.Footers.Item(index).Exists:
                footer.Range.FormattedText = source_section.Footers.Item(index).Range.FormattedText

    def generate_letter(
        self, letter_path, list_path, output_path, output_format,
        unit, regimen, period, total, rows, bare, letter_number,
    ):
        document = self._open(letter_path)
        try:
            self._replace(document, unit, regimen, period, total, bare, letter_number)
            if list_path:
                listing = self._open(list_path)
                try:
                    self._replace(listing, unit, regimen, period, total, bare, letter_number)
                    if listing.Tables.Count == 0:
                        raise PayrollInputError("La plantilla del listado no contiene una tabla.")
                    self._fill_table(listing.Tables.Item(1), rows, total)
                    self._append_document(document, listing)
                finally:
                    listing.Close(0)
            if output_format == "PDF":
                document.ExportAsFixedFormat(
                    OutputFileName=output_path,
                    ExportFormat=17,
                    OpenAfterExport=False,
                    OptimizeFor=0,
                    Range=0,
                )
            else:
                document.SaveAs2(FileName=output_path, FileFormat=16)
        finally:
            document.Close(0)


def period_label(period: str) -> str:
    year, month = period.split("-")
    return f"{MONTHS[int(month) - 1]} {year}"

