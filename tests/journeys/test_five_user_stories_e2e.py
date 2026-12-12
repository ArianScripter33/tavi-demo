from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from standardwebhooks.webhooks import Webhook

from tavi.chat.config import OpenRouterConfig
from tavi.chat.openrouter import OpenRouterChatAgent
from tavi.db.connection import open_connection
from tavi.domain.errors import UnauthorizedError
from tavi.identity.service import IdentityService
from tavi.mcp.server import TaviMcpServer
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.web.app import create_app
from tavi.web.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.journeys


@pytest.fixture(scope="module")
def pg_cluster() -> Iterator[EphemeralPostgres]:
    cluster = start_ephemeral_postgres()
    try:
        yield cluster
    finally:
        cluster.stop_and_cleanup()


@pytest.fixture
def dsn(pg_cluster: EphemeralPostgres) -> str:
    pg_cluster.reset_tables()
    return pg_cluster.dsn


def _sign_webhook(
    secret: str, delivery_id: str, payload: dict[str, Any]
) -> tuple[bytes, dict[str, str]]:
    ts = int(time.time())
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    sig = Webhook(secret).sign(delivery_id, datetime.fromtimestamp(ts, tz=UTC), raw.decode("utf-8"))
    return raw, {
        "webhook-id": delivery_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": sig,
    }


def _or_cfg() -> OpenRouterConfig:
    return OpenRouterConfig(
        api_key="or-synthetic-us-e2e",
        model="meta/muse-ember-1.1:free",
        base_url="https://synthetic.openrouter.local/api/v1",
        timeout_seconds=5.0,
    )


