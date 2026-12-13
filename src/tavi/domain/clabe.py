from __future__ import annotations

import re
from typing import Literal

from tavi.domain.errors import ValidationError

_CLABE_WEIGHTS: tuple[int, ...] = (3, 7, 1)
_RFC_RE = re.compile(r"^[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}$")
_CLABE_CANDIDATE_RE = re.compile(r"(?<!\d)(?:\d{18}|\d{2,6}(?:[\s-]\d{2,6}){2,8})(?!\d)")
_PHONE_CONTIGUOUS_RE = re.compile(r"(?<!\d)(?:\+?521?)?\d{10}(?!\d)")
_PHONE_FORMATTED_RE = re.compile(
    r"(?<!\d)(?:\+?52[\s-]?1?[\s-]?)?(?:\(\d{2,3}\)[\s-]?|\d{2,3}[\s-])"
    r"(?:\d{3,4}[\s-]?\d{4}|\d{2}[\s-]\d{2}[\s-]\d{2}[\s-]\d{2})(?!\d)"
)


def _is_18_ascii_digits(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw)
    return len(digits) == 18 and digits.isascii()


def _is_mx_phone_digits(raw: str) -> bool:
    digits = re.sub(r"\D", "", raw)
    if not digits.isascii():
        return False
    return (
        len(digits) == 10
        or (len(digits) == 12 and digits.startswith("52"))
        or (len(digits) == 13 and digits.startswith("521"))
    )


def detect_sensitive_pii(text: str) -> Literal["clabe", "phone"] | None:
    """Detect raw or formatted MX CLABE (18 digits) or MX mobile phone (10/52/521 digits)."""
    for match in _CLABE_CANDIDATE_RE.finditer(text):
        if _is_18_ascii_digits(match.group(0)):
            return "clabe"
    for pattern in (_PHONE_CONTIGUOUS_RE, _PHONE_FORMATTED_RE):
        for match in pattern.finditer(text):
            if _is_mx_phone_digits(match.group(0)):
                return "phone"
    return None


def redact_sensitive_pii(text: str) -> str:
    """Redact raw or formatted MX CLABEs and MX mobile phones before LLM/DB storage."""

    def _replace_clabe(match: re.Match[str]) -> str:
        raw = match.group(0)
        return "[CLABE_REDACTADA]" if _is_18_ascii_digits(raw) else raw

    def _replace_phone(match: re.Match[str]) -> str:
        raw = match.group(0)
        return "[TEL_REDACTADO]" if _is_mx_phone_digits(raw) else raw

    cleaned = _CLABE_CANDIDATE_RE.sub(_replace_clabe, text)
    cleaned = _PHONE_CONTIGUOUS_RE.sub(_replace_phone, cleaned)
    return _PHONE_FORMATTED_RE.sub(_replace_phone, cleaned)


def validate_mx_clabe(raw_clabe: str) -> str:
    """Validate an 18-digit Mexican CLABE using the official Banxico 3-7-1 mod-10 checksum.

    Security invariant: callers MUST NEVER persist the returned raw 18-digit CLABE in PostgreSQL,
    logs, URLs, or LLM chat histories; store only the Pey bankAccountId ULID and mask_clabe(...).
    """
    cleaned = re.sub(r"[\s-]+", "", raw_clabe.strip())
    if len(cleaned) != 18 or not cleaned.isascii() or not cleaned.isdigit():
        raise ValidationError("La CLABE debe contener exactamente 18 dígitos numéricos.")

    weighted_sum = sum(
        (int(digit) * _CLABE_WEIGHTS[idx % 3]) % 10 for idx, digit in enumerate(cleaned[:17])
    )
    expected_check = (10 - (weighted_sum % 10)) % 10
    if int(cleaned[17]) != expected_check:
        raise ValidationError(
            "El dígito verificador de la CLABE no es válido conforme a la regla de Banxico."
        )
    return cleaned


def mask_clabe(clabe_18: str) -> str:
    """Return a non-sensitive masked destination label (last 4 digits only)."""
    validated = validate_mx_clabe(clabe_18)
    return f"CLABE ****{validated[-4:]}"


def validate_optional_rfc(raw_rfc: str, *, entity: str = "PERSON") -> str | None:
    """Validate an optional Mexican RFC (12 chars for BUSINESS, 13 chars for PERSON)."""
    cleaned = raw_rfc.strip().upper()
    if not cleaned:
        return None
    expected_len = 12 if entity == "BUSINESS" else 13
    if len(cleaned) != expected_len or not _RFC_RE.fullmatch(cleaned):
        raise ValidationError(
            f"El RFC opcional debe tener {expected_len} caracteres válidos para {entity}."
        )
    return cleaned
