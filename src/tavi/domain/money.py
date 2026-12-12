from __future__ import annotations

import re
from decimal import Decimal, InvalidOperation

from tavi.domain.errors import ValidationError

SUPPORTED_CURRENCY = "MXN"
MAX_AMOUNT_CENTS = 100_000_000_00
_TWO_DECIMALS = Decimal("0.01")
_STRICT_MXN_RE = re.compile(r"^\d{1,10}(?:\.\d{1,2})?$")


def is_strict_int(value: object) -> bool:
    return type(value) is int


def require_positive_cents(value: object, *, field_name: str = "amount_cents") -> int:
    if type(value) is not int:
        raise ValidationError(f"{field_name} must be a strict integer in cents")
    if value <= 0 or value > MAX_AMOUNT_CENTS:
        raise ValidationError(
            f"{field_name} must be strictly positive and at most {MAX_AMOUNT_CENTS} cents"
        )
    return value


def cents_to_mxn_decimal(cents: object) -> Decimal:
    if type(cents) is not int:
        raise ValidationError("cents must be a strict integer")
    if cents < 0:
        raise ValidationError("cents must be non-negative")
    return (Decimal(cents) / Decimal(100)).quantize(_TWO_DECIMALS)


def mxn_decimal_to_cents(amount: object) -> int:
    if isinstance(amount, (bool, float)):
        raise ValidationError("amount must be Decimal, int, or decimal string, never float")
    if isinstance(amount, int):
        dec = Decimal(amount)
    elif isinstance(amount, Decimal):
        dec = amount
    elif isinstance(amount, str):
        stripped = amount.strip()
        if not stripped:
            raise ValidationError("amount string cannot be empty")
        if not _STRICT_MXN_RE.fullmatch(stripped):
            raise ValidationError("invalid decimal amount format")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValidationError("invalid decimal amount") from exc
    else:
        raise ValidationError(f"unsupported amount type: {type(amount).__name__}")

    if not dec.is_finite():
        raise ValidationError("amount must be finite")
    if dec < 0:
        raise ValidationError("amount must be non-negative")

    scaled = dec * Decimal(100)
    if scaled != scaled.to_integral_value():
        raise ValidationError("amount has sub-cent precision")
    cents = int(scaled)
    if cents > MAX_AMOUNT_CENTS:
        raise ValidationError("amount exceeds maximum supported value")
    return cents
