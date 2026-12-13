from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any
from urllib.parse import quote

import httpx

from tavi.domain.errors import TransientProviderError, ValidationError
from tavi.domain.money import SUPPORTED_CURRENCY, mxn_decimal_to_cents
from tavi.pey.config import PeyIntegrationConfig

_SAFE_PROVIDER_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")


def _validate_and_quote_id(value: str, *, field_name: str) -> str:
    if not _SAFE_PROVIDER_ID_RE.match(value):
        raise ValidationError(f"Invalid {field_name} format")
    return quote(value, safe="")


@dataclass(frozen=True)
class ProviderTransactionFact:
    transaction_id: str
    payable_id: str
    payable_type: str
    payment_method: str
    status: str
    currency: str
    bank_account_id: str
    amount_cents: int


def _extract_tavi_attempt_ref(raw: Mapping[str, Any]) -> str:
    metadata = raw.get("metadata")
    if not isinstance(metadata, Mapping):
        return ""
    ext = metadata.get("externalMetadata")
    if not isinstance(ext, Mapping):
        return ""
    ref = ext.get("tavi_attempt_ref")
    return ref.strip() if isinstance(ref, str) else ""


def parse_and_verify_transaction(
    raw: Mapping[str, Any],
    *,
    expected_qr_id: str,
    expected_account_id: str,
    expected_amount_cents: int,
    verified_webhook_account_id: str | None = None,
    expected_attempt_ref: str | None = None,
    allow_default_key_null_account: bool = False,
    is_push_notification: bool = False,
) -> tuple[bool, str, ProviderTransactionFact | None]:
    """Validate GET /transaction/{id} against CONTRACT.md reconciliation rules."""
    tx_id = str(raw.get("id", "")).strip()
    payable_id = str(raw.get("payableId", "")).strip()
    payable_type = str(raw.get("payableType", "")).strip()
    payment_method = str(raw.get("paymentMethod", "")).strip()
    status = str(raw.get("status", "")).strip()
    currency = str(raw.get("currency", "")).strip()
    raw_account = raw.get("bankAccountId")
    if raw_account is None:
        raw_account = verified_webhook_account_id
    bank_account_id = raw_account.strip() if isinstance(raw_account, str) else ""

    try:
        amount_cents = mxn_decimal_to_cents(raw.get("amount"))
    except ValidationError:
        return False, "invalid_amount_format", None

    if not tx_id:
        return False, "missing_transaction_id", None

    fact = ProviderTransactionFact(
        transaction_id=tx_id,
        payable_id=payable_id,
        payable_type=payable_type,
        payment_method=payment_method,
        status=status,
        currency=currency,
        bank_account_id=bank_account_id,
        amount_cents=amount_cents,
    )

    if status != "PAID":
        return False, "status_not_paid", fact
    if payment_method != "CODI":
        return False, "payment_method_not_codi", fact
    if payable_type not in {"API_CODI_QR", "API_CODI_PN", "CODI_PN"}:
        return False, "payable_type_not_api_codi_qr", fact

    if is_push_notification and payable_type in {"API_CODI_PN", "CODI_PN"}:
        # Official Pey POST /codi/pn returns transactionId (matching tx_id), while GET
        # /transaction/{id} carries a separate internal payableId. Require attempt ref
        # lock when correlating by transactionId, or exact payableId equality otherwise.
        if tx_id == expected_qr_id:
            if expected_attempt_ref:
                observed_ref = _extract_tavi_attempt_ref(raw)
                if observed_ref != expected_attempt_ref:
                    return False, "attempt_ref_mismatch", fact
        elif payable_id != expected_qr_id:
            return False, "payable_id_mismatch", fact
    else:
        if tx_id == expected_qr_id:
            return False, "transaction_id_equals_qr_id", fact
        if payable_id != expected_qr_id:
            return False, "payable_id_mismatch", fact

    if currency != SUPPORTED_CURRENCY:
        return False, "currency_mismatch", fact
    if expected_account_id == "default":
        if not bank_account_id:
            if not allow_default_key_null_account:
                return False, "bank_account_mismatch", fact
            observed_ref = _extract_tavi_attempt_ref(raw)
            if not expected_attempt_ref or observed_ref != expected_attempt_ref:
                return False, "attempt_ref_mismatch", fact
            fact = ProviderTransactionFact(
                transaction_id=tx_id,
                payable_id=payable_id,
                payable_type=payable_type,
                payment_method=payment_method,
                status=status,
                currency=currency,
                bank_account_id="default",
                amount_cents=amount_cents,
            )
    elif bank_account_id != expected_account_id:
        return False, "bank_account_mismatch", fact
    if amount_cents != expected_amount_cents:
        return False, "amount_mismatch", fact

    return True, "ok", fact


