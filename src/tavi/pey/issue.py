from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

import httpx

from tavi.domain.errors import ValidationError
from tavi.domain.models import RequestPurpose
from tavi.domain.money import cents_to_mxn_decimal
from tavi.pey.config import PeyIntegrationConfig

_CLABE_18_RE = re.compile(r"(?<!\d)\d{18}(?!\d)")
_PHONE_10_RE = re.compile(r"(?<!\d)\d{10}(?!\d)")
_NON_DIGIT_RE = re.compile(r"[^0-9]+")
_SAFE_ERROR_TYPE_RE = re.compile(r"^[A-Z0-9_]{1,40}$")
_MIN_PUSH_EXPIRATION_SECONDS = 360

IssueOutcomeStatus = Literal["issued", "outcome_unknown", "failed_pre_send"]


def validate_mx_payer_phone(raw: str) -> str:
    """Validate and normalize a 10-digit Mexican mobile phone for Pey CoDi Push (POST /codi/pn)."""
    cleaned = raw.strip()
    if any(ch.isdigit() and not ch.isascii() for ch in cleaned):
        raise ValidationError(
            "El celular para cobro Push CoDi debe tener exactamente 10 dígitos ASCII en México"
        )
    digits = _NON_DIGIT_RE.sub("", cleaned)
    if len(digits) == 13 and digits.startswith("521"):
        digits = digits[3:]
    elif len(digits) == 12 and digits.startswith("52"):
        digits = digits[2:]
    if len(digits) != 10 or not digits.isascii() or not digits.isdigit():
        raise ValidationError(
            "El celular para cobro Push CoDi debe tener exactamente 10 dígitos en México"
        )
    return digits


@dataclass(frozen=True)
class PeyIssueResult:
    status: IssueOutcomeStatus
    provider_qr_id: str | None = None
    provider_qr_string: str | None = None
    error_code: str | None = None


def _extract_safe_provider_error_code(response: httpx.Response) -> str:
    """Return HTTP status plus Pey's documented enum error.type (never raw messages or PII)."""
    base = f"http_{response.status_code}"
    try:
        body = response.json()
    except ValueError:
        return base
    if not isinstance(body, dict):
        return base
    err_obj = body.get("error")
    if isinstance(err_obj, dict):
        err_type = err_obj.get("type")
        if isinstance(err_type, str) and _SAFE_ERROR_TYPE_RE.fullmatch(err_type.strip()):
            return f"{base}:{err_type.strip()}"
    return base


def build_safe_concept(order_reference: str, *, purpose: RequestPurpose = "deposit") -> str:
    cleaned = re.sub(r"[^A-Za-z0-9 _-]", "", order_reference).strip()
    if not cleaned:
        cleaned = "TAVI"
    prefix = "Saldo" if purpose == "balance" else "Anticipo"
    concept = f"{prefix} {cleaned}"[:40]
    if "@" in concept or _CLABE_18_RE.search(concept) or _PHONE_10_RE.search(concept):
        raise ValidationError("Generated concept contains forbidden personal data pattern")
    return concept


