from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from standardwebhooks.webhooks import Webhook, WebhookVerificationError

from tavi.domain.errors import UnauthorizedError, ValidationError

_ALLOWED_WEBHOOK_FIELDS: frozenset[str] = frozenset(
    {
        "type",
        "id",
        "codiQrId",
        "codiPnId",
        "pushNotificationId",
        "transactionId",
        "apiKeyId",
        "bankAccountId",
        "codiStatus",
        "amount",
        "numRef",
        "datePaid",
    }
)


@dataclass(frozen=True)
class VerifiedWebhookEvent:
    delivery_id: str
    event_type: str
    payload_hash: str
    filtered_payload: dict[str, Any]


def verify_and_filter_pey_webhook(
    *,
    raw_body: bytes,
    headers: Mapping[str, str],
    webhook_secret: str,
    tolerance_seconds: int = 300,
    now_timestamp: int | None = None,
) -> VerifiedWebhookEvent:
    """Verify Standard Webhooks signature on raw bytes BEFORE parsing JSON, then strip PII."""
    normalized_headers = {k.lower(): v for k, v in headers.items()}
    delivery_id = normalized_headers.get("webhook-id", "").strip()
    ts_raw = normalized_headers.get("webhook-timestamp", "").strip()
    signature = normalized_headers.get("webhook-signature", "").strip()

    if not delivery_id or not ts_raw or not signature:
        raise UnauthorizedError("Missing required Standard Webhooks headers")

    try:
        ts_int = int(ts_raw)
    except ValueError as exc:
        raise UnauthorizedError("Invalid webhook-timestamp header") from exc

    current_ts = int(time.time()) if now_timestamp is None else now_timestamp
    if abs(current_ts - ts_int) > tolerance_seconds:
        raise UnauthorizedError("Webhook timestamp outside tolerance window")

    try:
        verifier = Webhook(webhook_secret)
        verifier.verify(raw_body, normalized_headers)
    except (WebhookVerificationError, ValueError) as exc:
        raise UnauthorizedError("Invalid Standard Webhooks signature") from exc

    payload_hash = hashlib.sha256(raw_body).hexdigest()
    try:
        parsed = json.loads(raw_body.decode("utf-8"), parse_float=Decimal)
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValidationError("Verified webhook body is not valid UTF-8 JSON") from exc

    if not isinstance(parsed, dict):
        raise ValidationError("Verified webhook body must be a JSON object")

    event_type = str(parsed.get("type", "")).strip()
    if not event_type:
        raise ValidationError("Verified webhook missing event type")

    # Strip payer metadata/CLABE/personal fields before persisting.
    raw_nested = parsed.get("data")
    nested_data: dict[str, Any] = raw_nested if isinstance(raw_nested, dict) else {}
    filtered: dict[str, Any] = {}
    for key in _ALLOWED_WEBHOOK_FIELDS:
        if key in parsed:
            val = parsed[key]
        elif key in nested_data:
            val = nested_data[key]
        else:
            continue
        if key == "amount" and isinstance(val, Decimal):
            val = str(val)
        filtered[key] = val
    return VerifiedWebhookEvent(
        delivery_id=delivery_id,
        event_type=event_type,
        payload_hash=payload_hash,
        filtered_payload=filtered,
    )
