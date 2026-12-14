from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any, TypeVar

from tavi.domain.errors import ConflictError
from tavi.domain.models import ActorContext, RequestPurpose
from tavi.domain.ports import IdentityPort, OrderPort
from tavi.domain.projections import next_order_reference

_LOGGER = logging.getLogger(__name__)
_T = TypeVar("_T")

REGISTERED_MCP_TOOLS: frozenset[str] = frozenset(
    {
        "create_order",
        "create_payment_request",
        "get_payment_status",
        "list_orders",
    }
)


class TaviMcpServer:
    """Private MCP tool adapter exposing strictly the 4 CONTRACT.md tools.

    Re-authenticates client token and membership on every invocation; depends only
    on domain ports, never importing Pey credentials, reconciliation, or DB drivers.
    """

    def __init__(self, identity: IdentityPort, orders: OrderPort) -> None:
        self._identity = identity
        self._orders = orders

    @property
    def tool_names(self) -> frozenset[str]:
        return REGISTERED_MCP_TOOLS

    def _run_tool(
        self,
        *,
        tool_name: str,
        client_token: str,
        fn: Callable[[ActorContext], _T],
    ) -> _T:
        started = time.monotonic()
        actor: ActorContext | None = None
        try:
            actor = self._identity.authenticate_client_token(client_token)
            result = fn(actor)
        except Exception as exc:
            _LOGGER.info(
                "%s",
                json.dumps(
                    {
                        "event": "mcp_tool_call",
                        "tool": tool_name,
                        "shop_id": actor.shop_id if actor is not None else None,
                        "client_id": actor.client_id if actor is not None else None,
                        "role": actor.role if actor is not None else None,
                        "status": "error",
                        "error_type": type(exc).__name__,
                        "latency_ms": round((time.monotonic() - started) * 1000.0, 2),
                    },
                    separators=(",", ":"),
                    ensure_ascii=True,
                ),
            )
            raise
        _LOGGER.info(
            "%s",
            json.dumps(
                {
                    "event": "mcp_tool_call",
                    "tool": tool_name,
                    "shop_id": actor.shop_id,
                    "client_id": actor.client_id,
                    "role": actor.role,
                    "status": "ok",
                    "latency_ms": round((time.monotonic() - started) * 1000.0, 2),
                },
                separators=(",", ":"),
                ensure_ascii=True,
            ),
        )
        return result

    def create_order(
        self,
        *,
        client_token: str,
        idempotency_key: str,
        product: str,
        total_cents: int,
        deposit_cents: int,
        reference: str = "",
        customer_alias: str = "",
        delivery_date: str | None = None,
        order_id: str | None = None,
    ) -> dict[str, Any]:
        def _create(actor: ActorContext) -> dict[str, Any]:
            explicit_ref = reference.strip()
            if explicit_ref or actor.role != "owner" or "orders:write" not in actor.scopes:
                return self._orders.create_order(
                    actor=actor,
                    idempotency_key=idempotency_key,
                    reference=reference,
                    product=product,
                    total_cents=total_cents,
                    deposit_cents=deposit_cents,
                    customer_alias=customer_alias,
                    delivery_date=delivery_date,
                    order_id=order_id,
                )

            auto_fp = hashlib.sha256(
                json.dumps(
                    {
                        "reference": "__auto__",
                        "product": product,
                        "total_cents": total_cents,
                        "deposit_cents": deposit_cents,
                        "customer_alias": customer_alias,
                        "delivery_date": delivery_date,
                    },
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=True,
                ).encode("utf-8")
            ).hexdigest()

            existing_refs: set[str] = set()
            for page_idx in range(10):
                page = self._orders.list_orders(
                    actor=actor,
                    limit=100,
                    offset=page_idx * 100,
                )
                existing_refs.update(
                    str(o["reference"]).strip().upper() for o in page if o.get("reference")
                )
                if len(page) < 100:
                    break

            for attempt in range(5):
                candidate = next_order_reference(existing_refs)
                try:
                    return self._orders.create_order(
                        actor=actor,
                        idempotency_key=idempotency_key,
                        reference=candidate,
                        product=product,
                        total_cents=total_cents,
                        deposit_cents=deposit_cents,
                        customer_alias=customer_alias,
                        delivery_date=delivery_date,
                        order_id=order_id,
                        command_fingerprint=auto_fp,
                    )
                except ConflictError:
                    if attempt == 4:
                        raise
                    existing_refs.add(candidate.upper())
            raise ConflictError("Could not allocate a unique order reference")

        return self._run_tool(
            tool_name="create_order",
            client_token=client_token,
            fn=_create,
        )

    def create_payment_request(
        self,
        *,
        client_token: str,
        order_id: str,
        order_revision: int,
        idempotency_key: str,
        purpose: RequestPurpose = "deposit",
        expiration_seconds: int = 1800,
    ) -> dict[str, Any]:
        return self._run_tool(
            tool_name="create_payment_request",
            client_token=client_token,
            fn=lambda actor: self._orders.create_payment_request(
                actor=actor,
                order_id=order_id,
                order_revision=order_revision,
                idempotency_key=idempotency_key,
                purpose=purpose,
                expiration_seconds=expiration_seconds,
            ),
        )

    def get_payment_status(
        self,
        *,
        client_token: str,
        order_id: str,
    ) -> dict[str, Any]:
        return self._run_tool(
            tool_name="get_payment_status",
            client_token=client_token,
            fn=lambda actor: self._orders.get_order(actor=actor, order_id=order_id),
        )

    def list_orders(
        self,
        *,
        client_token: str,
        delivery_date: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        return self._run_tool(
            tool_name="list_orders",
            client_token=client_token,
            fn=lambda actor: self._orders.list_orders(
                actor=actor,
                delivery_date=delivery_date,
                limit=limit,
                offset=offset,
            ),
        )