class PeyQrIssuer:
    """Border adapter for Pey POST /codi/qr with strict decimal formatting and timeout handling."""

    def __init__(
        self,
        config: PeyIntegrationConfig,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._transport = transport

    def create_qr(
        self,
        *,
        amount_cents: int,
        order_reference: str,
        expiration_seconds: int,
        bank_account_id: str,
        opaque_metadata_ref: str,
        purpose: RequestPurpose = "deposit",
    ) -> PeyIssueResult:
        if not bank_account_id.strip():
            raise ValidationError("bank_account_id is required for Pey QR issuance")

        amount_dec = cents_to_mxn_decimal(amount_cents)
        wire_amount: object = (
            float(amount_dec) if self._config.environment == "production" else str(amount_dec)
        )
        payload: dict[str, object] = {
            "amount": wire_amount,
            "concept": build_safe_concept(order_reference, purpose=purpose),
            "expiration": expiration_seconds,
            "metadata": {"tavi_attempt_ref": opaque_metadata_ref},
        }
        if bank_account_id != "default":
            payload["bankAccountId"] = bank_account_id
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.connect_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )

        with httpx.Client(
            base_url=self._config.base_url,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            try:
                response = client.post("/codi/qr", json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                return PeyIssueResult(
                    status="outcome_unknown",
                    error_code=type(exc).__name__,
                )

        if response.status_code == 201:
            try:
                body = response.json()
            except ValueError:
                return PeyIssueResult(status="outcome_unknown", error_code="invalid_json_201")
            if not isinstance(body, dict):
                return PeyIssueResult(status="outcome_unknown", error_code="non_object_201")
            qr_id = body.get("id")
            qr_string = body.get("qrString")
            if (
                not isinstance(qr_id, str)
                or not qr_id.strip()
                or not isinstance(qr_string, str)
                or not qr_string.strip()
            ):
                return PeyIssueResult(status="outcome_unknown", error_code="missing_qr_fields")
            return PeyIssueResult(
                status="issued",
                provider_qr_id=qr_id,
                provider_qr_string=qr_string,
            )

        if 400 <= response.status_code < 500 and response.status_code != 408:
            return PeyIssueResult(
                status="failed_pre_send",
                error_code=_extract_safe_provider_error_code(response),
            )

        return PeyIssueResult(
            status="outcome_unknown",
            error_code=f"http_{response.status_code}",
        )

    def create_push_notification(
        self,
        *,
        amount_cents: int,
        payer_phone: str,
        order_reference: str,
        expiration_seconds: int,
        bank_account_id: str,
        opaque_metadata_ref: str,
        purpose: RequestPurpose = "deposit",
    ) -> PeyIssueResult:
        """Send CoDi Push notification directly to payer's bank app (POST /codi/pn)."""
        if not bank_account_id.strip():
            raise ValidationError("bank_account_id is required for Pey CoDi Push issuance")
        clean_phone = validate_mx_payer_phone(payer_phone)

        amount_dec = cents_to_mxn_decimal(amount_cents)
        payload: dict[str, object] = {
            "amount": float(amount_dec),
            "phoneNumber": clean_phone,
            "concept": build_safe_concept(order_reference, purpose=purpose),
            "expiration": max(_MIN_PUSH_EXPIRATION_SECONDS, expiration_seconds),
            "metadata": {"tavi_attempt_ref": opaque_metadata_ref},
        }
        if bank_account_id != "default":
            payload["bankAccountId"] = bank_account_id
        headers = {
            "Authorization": f"Bearer {self._config.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        timeout = httpx.Timeout(
            connect=self._config.connect_timeout_seconds,
            read=self._config.read_timeout_seconds,
            write=self._config.connect_timeout_seconds,
            pool=self._config.connect_timeout_seconds,
        )

        with httpx.Client(
            base_url=self._config.base_url,
            timeout=timeout,
            transport=self._transport,
        ) as client:
            try:
                response = client.post("/codi/pn", json=payload, headers=headers)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                return PeyIssueResult(
                    status="outcome_unknown",
                    error_code=type(exc).__name__,
                )

        if response.status_code in {200, 201}:
            try:
                body = response.json()
            except ValueError:
                return PeyIssueResult(status="outcome_unknown", error_code="invalid_json_201")
            if not isinstance(body, dict):
                return PeyIssueResult(status="outcome_unknown", error_code="non_object_201")
            # Official Pey OpenAPI POST /codi/pn returns {"transactionId", "codiId"}.
            raw_pn_id = (
                body.get("transactionId")
                or body.get("id")
                or body.get("codiPnId")
                or body.get("pushNotificationId")
            )
            if not isinstance(raw_pn_id, str) or not raw_pn_id.strip():
                return PeyIssueResult(status="outcome_unknown", error_code="missing_pn_id")
            pn_id = raw_pn_id.strip()
            raw_codi_id = body.get("codiId")
            codi_suffix = (
                f":{raw_codi_id.strip()}"
                if isinstance(raw_codi_id, str) and raw_codi_id.strip()
                else ""
            )
            return PeyIssueResult(
                status="issued",
                provider_qr_id=pn_id,
                provider_qr_string=f"CODI_PUSH_SENT:{pn_id}{codi_suffix}",
            )

        if 400 <= response.status_code < 500 and response.status_code != 408:
            return PeyIssueResult(
                status="failed_pre_send",
                error_code=_extract_safe_provider_error_code(response),
            )

        return PeyIssueResult(
            status="outcome_unknown",
            error_code=f"http_{response.status_code}",
        )
