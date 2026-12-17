import re


_COMPACT_PERIOD = re.compile(r"^[0-9]{4}(0[1-9]|1[0-2])$")
_NORMALIZED_PERIOD = re.compile(r"^[0-9]{4}-(0[1-9]|1[0-2])$")


def normalize_period(value: str) -> str | None:
    period = value.strip()
    if _COMPACT_PERIOD.fullmatch(period):
        return f"{period[:4]}-{period[4:]}"
    if _NORMALIZED_PERIOD.fullmatch(period):
        return period
    return None
