from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

Role = Literal["owner", "kitchen"]
MembershipStatus = Literal["active", "revoked"]
RequestPurpose = Literal["deposit", "balance"]
RequestState = Literal[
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
]


@dataclass(frozen=True)
class ActorContext:
    shop_id: str
    person_id: str
    role: Role
    scopes: frozenset[str]
    client_id: str | None = None
    web_session_id: str | None = None


@dataclass(frozen=True)
class OrderRecord:
    id: str
    shop_id: str
    reference: str
    customer_alias: str
    product: str
    delivery_date: str | None
    total_cents: int
    deposit_cents: int
    deposit_applied_cents: int
    ready_to_prepare: bool
    revision: int
    updated_at: datetime


@dataclass(frozen=True)
class PaymentRequestRecord:
    id: str
    shop_id: str
    order_id: str
    order_revision: int
    purpose: RequestPurpose
    amount_cents: int
    currency: str
    bank_account_id: str
    masked_destination: str
    expiration_seconds: int
    state: RequestState
    created_by_person_id: str
    updated_at: datetime


@dataclass(frozen=True)
class ApprovalRecord:
    id: str
    payment_request_id: str
    shop_id: str
    order_id: str
    order_revision: int
    bank_account_id: str
    amount_cents: int
    currency: str
    expiration_seconds: int
    approved_by_person_id: str
    status: str


@dataclass(frozen=True)
class InvitationCreated:
    id: str
    shop_id: str
    intended_person_id: str
    role: Role
    secret: str
    expires_at: datetime


@dataclass(frozen=True)
class IssuanceAttemptRecord:
    id: str
    payment_request_id: str
    approval_id: str
    shop_id: str
    order_id: str
    order_revision: int
    purpose: RequestPurpose
    bank_account_id: str
    amount_cents: int
    currency: str
    expiration_seconds: int
    opaque_metadata_ref: str
    status: str
    provider_qr_id: str | None
    provider_qr_string: str | None
    last_error_code: str | None


@dataclass(frozen=True)
class PaymentAppliedNotice:
    shop_id: str
    order_id: str
    reference: str
    customer_alias: str
    product: str
    amount_cents: int
    total_cents: int
    deposit_applied_cents: int
    transaction_id: str
    ready_to_prepare: bool


@dataclass(frozen=True)
class IssuanceCompletedNotice:
    shop_id: str
    order_id: str
    reference: str
    customer_alias: str
    product: str
    amount_cents: int
    purpose: RequestPurpose
    provider_qr_id: str
    provider_qr_string: str
