from __future__ import annotations

import difflib
import io
import re
import zipfile
from dataclasses import dataclass
from pathlib import PurePosixPath
from typing import Any

from openpyxl import load_workbook

from app.payroll_generation import normalize

MAX_RECIPIENTS_FILE_BYTES = 2 * 1024 * 1024
MAX_CONTACTS_FILE_BYTES = 15 * 1024 * 1024
EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}",
    re.IGNORECASE,
)
EMAIL_HEADERS = {
    "UE",
    "ENTIDAD",
    "UNIDADEJECUTORA",
    "UNIDADEJECUTOR",
    "NOMBREDEENTIDAD",
}
ENTITY_QUOTES = str.maketrans("", "", "\"'“”‘’")


def _empty_email_archive() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w"):
        pass
    return buffer.getvalue()


EMPTY_EMAIL_ARCHIVE = _empty_email_archive()
FILE_TYPE_EXTENSIONS = {
    "prn": {".prn"},
    "pdf": {".pdf"},
    "word": {".doc", ".docx"},
    "txt": {".txt"},
    "xlsx": {".xlsx"},
}


class EmailInputError(ValueError):
    pass


@dataclass
class EmailPreviewItem:
    entity: str
    entity_key: str
    recipients: list[str]
    attachment_paths: list[str]
    attachment_names: list[str]
    attachment_bytes: int
    errors: list[str]
    warnings: list[str]
    already_sent_at: str | None
    included: bool
    suggestion: str | None = None


def normalize_entity(value: Any) -> str:
    return normalize(value).translate(ENTITY_QUOTES)


def _email_addresses(value: Any) -> list[str]:
    if value is None:
        return []
    addresses = []
    seen = set()
    for address in EMAIL_RE.findall(str(value)):
        key = address.lower()
        if key not in seen:
            addresses.append(address)
            seen.add(key)
    return addresses


def parse_entity_list(filename: str, content: bytes) -> tuple[list[str], int]:
    if not filename.lower().endswith(".txt"):
        raise EmailInputError("La lista de entidades debe ser un archivo .txt.")
    if len(content) > MAX_RECIPIENTS_FILE_BYTES:
        raise EmailInputError("El TXT supera el límite de 2 MB.")
    try:
        text = content.decode("utf-8-sig")
    except UnicodeDecodeError:
        try:
            text = content.decode("cp1252")
        except UnicodeDecodeError as exc:
            raise EmailInputError("No se pudo leer el TXT como UTF-8 o Windows-1252.") from exc

    entities = []
    seen = set()
    duplicates = 0
    for line in text.splitlines():
        entity = line.strip().strip('"').strip()
        if not entity:
            continue
        key = normalize_entity(entity)
        if not key:
            continue
        if key in seen:
            duplicates += 1
            continue
        seen.add(key)
        entities.append(entity)
    if not entities:
        raise EmailInputError("El TXT no contiene entidades.")
    return entities, duplicates


def list_contact_sheets(filename: str, content: bytes) -> list[str]:
    if not filename.lower().endswith((".xlsx", ".xlsm")):
        raise EmailInputError("El archivo de contactos debe ser .xlsx o .xlsm.")
    if len(content) > MAX_CONTACTS_FILE_BYTES:
        raise EmailInputError("El Excel de contactos supera el límite de 15 MB.")
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise EmailInputError(f"No se pudo abrir el Excel de contactos: {exc}") from exc
    try:
        return list(workbook.sheetnames)
    finally:
        workbook.close()


def parse_contact_workbook(content: bytes, sheet_name: str) -> dict[str, dict[str, Any]]:
    try:
        workbook = load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    except Exception as exc:
        raise EmailInputError(f"No se pudo abrir el Excel de contactos: {exc}") from exc
    try:
        if sheet_name not in workbook.sheetnames:
            raise EmailInputError(f"No existe la hoja de contactos '{sheet_name}'.")
        worksheet = workbook[sheet_name]
        contacts: dict[str, dict[str, Any]] = {}
        for row_number, row in enumerate(worksheet.iter_rows(values_only=True), start=1):
            if not row or row[0] is None:
                continue
            entity = str(row[0]).strip()
            key = normalize_entity(entity)
            if not key:
                continue
            if row_number == 1 and key in EMAIL_HEADERS:
                continue
            addresses = []
            seen = set()
            for value in row[1:]:
                for address in _email_addresses(value):
                    address_key = address.lower()
                    if address_key not in seen:
                        addresses.append(address)
                        seen.add(address_key)
            entry = contacts.setdefault(key, {"entity": entity, "recipients": []})
            existing = {address.lower() for address in entry["recipients"]}
            entry["recipients"].extend(
                address for address in addresses if address.lower() not in existing
            )
        return contacts
    finally:
        workbook.close()


