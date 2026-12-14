from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from tavi.domain.models import OrderRecord


def next_order_reference(
    existing_refs: Iterable[str],
    *,
    prefix: str = "C",
    start: int = 19,
) -> str:
    """Return the lowest unused sequential order reference (e.g. C19, C20)."""
    normalized = {ref.strip().upper() for ref in existing_refs if ref and ref.strip()}
    idx = start
    while f"{prefix}{idx}".upper() in normalized:
        idx += 1
    return f"{prefix}{idx}"


def _deposit_status(order: OrderRecord) -> str:
    if order.deposit_applied_cents >= order.deposit_cents:
        return "confirmed"
    return "pending"


def _preparation_status(order: OrderRecord) -> str:
    return "ready_to_prepare" if order.ready_to_prepare else "waiting_deposit"


def to_owner_order_view(
    order: OrderRecord,
    *,
    review_status: str = "none",
) -> dict[str, Any]:
    remaining = max(0, order.total_cents - order.deposit_applied_cents)
    return {
        "order_id": order.id,
        "reference": order.reference,
        "customer_alias": order.customer_alias,
        "product": order.product,
        "total_cents": order.total_cents,
        "deposit_cents": order.deposit_cents,
        "deposit_applied_cents": order.deposit_applied_cents,
        "remaining_order_balance_cents": remaining,
        "deposit_status": _deposit_status(order),
        "preparation_status": _preparation_status(order),
        "ready_to_prepare": order.ready_to_prepare,
        "revision": order.revision,
        "delivery_date": order.delivery_date,
        "review_status": review_status,
        "updated_at": order.updated_at.isoformat(),
    }


def to_kitchen_order_view(order: OrderRecord) -> dict[str, Any]:
    """Closed allowlist for kitchen role — excludes customer_alias, banking, and review details."""
    return {
        "order_id": order.id,
        "reference": order.reference,
        "product": order.product,
        "deposit_status": _deposit_status(order),
        "preparation_status": _preparation_status(order),
        "ready_to_prepare": order.ready_to_prepare,
        "updated_at": order.updated_at.isoformat(),
    }


def to_public_example_orders() -> list[dict[str, Any]]:
    """Isolated synthetic public example for mobile landing/demo without any live privileges."""
    return [
        {
            "environment": "ejemplo_publico_sintetico",
            "reference": "A17",
            "customer_alias": "Ana (ejemplo)",
            "product": "Pastel de chocolate",
            "deposit_mxn": "MXN 350.00",
            "remaining_mxn": "MXN 350.00",
            "deposit_status": "confirmed",
            "preparation_status": "ready_to_prepare",
            "ready_to_prepare": True,
        },
        {
            "environment": "ejemplo_publico_sintetico",
            "reference": "B18",
            "customer_alias": "Luis (ejemplo)",
            "product": "Pastel de vainilla",
            "deposit_mxn": "MXN 350.00",
            "remaining_mxn": "MXN 700.00",
            "deposit_status": "pending",
            "preparation_status": "waiting_deposit",
            "ready_to_prepare": False,
        },
    ]
