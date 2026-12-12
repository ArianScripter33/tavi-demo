from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from tests.contracts._schemas import SUPPORTED_CURRENCY, find_floats_in_json, is_strict_int

pytestmark = pytest.mark.contract

CASE_PATH = Path(__file__).resolve().parents[1] / "cases" / "anticipos_iguales.json"


def _load_case() -> dict[str, Any]:
    raw: Any = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_anticipos_iguales_metadata_and_zero_floats() -> None:
    case = _load_case()
    assert case["schema_version"] == 1
    assert case["case_id"] == "dos_anticipos_mxn"
    assert case["environment"] == "synthetic_offline"
    assert case["currency"] == SUPPORTED_CURRENCY
    assert find_floats_in_json(case) == []


def test_anticipos_iguales_orders_have_integer_cents_and_equal_deposits() -> None:
    case = _load_case()
    orders = case["orders"]
    assert len(orders) == 2

    by_id = {order["id"]: order for order in orders}
    assert set(by_id) == {"A17", "B18"}

    for order in orders:
        assert is_strict_int(order["total_cents"])
        assert is_strict_int(order["deposit_cents"])
        assert is_strict_int(order["revision"])
        assert order["total_cents"] == 70000
        assert order["deposit_cents"] == 35000
        assert 0 < order["deposit_cents"] <= order["total_cents"]
        assert order["revision"] == 1

    assert by_id["A17"]["customer_alias"] == "Ana"
    assert by_id["B18"]["customer_alias"] == "Luis"


def test_anticipos_iguales_event_trace_and_balance_conservation() -> None:
    case = _load_case()
    orders_by_id = {order["id"]: order for order in case["orders"]}
    requests_by_qr = {req["provider_qr"]: req for req in case["requests"]}
    facts_by_tx = {fact["transaction"]: fact for fact in case["provider_facts"]}

    events = case["events_in_order"]
    expected_steps = case["expected_after_each_event"]
    assert len(events) == len(expected_steps)

    seen_deliveries: set[tuple[str, str]] = set()
    seen_receipts: set[str] = set()
    applied_orders: set[str] = set()
    applied_cents_by_order: dict[str, int] = dict.fromkeys(orders_by_id, 0)
    applications = 0
    release_effects = 0
    in_review: list[str] = []

    for event, expected in zip(events, expected_steps, strict=True):
        source = event["source"]
        delivery = event.get("delivery")
        tx_id = event["transaction"]
        assert tx_id in facts_by_tx

        if source == "webhook" and delivery is not None:
            delivery_key = (source, delivery)
            if delivery_key in seen_deliveries:
                assert {
                    "distinct_receipts": len(seen_receipts),
                    "applications": applications,
                    "release_effects": release_effects,
                    "in_review": in_review,
                } == expected
                continue
            seen_deliveries.add(delivery_key)

        if tx_id in seen_receipts:
            assert {
                "distinct_receipts": len(seen_receipts),
                "applications": applications,
                "release_effects": release_effects,
                "in_review": in_review,
            } == expected
            continue

        seen_receipts.add(tx_id)
        fact = facts_by_tx[tx_id]
        req = requests_by_qr[fact["provider_qr"]]
        order = orders_by_id[req["order"]]

        matches_contract = (
            fact["status"] == "PAID"
            and fact["currency"] == SUPPORTED_CURRENCY
            and fact["receiving_account"] == req["receiving_account"]
            and fact["amount_cents"] == order["deposit_cents"]
        )
        if matches_contract and order["id"] not in applied_orders:
            applied_orders.add(order["id"])
            applied_cents_by_order[order["id"]] = fact["amount_cents"]
            applications += 1
            release_effects += 1
        else:
            in_review.append(tx_id)

        assert {
            "distinct_receipts": len(seen_receipts),
            "applications": applications,
            "release_effects": release_effects,
            "in_review": in_review,
        } == expected

    expected_order_state = case["expected_order_state"]
    for order_id, order in orders_by_id.items():
        applied = applied_cents_by_order[order_id]
        remaining = order["total_cents"] - applied
        computed = {
            "deposit_applied_cents": applied,
            "remaining_order_balance_cents": remaining,
            "ready_to_prepare": applied >= order["deposit_cents"],
        }
        assert computed == expected_order_state[order_id]
        assert (
            expected_order_state[order_id]["deposit_applied_cents"]
            + expected_order_state[order_id]["remaining_order_balance_cents"]
            == order["total_cents"]
        )


def test_anticipos_iguales_actor_visibility_isolation() -> None:
    case = _load_case()
    orders = case["orders"]
    expected_visible = case["expected_visible_orders"]

    for actor in case["actors"]:
        shop_orders = [order["id"] for order in orders if order["shop"] == actor["shop"]]
        if actor["role"] == "owner":
            computed_visible = shop_orders
        elif actor["role"] == "kitchen":
            assigned = set(actor.get("assigned_orders", []))
            computed_visible = [oid for oid in shop_orders if oid in assigned]
        else:
            pytest.fail(f"Unexpected actor role in fixture: {actor['role']!r}")

        assert computed_visible == expected_visible[actor["id"]]
