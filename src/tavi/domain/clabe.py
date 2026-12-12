from __future__ import annotations

import re

from tavi.domain.errors import ValidationError

_CLABE_WEIGHTS: tuple[int, ...] = (3, 7, 1)
_RFC_RE = re.compile(r"^[A-ZÑ&]{3,4}\d{6}[A-Z0-9]{3}$")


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
