from __future__ import annotations

from typing import Any, Protocol

from tavi.domain.models import ActorContext, IssuanceAttemptRecord, RequestPurpose


class IssuancePort(Protocol):
    def approve_and_issue(
        self,
        *,
        actor: ActorContext,
        payment_request_id: str,
        payer_phone: str | None = None,
    ) -> IssuanceAttemptRecord: ...


class IdentityPort(Protocol):
    def authenticate_client_token(self, raw_token: str) -> ActorContext: ...


class OrderPort(Protocol):
    def create_order(
        self,
        *,
        actor: ActorContext,
        idempotency_key: str,
        reference: str,
        product: str,
        total_cents: int,
        deposit_cents: int,
        customer_alias: str = "",
        delivery_date: str | None = None,
        order_id: str | None = None,
        command_fingerprint: str | None = None,
    ) -> dict[str, Any]: ...

    def get_order_for_command(
        self,
        *,
        actor: ActorContext,
        idempotency_key: str,
        command_fingerprint: str,
    ) -> dict[str, Any] | None: ...

    def create_payment_request(
        self,
        *,
        actor: ActorContext,
        order_id: str,
        order_revision: int,
        idempotency_key: str,
        purpose: RequestPurpose = "deposit",
        expiration_seconds: int = 1800,
    ) -> dict[str, Any]: ...

    def get_order(self, *, actor: ActorContext, order_id: str) -> dict[str, Any]: ...

    def list_orders(
        self,
        *,
        actor: ActorContext,
        delivery_date: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]: ...


class ChatAgentPort(Protocol):
    def handle_turn(
        self,
        *,
        actor: ActorContext,
        message: str,
        action: str = "",
        history: list[dict[str, str]] | None = None,
        turn_id: str | None = None,
    ) -> dict[str, Any]: ...