def test_us1_and_us3_equal_deposits_balance_collection_and_duplicate_payment_review(
    dsn: str,
) -> None:
    """US1 + US3: equal deposits -> only A17 released -> balance CTA in /panel -> 2nd pay review."""
    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    secret = "whsec_" + base64.b64encode(b"us1-us3-e2e-webhook-secret-32b!!").decode("ascii")
    pey_cfg = PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-us-e2e",
        base_url="https://synthetic.pey.local",
        api_key="sk_synthetic_us_e2e",
        webhook_secret=secret,
    )

    tx_map: dict[str, dict[str, Any]] = {
        "tx_a17_first": {
            "id": "tx_a17_first",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr_us_a17",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": "350.00",
        },
        "tx_a17_second_dup": {
            "id": "tx_a17_second_dup",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr_us_a17",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": "350.00",
        },
    }

    def pey_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/codi/qr":
            return httpx.Response(201, json={"id": "qr_us_a17", "qrString": "CODI_US_A17"})
        if request.url.path.startswith("/transaction/"):
            tx_id = request.url.path.rsplit("/", 1)[-1]
            if tx_id in tx_map:
                return httpx.Response(200, json=tx_map[tx_id])
        return httpx.Response(404)

    transport = httpx.MockTransport(pey_handler)
    issuance = IssuanceService(dsn, identity, PeyQrIssuer(pey_cfg, transport=transport))
    worker = ReconciliationWorker(dsn, pey_cfg, PeyTransactionClient(pey_cfg, transport=transport))
    app = create_app(
        dsn,
        issuance=issuance,
        workers_by_binding={"primary": worker},
        enable_demo_login=True,
    )

    with TestClient(app) as client:
        owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])
        req_a = orders.create_payment_request(
            actor=owner_actor,
            order_id="A17",
            order_revision=1,
            idempotency_key="us1-req-a17",
        )
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        apr = client.post(
            f"/v1/requests/{req_a['request_id']}/approve",
            headers={CSRF_HEADER_NAME: seeded["owner_csrf_token"]},
        )
        assert apr.status_code == 200

        # 1. Verified webhook for A17 -> only A17 released, B18 still pending
        raw_wh1, hdr1 = _sign_webhook(
            secret,
            "deliv-us1-1",
            {
                "type": "codi.qr.payment_received",
                "codiQrId": "qr_us_a17",
                "transactionId": "tx_a17_first",
                "bankAccountId": "cuenta-ficticia-A",
                "amount": "350.00",
            },
        )
        assert (
            client.post("/callbacks/pey/primary", content=raw_wh1, headers=hdr1).status_code == 200
        )
        worker.process_pending_inbox()

        # Kitchen sees ONLY A17 ready (zero alias/amounts/B18)
        _, kitchen_web_tok, _ = identity.create_web_session(
            shop_id="obrador-A",
            person_id="ayudante-ficticio",
        )
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE_NAME, kitchen_web_tok)
        cocina = client.get("/cocina")
        assert cocina.status_code == 200
        assert "A17" in cocina.text
        assert "Listo para preparar" in cocina.text
        assert "Ana" not in cocina.text
        assert "B18" not in cocina.text

        # 2. US3: Owner panel now shows balance collection CTA for A17 (MXN 350.00 remaining)
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        panel_html = client.get("/panel").text
        assert "Preparar cobro de saldo (MXN 350.00)" in panel_html
        csrf_match = re.search(r"name='csrf_token' value='([^']+)'", panel_html)
        assert csrf_match is not None
        csrf_val = csrf_match.group(1)

        bal_resp = client.post(
            "/panel/orders/A17/request",
            data={
                "csrf_token": csrf_val,
                "order_revision": "1",
                "purpose": "balance",
                "idempotency_key": "us3-bal-a17",
            },
            follow_redirects=False,
        )
        assert bal_resp.status_code == 303
        assert bal_resp.headers["location"].startswith("/approve/req_")

        # 3. US3: Second distinct payment to A17 QR -> isolated in_review, B18 stays untouched
        raw_wh2, hdr2 = _sign_webhook(
            secret,
            "deliv-us3-dup",
            {
                "type": "codi.qr.payment_received",
                "codiQrId": "qr_us_a17",
                "transactionId": "tx_a17_second_dup",
                "bankAccountId": "cuenta-ficticia-A",
                "amount": "350.00",
            },
        )
        assert (
            client.post("/callbacks/pey/primary", content=raw_wh2, headers=hdr2).status_code == 200
        )
        worker.process_pending_inbox()

        panel_after_dup = client.get("/panel").text
        assert "En revisión" in panel_after_dup
        b18 = orders.get_order(actor=owner_actor, order_id="B18")
        assert b18["ready_to_prepare"] is False
        assert b18["deposit_applied_cents"] == 0