class PeyTransactionClient:
    """Server-side client for GET /transaction/{id} and paginated GET /transaction/codi/qr/{id}."""

    def __init__(
        self,
        config: PeyIntegrationConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport

    def _client(self) -> httpx.Client:
        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.connect_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )
        return httpx.Client(
            base_url=self._config.base_url,
            timeout=timeout,
            transport=self._transport,
            headers={
                "Authorization": f"Bearer {self._config.api_key}",
                "Accept": "application/json",
            },
        )

    def get_transaction(self, transaction_id: str) -> dict[str, Any]:
        safe_tx_id = _validate_and_quote_id(transaction_id, field_name="transaction_id")
        with self._client() as client:
            try:
                resp = client.get(f"/transaction/{safe_tx_id}")
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                raise TransientProviderError(f"Lookup failed: {type(exc).__name__}") from exc

        if resp.status_code in {404, 429} or resp.status_code >= 500:
            raise TransientProviderError(f"Transient provider status {resp.status_code}")
        if resp.status_code != 200:
            raise ValidationError(f"Unexpected provider status {resp.status_code}")

        try:
            body = json.loads(resp.text, parse_float=Decimal)
        except ValueError as exc:
            raise ValidationError("Transaction lookup returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise ValidationError("Transaction lookup response must be a JSON object")
        if body.get("id") != transaction_id:
            raise ValidationError("Provider transaction id does not match lookup")
        return body

    def list_qr_transaction_ids(self, qr_id: str, *, max_pages: int = 20) -> list[str]:
        """Paginate GET /transaction/codi/qr/{id} and return observed transaction IDs."""
        safe_qr_id = _validate_and_quote_id(qr_id, field_name="qr_id")
        tx_ids: list[str] = []
        cursor: str | None = None
        cursor_param = "cursor"
        with self._client() as client:
            for _ in range(max_pages):
                params: dict[str, str] = {}
                if cursor is not None:
                    params[cursor_param] = cursor
                try:
                    resp = client.get(f"/transaction/codi/qr/{safe_qr_id}", params=params)
                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.RemoteProtocolError,
                ) as exc:
                    raise TransientProviderError(f"QR lookup failed: {type(exc).__name__}") from exc

                if resp.status_code in {404, 429} or resp.status_code >= 500:
                    raise TransientProviderError(f"Transient QR lookup status {resp.status_code}")
                if resp.status_code != 200:
                    raise ValidationError(f"Unexpected QR lookup status {resp.status_code}")

                try:
                    body = json.loads(resp.text, parse_float=Decimal)
                except ValueError as exc:
                    raise ValidationError("QR transaction list returned invalid JSON") from exc
                if not isinstance(body, dict):
                    raise ValidationError("QR transaction list must be a JSON object")
                items = body.get("items", body.get("data", body.get("transactions", [])))
                if isinstance(items, list):
                    for item in items:
                        if isinstance(item, dict) and isinstance(item.get("id"), str):
                            tx_ids.append(item["id"])

                next_cursor = body.get("nextCursor")
                if isinstance(next_cursor, str) and next_cursor:
                    cursor = next_cursor
                    cursor_param = "cursor"
                    continue
                next_token = body.get("nextToken")
                if isinstance(next_token, str) and next_token:
                    cursor = next_token
                    cursor_param = "nextToken"
                    continue
                return tx_ids
        raise TransientProviderError("QR transaction pagination exceeded max_pages limit")
