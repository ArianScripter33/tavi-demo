from __future__ import annotations

import json
import sys
from typing import Any

from tavi.db.migrations import apply_migrations
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.runtime.settings import RuntimeSettings


def seed_synthetic_demo(dsn: str) -> dict[str, Any]:
    """Seed the synthetic bakery (obrador-A with A17 Ana and B18 Luis) and control shop."""
    apply_migrations(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)

    identity.create_shop(
        shop_id="obrador-A",
        name="Obrador A (Demo)",
        active_bank_account_id="cuenta-ficticia-A",
        bank_account_active=True,
        masked_destination="Cuenta ****1234",
    )
    identity.create_shop(
        shop_id="obrador-B",
        name="Obrador B (Control)",
        active_bank_account_id="cuenta-ficticia-B",
        bank_account_active=True,
        masked_destination="Cuenta ****9876",
    )

    for pid, sub, name in (
        ("duena-ficticia", "sub-duena-a", "Dueña A"),
        ("ayudante-ficticio", "sub-ayudante-a", "Ayudante A"),
        ("duena-control", "sub-duena-b", "Dueña B"),
    ):
        identity.create_person(
            person_id=pid,
            external_issuer="https://accounts.example.test",
            external_sub=sub,
            display_name=name,
        )

    identity.add_membership(shop_id="obrador-A", person_id="duena-ficticia", role="owner")
    identity.add_membership(shop_id="obrador-A", person_id="ayudante-ficticio", role="kitchen")
    identity.add_membership(shop_id="obrador-B", person_id="duena-control", role="owner")

    _, owner_web_tok, owner_csrf = identity.create_web_session(
        shop_id="obrador-A", person_id="duena-ficticia"
    )
    owner_actor, _ = identity.authenticate_web_session(owner_web_tok)
    _, owner_mcp_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="owner-mcp-demo",
        scopes=["orders:read", "orders:write", "requests:prepare", "members:manage"],
    )
    _, kitchen_mcp_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="ayudante-ficticio",
        client_name="kitchen-mcp-demo",
        scopes=["orders:read"],
    )
    _, other_shop_mcp_tok = identity.grant_client(
        shop_id="obrador-B",
        person_id="duena-control",
        client_name="control-mcp-demo",
        scopes=["orders:read"],
    )

    orders.create_order(
        actor=owner_actor,
        idempotency_key="demo-seed-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel de chocolate",
        total_cents=70000,
        deposit_cents=35000,
    )
    orders.create_order(
        actor=owner_actor,
        idempotency_key="demo-seed-b18",
        order_id="B18",
        reference="B18",
        customer_alias="Luis",
        product="Pastel de vainilla",
        total_cents=70000,
        deposit_cents=35000,
    )
    identity.assign_order_to_person(
        shop_id="obrador-A", order_id="A17", person_id="ayudante-ficticio"
    )

    return {
        "environment": "synthetic_demo",
        "orders": ["A17", "B18"],
        "owner_mcp_token": owner_mcp_tok,
        "kitchen_mcp_token": kitchen_mcp_tok,
        "other_shop_mcp_token": other_shop_mcp_tok,
        "owner_web_session_cookie": owner_web_tok,
        "owner_csrf_token": owner_csrf,
    }


def main() -> None:
    settings = RuntimeSettings.from_env()
    summary = seed_synthetic_demo(settings.database_url)
    sys.stdout.write(json.dumps(summary, indent=2, ensure_ascii=False) + "\n")