def test_us2_delivery_date_planning_and_repeat_customer_metrics(dsn: str) -> None:
    """US2: schedule by delivery_date + exact integer-cent repeat customer summary via LLM tools."""
    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])

    # Create 2 orders for repeat customer Sofía across two dates via /panel and OrderService
    app = create_app(dsn, enable_demo_login=True)
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        panel_html = client.get("/panel").text
        csrf_match = re.search(r"name='csrf_token' value='([^']+)'", panel_html)
        assert csrf_match is not None
        resp = client.post(
            "/panel/orders",
            data={
                "csrf_token": csrf_match.group(1),
                "idempotency_key": "us2-sofia-1",
                "reference": "C31",
                "customer_alias": "Sofía",
                "product": "Pastel de fresa",
                "total_mxn": "800.00",
                "deposit_mxn": "400.00",
                "delivery_date": "2026-12-12",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 303
        assert "Entrega 2026-12-12" in client.get("/panel").text

    orders.create_order(
        actor=owner_actor,
        idempotency_key="us2-sofia-2",
        reference="C32",
        customer_alias="Sofía",
        product="Galletas decoradas",
        total_cents=40000,
        deposit_cents=20000,
        delivery_date="2026-12-12",
    )
    orders.create_order(
        actor=owner_actor,
        idempotency_key="us2-other-date",
        reference="C33",
        customer_alias="Fer",
        product="Pastel tres leches",
        total_cents=90000,
        deposit_cents=45000,
        delivery_date="2026-12-13",
    )

    # OpenRouter tool-calling loop receives filtered delivery_date + exact summary
    captured_tool_outputs: list[dict[str, Any]] = []
    step = 0

    def or_handler(request: httpx.Request) -> httpx.Response:
        nonlocal step
        body = json.loads(request.content.decode("utf-8"))
        for msg in body["messages"]:
            if msg.get("role") == "tool":
                captured_tool_outputs.append(json.loads(msg["content"]))
        step += 1
        if step == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": "call_plan",
                                        "type": "function",
                                        "function": {
                                            "name": "list_orders",
                                            "arguments": json.dumps(
                                                {"delivery_date": "2026-12-12"}
                                            ),
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": (
                                "Para el 2026-12-12 tienes 2 pedidos de Sofía (C31 y C32) "
                                "con MXN 1200.00 pendientes por cobrar."
                            ),
                        }
                    }
                ]
            },
        )

    agent = OpenRouterChatAgent(_or_cfg(), orders, transport=httpx.MockTransport(or_handler))
    turn = agent.handle_turn(actor=owner_actor, message="Organízame las entregas del 2026-12-12")
    assert "2026-12-12" in turn["mcp_trace"]
    assert len(turn["orders"]) == 2
    assert captured_tool_outputs[0]["summary"]["total_orders"] == 2
    assert captured_tool_outputs[0]["summary"]["total_pending_balance_mxn"] == "MXN 1200.00"
    assert captured_tool_outputs[0]["summary"]["by_customer"]["Sofía"]["orders_count"] == 2


def test_us4_and_us5_multi_agent_mcp_revocation_and_independent_session_non_custodial(
    dsn: str,
) -> None:
    """US4 + US5: multi-client MCP continuity + revocation + independent session non-custodial."""
    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    mcp = TaviMcpServer(identity, orders)

    _, second_client_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="claude-desktop-mcp",
        scopes=["orders:read", "orders:write", "requests:prepare"],
    )

    # US5: Independent professional registers a session via MCP Client A
    created = mcp.create_order(
        client_token=seeded["owner_mcp_token"],
        idempotency_key="us5-session-s30",
        reference="S30",
        product="Sesión de diseño de marca",
        total_cents=120000,
        deposit_cents=60000,
        customer_alias="Café Aurora",
        delivery_date="2026-12-14",
    )
    assert created["reference"] == "S30"
    assert created["delivery_date"] == "2026-12-14"

    # US4: Second MCP client reads the exact same order without re-linking bank
    seen_by_second = mcp.get_payment_status(
        client_token=second_client_tok,
        order_id=str(created["order_id"]),
    )
    assert seen_by_second["reference"] == "S30"
    assert seen_by_second["deposit_cents"] == 60000

    # Revoke Client A from /panel -> Client A loses access immediately; Client B keeps continuity
    app = create_app(dsn, enable_demo_login=True)
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])
        owner_client_a = next(
            c
            for c in identity.list_shop_clients(actor=owner_actor)
            if c["client_name"] == "owner-mcp-demo"
        )
        revoke = client.post(
            f"/panel/clients/{owner_client_a['client_id']}/revoke",
            data={"csrf_token": seeded["owner_csrf_token"]},
            follow_redirects=False,
        )
        assert revoke.status_code == 303

    with pytest.raises(UnauthorizedError):
        mcp.list_orders(client_token=seeded["owner_mcp_token"])
    assert len(mcp.list_orders(client_token=second_client_tok)) >= 3

    # Verify zero approvals / zero issuance happened without human CSRF approval
    with open_connection(dsn) as conn:
        a = conn.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()
        i = conn.execute("SELECT COUNT(*) AS n FROM issuance_attempts").fetchone()
    assert a is not None
    assert int(a["n"]) == 0
    assert i is not None
    assert int(i["n"]) == 0
