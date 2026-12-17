import pytest

from app.periods import normalize_period


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("202612", "2026-12"),
        ("2026-12", "2026-12"),
        (" 202601 ", "2026-01"),
        ("202600", None),
        ("2026-13", None),
        ("2026/12", None),
    ],
)
def test_normalize_period_accepts_supported_formats_only(value, expected):
    assert normalize_period(value) == expected
