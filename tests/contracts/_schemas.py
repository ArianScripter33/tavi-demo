from __future__ import annotations

import re
from collections.abc import Mapping
from decimal import Decimal, InvalidOperation

SUPPORTED_CURRENCY = "MXN"

MCP_ALLOWED_TOOLS: frozenset[str] = frozenset(
    {
        "create_order",
        "create_payment_request",
        "get_payment_status",
        "list_orders",
    }
)

MCP_FORBIDDEN_TOOLS: frozenset[str] = frozenset(
    {
        "approve_payment_request",
        "confirm_payment_request",
        "credit_payment",
        "mark_paid",
        "change_bank_account",
        "simulate_payment",
        "reconcile_provider_event",
    }
)

KITCHEN_ORDER_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "order_id",
        "reference",
        "product",
        "deposit_status",
        "preparation_status",
        "ready_to_prepare",
        "updated_at",
    }
)

KITCHEN_ORDER_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "customer_alias",
        "bank_account_id",
        "clabe",
        "phone",
        "payer_name",
        "payer_account",
        "api_key",
        "api_key_id",
        "webhook_secret",
        "raw_webhook_payload",
        "review_details",
        "metadata",
    }
)

OWNER_ORDER_ALLOWED_FIELDS: frozenset[str] = frozenset(
    {
        "order_id",
        "reference",
        "customer_alias",
        "product",
        "total_cents",
        "deposit_cents",
        "deposit_applied_cents",
        "remaining_order_balance_cents",
        "deposit_status",
        "preparation_status",
        "ready_to_prepare",
        "revision",
        "delivery_date",
        "review_status",
        "updated_at",
    }
)

PROVIDER_SECRET_AND_BANK_FORBIDDEN_FIELDS: frozenset[str] = frozenset(
    {
        "api_key",
        "webhook_secret",
        "raw_webhook_payload",
        "clabe",
    }
)

REQUEST_LIFECYCLE_STATES: frozenset[str] = frozenset(
    {
        "draft",
        "awaiting_confirmation",
        "outcome_unknown",
        "requested",
        "awaiting_payment",
        "expired",
        "payment_observed",
        "reconciled",
        "fulfilled",
        "cancelled",
        "exception",
    }
)

_QUANT_TWO_DECIMALS = Decimal("0.01")
_CLABE_18_RE = re.compile(r"(?<!\d)\d{18}(?!\d)")
_PHONE_10_RE = re.compile(r"(?<!\d)\d{10}(?!\d)")
_FORBIDDEN_METADATA_KEYS: frozenset[str] = frozenset(
    {
        "api_key",
        "webhook_secret",
        "clabe",
        "phone",
        "email",
        "customer_name",
        "customer_alias",
    }
)


def is_strict_int(value: object) -> bool:
    """Return True strictly for int instances, excluding bool and float."""
    return type(value) is int


def cents_to_mxn_decimal(cents: object) -> Decimal:
    """Convert non-negative integer cents to an exact 2-decimal-place MXN Decimal."""
    if not is_strict_int(cents):
        raise TypeError(f"cents must be strict int, got {type(cents).__name__}")
    assert isinstance(cents, int)
    if cents < 0:
        raise ValueError("cents must be non-negative")
    return (Decimal(cents) / Decimal(100)).quantize(_QUANT_TWO_DECIMALS)


def mxn_decimal_to_cents(amount: object) -> int:
    """Convert an exact non-negative MXN Decimal or decimal string to integer cents."""
    if isinstance(amount, (bool, float)):
        raise TypeError(f"amount must be Decimal or str, not {type(amount).__name__}")
    if isinstance(amount, Decimal):
        dec = amount
    elif isinstance(amount, str):
        stripped = amount.strip()
        if not stripped:
            raise ValueError("amount string cannot be empty")
        try:
            dec = Decimal(stripped)
        except InvalidOperation as exc:
            raise ValueError(f"invalid decimal amount: {amount!r}") from exc
    else:
        raise TypeError(f"amount must be Decimal or str, got {type(amount).__name__}")

    if not dec.is_finite():
        raise ValueError("amount must be finite")
    if dec < 0:
        raise ValueError("amount must be non-negative")

    scaled = dec * Decimal(100)
    if scaled != scaled.to_integral_value():
        raise ValueError(f"amount has sub-cent precision: {amount!r}")
    return int(scaled)