def generated_entities(archive: bytes) -> list[str]:
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            folders = {}
            for filename in bundle.namelist():
                path = PurePosixPath(filename)
                if len(path.parts) < 2 or filename.endswith("/"):
                    continue
                entity = path.parts[0]
                key = normalize_entity(entity)
                if key:
                    folders.setdefault(key, entity)
            return sorted(folders.values(), key=normalize_entity)
    except zipfile.BadZipFile as exc:
        raise EmailInputError("El ZIP generado ya no está disponible o está dañado.") from exc


def build_email_preview(
    *,
    archive: bytes,
    entities: list[str] | None,
    contacts: dict[str, dict[str, Any]],
    attachment_types: list[str],
    no_attachments: bool,
    sent_history: dict[str, str],
) -> list[EmailPreviewItem]:
    allowed_types = set(FILE_TYPE_EXTENSIONS)
    selected_types = set(attachment_types)
    unknown_types = selected_types - allowed_types
    if unknown_types:
        raise EmailInputError(
            "Tipos de adjunto no válidos: " + ", ".join(sorted(unknown_types))
        )
    if not no_attachments and not selected_types:
        raise EmailInputError("Selecciona al menos un tipo de adjunto o activa 'Sin adjuntos'.")

    if entities is None:
        entities = generated_entities(archive)
    if not entities:
        raise EmailInputError("No se encontraron entidades para revisar.")

    try:
        bundle = zipfile.ZipFile(io.BytesIO(archive))
    except zipfile.BadZipFile as exc:
        raise EmailInputError("El ZIP generado ya no está disponible o está dañado.") from exc

    with bundle:
        filenames = [name for name in bundle.namelist() if not name.endswith("/")]
        folders_by_key: dict[str, set[str]] = {}
        for filename in filenames:
            path = PurePosixPath(filename)
            if len(path.parts) >= 2:
                folders_by_key.setdefault(normalize_entity(path.parts[0]), set()).add(path.parts[0])

        items = []
        seen_entities = set()
        contact_keys = list(contacts.keys())
        for entity in entities:
            entity_key = normalize_entity(entity)
            if not entity_key or entity_key in seen_entities:
                continue
            seen_entities.add(entity_key)
            contact = contacts.get(entity_key)
            recipients = list(contact["recipients"]) if contact else []
            errors = []
            warnings = []
            if not recipients:
                errors.append("No se encontraron correos para esta entidad.")
            if contact is None and contact_keys:
                matches = difflib.get_close_matches(entity_key, contact_keys, n=1, cutoff=0.72)
                suggestion = contacts[matches[0]]["entity"] if matches else None
            else:
                suggestion = None

            attachment_paths = []
            attachment_names = []
            total_bytes = 0
            if not no_attachments:
                matching_folders = folders_by_key.get(entity_key, set())
                if not matching_folders:
                    errors.append("No existe una carpeta de archivos para esta entidad.")
                elif len(matching_folders) > 1:
                    errors.append("Hay varias carpetas que coinciden con esta entidad.")
                else:
                    allowed_extensions = set()
                    for attachment_type in selected_types:
                        allowed_extensions.update(FILE_TYPE_EXTENSIONS[attachment_type])
                    for filename in filenames:
                        path = PurePosixPath(filename)
                        if (
                            len(path.parts) == 2
                            and normalize_entity(path.parts[0]) == entity_key
                            and path.suffix.lower() in allowed_extensions
                        ):
                            attachment_paths.append(filename)
                            attachment_names.append(path.name)
                            total_bytes += bundle.getinfo(filename).file_size
                    if not attachment_paths:
                        errors.append("No se encontraron archivos de los tipos seleccionados.")
                    missing_types = []
                    for attachment_type in sorted(selected_types):
                        extensions = FILE_TYPE_EXTENSIONS[attachment_type]
                        if not any(
                            PurePosixPath(name).suffix.lower() in extensions
                            for name in attachment_paths
                        ):
                            missing_types.append(attachment_type)
                    if missing_types and attachment_paths:
                        warnings.append(
                            "No hay archivos de tipo: " + ", ".join(missing_types) + "."
                        )
                    if total_bytes > 20 * 1024 * 1024:
                        warnings.append("Los adjuntos superan 20 MB; Outlook podría rechazarlos.")

            history_entry = sent_history.get(entity_key)
            already_sent_at = None
            if history_entry:
                status, separator, timestamp = history_entry.partition("|")
                already_sent_at = timestamp if separator else history_entry
                if status == "PENDIENTE":
                    warnings.append(
                        "Existe un envío pendiente o con resultado incierto; no se duplicará automáticamente."
                    )
                else:
                    warnings.append(
                        f"Ya se registró un envío para este periodo ({already_sent_at})."
                    )
            items.append(
                EmailPreviewItem(
                    entity=entity,
                    entity_key=entity_key,
                    recipients=recipients,
                    attachment_paths=attachment_paths,
                    attachment_names=attachment_names,
                    attachment_bytes=total_bytes,
                    errors=errors,
                    warnings=warnings,
                    already_sent_at=already_sent_at,
                    included=not errors and not already_sent_at,
                    suggestion=suggestion,
                )
            )
    return items
