"""Pey CoDi Bank Account Onboarding Adapter (POST /bank-account & GET /bank-account/{id}).

Architectural & Business Thesis (Day-1 Value + Zero-CLABE-in-Chat):
1. Adoption over the 5-business-day Banxico window:
   Pey registers a merchant's 18-digit CLABE directly with Banxico (`codiStatus: PENDING` ->
   `PROCESSING` -> `ACTIVE`, up to 5 business days). The merchant NEVER needs to open
   portal.pey.mx or manage API keys. During those 1-5 days, TAVI already delivers immediate
   Day-1 value in chat/WhatsApp/MCP: order tracking, delivery dates, repeat-customer balances,
   and closed-projection Kitchen/Ops views. Once Pey sends the signed `bank_account.updated`
   webhook with `codiStatus: "ACTIVE"`, CoDi QR issuance, balance collection, and automatic
   reconciliation unlock automatically.

2. Strict Security Invariant (Why onboarding is NEVER an MCP tool or chat prompt):
   Per docs/CONTRACT.md and tests/contracts/_schemas.py, `change_bank_account` is explicitly
   forbidden in MCP and raw CLABEs are forbidden in chat/LLM transcripts and PostgreSQL.
   Bank account registration and legal Terms acceptance ALWAYS happen on the authenticated,
   CSRF-protected web view (`/onboarding-codi`, operable inside WhatsApp's in-app browser).
   Raw CLABE digits are validated in memory (Banxico 3-7-1 checksum), sent exclusively over
   TLS to Pey `POST /bank-account`, and immediately discarded; TAVI persists ONLY the Pey
   ULID (`bankAccountId`) and masked suffix (`CLABE ****1234`).

3. Regulatory & Contractual Boundary (Términos de Pey §§3.3, 3.8 y 5.4):
   Operating a single TAVI platform master API key to onboard third-party merchants via
   `POST /bank-account` requires a signed platform/aggregator agreement with Pey plus
   merchant KYC/AML compliance. Until that commercial platform agreement is in place, each
   enabled merchant binds its own verified `bankAccountId` explicitly via `bind-destination`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal
from urllib.parse import quote

import httpx

from tavi.domain.clabe import mask_clabe, validate_mx_clabe, validate_optional_rfc
from tavi.domain.errors import TransientProviderError, ValidationError
from tavi.pey.config import PeyIntegrationConfig

_SAFE_ACCOUNT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
EntityType = Literal["PERSON", "BUSINESS"]


@dataclass(frozen=True)
class BankAccountRegistrationResult:
    bank_account_id: str
    codi_status: str
    masked_destination: str


class PeyBankAccountClient:
    """Border client for Pey POST /bank-account and GET /bank-account/{id}."""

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
                "Content-Type": "application/json",
                "Accept": "application/json",
            },
        )

    def register_bank_account(
        self,
        *,
        alias: str,
        legal_name: str,
        clabe: str,
        entity: EntityType,
        tax_id: str | None = None,
    ) -> BankAccountRegistrationResult:
        """Register a CLABE with Pey for Banxico CoDi activation; never logs or persists CLABE."""
        clean_alias = alias.strip()
        clean_name = legal_name.strip()
        if not clean_alias or len(clean_alias) > 255:
            raise ValidationError("alias must be 1-255 characters")
        if not clean_name or len(clean_name) > 255:
            raise ValidationError("legal_name must be 1-255 characters")
        if entity not in {"PERSON", "BUSINESS"}:
            raise ValidationError("entity must be 'PERSON' or 'BUSINESS'")

        validated_clabe = validate_mx_clabe(clabe)
        validated_rfc = validate_optional_rfc(tax_id or "", entity=entity)
        masked = mask_clabe(validated_clabe)

        payload: dict[str, Any] = {
            "alias": clean_alias,
            "name": clean_name,
            "clabe": validated_clabe,
            "entity": entity,
        }
        if validated_rfc is not None:
            payload["taxId"] = validated_rfc

        with self._client() as client:
            try:
                resp = client.post("/bank-account", json=payload)
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                raise TransientProviderError(
                    f"Bank account registration failed: {type(exc).__name__}"
                ) from exc

        if resp.status_code in {429} or resp.status_code >= 500:
            raise TransientProviderError(f"Transient provider status {resp.status_code}")
        if resp.status_code not in {200, 201}:
            raise ValidationError(f"Bank account registration rejected ({resp.status_code})")

        try:
            body = resp.json()
        except ValueError as exc:
            raise ValidationError("Bank account registration returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise ValidationError("Bank account registration must return a JSON object")

        account_id = str(body.get("id", "")).strip()
        codi_status = str(body.get("codiStatus", "")).strip().upper()
        if not account_id or not _SAFE_ACCOUNT_ID_RE.fullmatch(account_id):
            raise ValidationError("Provider response missing valid bank account ULID")
        if codi_status not in {"PENDING", "PROCESSING", "ACTIVE", "ERROR"}:
            raise ValidationError("Provider response missing valid codiStatus")

        return BankAccountRegistrationResult(
            bank_account_id=account_id,
            codi_status=codi_status,
            masked_destination=masked,
        )

    def get_bank_account(self, bank_account_id: str) -> dict[str, Any]:
        """Fetch live CoDi activation status from GET /bank-account/{id}."""
        cleaned = bank_account_id.strip()
        if not _SAFE_ACCOUNT_ID_RE.fullmatch(cleaned):
            raise ValidationError("Invalid bank_account_id format")
        safe_id = quote(cleaned, safe="")
        with self._client() as client:
            try:
                resp = client.get(f"/bank-account/{safe_id}")
            except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
                raise TransientProviderError(
                    f"Bank account lookup failed: {type(exc).__name__}"
                ) from exc

        if resp.status_code in {404, 429} or resp.status_code >= 500:
            raise TransientProviderError(f"Transient bank account lookup status {resp.status_code}")
        if resp.status_code != 200:
            raise ValidationError(f"Unexpected bank account lookup status {resp.status_code}")

        try:
            body = resp.json()
        except ValueError as exc:
            raise ValidationError("Bank account lookup returned invalid JSON") from exc
        if not isinstance(body, dict):
            raise ValidationError("Bank account lookup response must be a JSON object")
        return body