def find_floats_in_json(obj: object, path: str = "$") -> list[str]:
    """Recursively locate any float values in a parsed JSON structure."""
    hits: list[str] = []
    if isinstance(obj, float):
        hits.append(path)
    elif isinstance(obj, Mapping):
        for key, value in obj.items():
            hits.extend(find_floats_in_json(value, f"{path}.{key}"))
    elif isinstance(obj, list):
        for idx, item in enumerate(obj):
            hits.extend(find_floats_in_json(item, f"{path}[{idx}]"))
    return hits


def validate_pey_qr_request_payload(payload: Mapping[str, object]) -> None:
    """Validate the Pey POST /codi/qr border payload per docs/CONTRACT.md."""
    amount = payload.get("amount")
    cents = mxn_decimal_to_cents(amount)
    if cents <= 0:
        raise ValueError("amount must be strictly positive")

    concept = payload.get("concept")
    if not isinstance(concept, str) or not concept.strip():
        raise ValueError("concept must be a non-empty string")
    if len(concept) > 40:
        raise ValueError("concept exceeds 40 characters")
    if "@" in concept or _CLABE_18_RE.search(concept) or _PHONE_10_RE.search(concept):
        raise ValueError("concept must not contain personal data (email, CLABE, or phone)")

    expiration = payload.get("expiration")
    if not is_strict_int(expiration):
        raise TypeError("expiration must be a strict int (seconds)")
    assert isinstance(expiration, int)
    if expiration <= 0:
        raise ValueError("expiration must be positive seconds")

    bank_account_id = payload.get("bankAccountId")
    if not isinstance(bank_account_id, str) or not bank_account_id.strip():
        raise ValueError("bankAccountId must be a non-empty string")

    metadata = payload.get("metadata")
    if not isinstance(metadata, Mapping) or not metadata:
        raise ValueError("metadata must be a non-empty mapping with an opaque identifier")
    lower_keys = {str(k).lower() for k in metadata}
    forbidden_present = lower_keys & _FORBIDDEN_METADATA_KEYS
    if forbidden_present:
        raise ValueError(f"metadata contains forbidden keys: {sorted(forbidden_present)}")


def validate_pey_qr_response_payload(payload: Mapping[str, object]) -> None:
    """Validate Pey POST /codi/qr 201 response fields required by docs/CONTRACT.md."""
    qr_id = payload.get("id")
    qr_string = payload.get("qrString")
    if not isinstance(qr_id, str) or not qr_id.strip():
        raise ValueError("response id must be a non-empty string")
    if not isinstance(qr_string, str) or not qr_string.strip():
        raise ValueError("response qrString must be a non-empty string")


def verify_pey_transaction_contract(
    tx: Mapping[str, object],
    *,
    expected_qr_id: str,
    expected_account_id: str,
    expected_amount_cents: int,
) -> tuple[bool, str]:
    """Verify GET /transaction/{id} fields against docs/CONTRACT.md reconciliation rules."""
    tx_id = tx.get("id")
    if not isinstance(tx_id, str) or not tx_id.strip():
        return False, "missing_transaction_id"
    if tx_id == expected_qr_id:
        return False, "transaction_id_equals_qr_id"

    if tx.get("status") != "PAID":
        return False, "status_not_paid"
    if tx.get("paymentMethod") != "CODI":
        return False, "payment_method_not_codi"
    if tx.get("payableType") != "API_CODI_QR":
        return False, "payable_type_not_api_codi_qr"
    if tx.get("payableId") != expected_qr_id:
        return False, "payable_id_mismatch"
    if tx.get("currency") != SUPPORTED_CURRENCY:
        return False, "currency_mismatch"
    if tx.get("bankAccountId") != expected_account_id:
        return False, "bank_account_mismatch"

    try:
        tx_amount_cents = mxn_decimal_to_cents(tx.get("amount"))
    except (TypeError, ValueError):
        return False, "invalid_amount_format"

    if tx_amount_cents != expected_amount_cents:
        return False, "amount_mismatch"

    return True, "ok"
