"""Exact rational and integer-cent helpers."""

from __future__ import annotations

from fractions import Fraction
from typing import Any, Mapping


class ApiError(Exception):
    """An error that can be safely returned to an HTTP caller."""

    def __init__(self, message: str, status: int = 400, code: str = "BAD_REQUEST", details: Any = None):
        super().__init__(message)
        self.message = message
        self.status = status
        self.code = code
        self.details = details or {}


class ConflictError(ApiError):
    def __init__(self, message: str, code: str = "CONFLICT", details: Any = None):
        super().__init__(message, 409, code, details)


class NotFoundError(ApiError):
    def __init__(self, message: str, code: str = "NOT_FOUND", details: Any = None):
        super().__init__(message, 404, code, details)


def as_cents(value: Any, field: str, *, positive: bool = True) -> int:
    """Validate an integer-cent amount.

    JSON booleans are valid Python ints but are never money amounts.
    """
    if isinstance(value, bool) or not isinstance(value, int):
        raise ApiError(f"{field} must be an integer number of cents", code="INVALID_AMOUNT")
    if positive and value <= 0:
        raise ApiError(f"{field} must be positive", code="INVALID_AMOUNT")
    if not positive and value < 0:
        raise ApiError(f"{field} must not be negative", code="INVALID_AMOUNT")
    return value


def parse_fraction(value: Any, field: str) -> Fraction:
    """Parse an exact rational supplied as a rational object or decimal string."""
    if isinstance(value, Fraction):
        return value
    if isinstance(value, int) and not isinstance(value, bool):
        return Fraction(value, 1)
    if isinstance(value, Mapping):
        num = value.get("numerator", value.get("num"))
        den = value.get("denominator", value.get("den"))
        if isinstance(num, bool) or isinstance(den, bool) or not isinstance(num, int) or not isinstance(den, int):
            raise ApiError(f"{field} rational must contain integer numerator and denominator", code="INVALID_RATIO")
        if den == 0:
            raise ApiError(f"{field} denominator must not be zero", code="INVALID_RATIO")
        return Fraction(num, den)
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ApiError(f"{field} is empty", code="INVALID_RATIO")
        try:
            # Fraction understands "1/3", "0.25", and integer strings exactly.
            return Fraction(text)
        except (ValueError, ZeroDivisionError):
            raise ApiError(f"{field} is not an exact rational: {value!r}", code="INVALID_RATIO")
    if isinstance(value, float):
        # json.loads produces float for decimal JSON numbers.  str() gives the
        # shortest decimal that round-trips, preserving fixture decimal intent.
        return Fraction(str(value))
    raise ApiError(f"{field} must be a rational string or {{numerator, denominator}}", code="INVALID_RATIO")


def fraction_dict(value: Fraction) -> dict[str, int | str]:
    return {
        "numerator": value.numerator,
        "denominator": value.denominator,
        "exact": f"{value.numerator}/{value.denominator}",
    }


def cents_to_major_string(cents: int, exponent: int = 2) -> str:
    """Format integer cents as a decimal major-unit string for display only."""
    sign = "-" if cents < 0 else ""
    amount = abs(cents)
    base = 10**exponent
    return f"{sign}{amount // base}.{amount % base:0{exponent}d}"
