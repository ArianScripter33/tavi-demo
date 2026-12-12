from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from standardwebhooks.webhooks import Webhook

from tavi.domain.errors import NotFoundError, UnauthorizedError
from tavi.identity.service import IdentityService
from tavi.mcp.server import TaviMcpServer
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.web.app import create_app
from tavi.web.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from tests.contracts._schemas import (
    KITCHEN_ORDER_ALLOWED_FIELDS,
    KITCHEN_ORDER_FORBIDDEN_FIELDS,
    MCP_ALLOWED_TOOLS,
)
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


def _pey_config() -> PeyIntegrationConfig:
    hmac_key = "whsec_" + base64.b64encode(b"synthetic-journey-key-32-bytes!!").decode("ascii")
    return PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-key",
        webhook_secret=hmac_key,
    )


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


def test_full_end_to_end_bakery_journey_web_worker_and_mcp_roles(dsn: str) -> None:
    cfg = _pey_config()
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)

    identity.create_shop(
        shop_id="obrador-A",
        name="Obrador A",
        active_bank_account_id="cuenta-ficticia-A",
        bank_account_active=True,
        masked_destination="Cuenta ****1234",
    )
    identity.create_shop(
        shop_id="obrador-B",
        name="Obrador B",
        active_bank_account_id="cuenta-ficticia-B",
        bank_account_active=True,
        masked_destination="Cuenta ****9876",
    )

    for pid, sub, name in (
        ("duena-ficticia", "sub-duena-a", "Dueña A"),
        ("ayudante-ficticio", "sub-ayudante-a", "Ayudante A"),
        ("duena-control", "sub-duena-b", "Dueña B"),
        ("cuenta-ajena", "sub-ajena", "Ajena"),
    ):
        identity.create_person(
            person_id=pid,
            external_issuer="https://accounts.example.test",
            external_sub=sub,
            display_name=name,
        )

    identity.add_membership(shop_id="obrador-A", person_id="duena-ficticia", role="owner")
    identity.add_membership(shop_id="obrador-B", person_id="duena-control", role="owner")

    _, owner_web_tok, owner_csrf = identity.create_web_session(
        shop_id="obrador-A", person_id="duena-ficticia"
    )
    owner_chat_id, owner_chat_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="owner-chat",
        scopes=["orders:read", "orders:write", "requests:prepare", "members:manage"],
    )
    _, owner_laptop_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="owner-laptop",
        scopes=["orders:read", "orders:write", "requests:prepare", "members:manage"],
    )
    _, other_shop_tok = identity.grant_client(
        shop_id="obrador-B",
        person_id="duena-control",
        client_name="shop-b-chat",
        scopes=["orders:read", "orders:write"],
    )

    # Mock Pey QR issuer + transaction lookup.
    qr_queue = ["qr-sintetico-ana", "qr-sintetico-luis"]

    def pey_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/codi/qr":
            qr_id = qr_queue.pop(0)
            return httpx.Response(201, json={"id": qr_id, "qrString": f"STR_{qr_id}"})
        if request.url.path == "/transaction/abono-sintetico-1":
            return httpx.Response(
                200,
                json={
                    "id": "abono-sintetico-1",
                    "status": "PAID",
                    "paymentMethod": "CODI",
                    "payableType": "API_CODI_QR",
                    "payableId": "qr-sintetico-ana",
                    "currency": "MXN",
                    "bankAccountId": "cuenta-ficticia-A",
                    "amount": "350.00",
                },
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(pey_handler)
    issuance = IssuanceService(dsn, identity, PeyQrIssuer(cfg, transport=transport))
    worker = ReconciliationWorker(dsn, cfg, PeyTransactionClient(cfg, transport=transport))

    app = create_app(dsn, issuance=issuance, workers_by_binding={"obrador-a": worker})
    client = TestClient(app)
    mcp = TaviMcpServer(identity, orders)
    assert mcp.tool_names == MCP_ALLOWED_TOOLS

    # 1. Owner creates A17 (Ana) and B18 (Luis) via MCP with equal MXN 350 deposits.
    mcp.create_order(
        client_token=owner_chat_tok,
        idempotency_key="idem-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel de chocolate",
        total_cents=70000,
        deposit_cents=35000,
    )
    mcp.create_order(
        client_token=owner_chat_tok,
        idempotency_key="idem-b18",
        order_id="B18",
        reference="B18",
        customer_alias="Luis",
        product="Pastel de vainilla",
        total_cents=70000,
        deposit_cents=35000,
    )

    # 2. Owner invites kitchen via REST; wrong account rejected; intended recipient redeems once.
    inv_resp = client.post(
        "/v1/invitations",
        headers={"Authorization": f"Bearer {owner_chat_tok}"},
        json={"intended_person_id": "ayudante-ficticio", "role": "kitchen", "ttl_hours": 24},
    )
    assert inv_resp.status_code == 201
    inv_secret = inv_resp.json()["secret"]

    intruder_id_tok = identity.issue_person_identity_token(person_id="cuenta-ajena")
    kitchen_id_tok = identity.issue_person_identity_token(person_id="ayudante-ficticio")

    wrong_redeem = client.post(
        "/v1/invitations/redeem",
        headers={"Authorization": f"Bearer {intruder_id_tok}"},
        json={"secret": inv_secret},
    )
    assert wrong_redeem.status_code == 403

    good_redeem = client.post(
        "/v1/invitations/redeem",
        headers={"Authorization": f"Bearer {kitchen_id_tok}"},
        json={"secret": inv_secret},
    )
    assert good_redeem.status_code == 200
    reuse_redeem = client.post(
        "/v1/invitations/redeem",
        headers={"Authorization": f"Bearer {kitchen_id_tok}"},
        json={"secret": inv_secret},
    )
    assert reuse_redeem.status_code == 409

    identity.assign_order_to_person(
        shop_id="obrador-A", order_id="A17", person_id="ayudante-ficticio"
    )
    _, kitchen_mcp_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="ayudante-ficticio",
        client_name="kitchen-mcp",
        scopes=["orders:read"],
    )
    _, kitchen_web_tok, _ = identity.create_web_session(
        shop_id="obrador-A", person_id="ayudante-ficticio"
    )

    # 3. Prepare payment requests via MCP, then approve & issue via authenticated web + CSRF.
    req_a = mcp.create_payment_request(
        client_token=owner_chat_tok,
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )
    req_b = mcp.create_payment_request(
        client_token=owner_chat_tok,
        order_id="B18",
        order_revision=1,
        idempotency_key="idem-req-b18",
    )

    client.cookies.set(SESSION_COOKIE_NAME, owner_web_tok)
    for req_id, expected_qr in (
        (req_a["request_id"], "qr-sintetico-ana"),
        (req_b["request_id"], "qr-sintetico-luis"),
    ):
        apr = client.post(
            f"/v1/requests/{req_id}/approve",
            headers={CSRF_HEADER_NAME: owner_csrf},
        )
        assert apr.status_code == 200
        assert apr.json()["provider_qr_id"] == expected_qr

    # 4. Signed webhook arrives for Ana (A17) and reconciliation worker processes it.
    raw_wh, wh_headers = _sign_webhook(
        cfg.webhook_secret,
        "entrega-e2e-1",
        {
            "type": "codi.qr.payment_received",
            "codiQrId": "qr-sintetico-ana",
            "transactionId": "abono-sintetico-1",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": "350.00",
        },
    )
    cb_resp = client.post("/callbacks/pey/obrador-a", content=raw_wh, headers=wh_headers)
    assert cb_resp.status_code == 200
    assert worker.process_pending_inbox() == 1

    # 5. Restart app/MCP instances (fresh objects over same PostgreSQL) and verify views by role.
    fresh_app = create_app(dsn)
    fresh_client = TestClient(fresh_app)
    fresh_mcp = TaviMcpServer(IdentityService(dsn), OrderService(dsn, IdentityService(dsn)))

    owner_list = fresh_mcp.list_orders(client_token=owner_chat_tok)
    assert [item["order_id"] for item in owner_list] == ["A17", "B18"]
    assert owner_list[0]["ready_to_prepare"] is True
    assert owner_list[0]["remaining_order_balance_cents"] == 35000
    assert owner_list[1]["ready_to_prepare"] is False
    assert owner_list[1]["remaining_order_balance_cents"] == 70000

    kitchen_list = fresh_mcp.list_orders(client_token=kitchen_mcp_tok)
    assert [item["order_id"] for item in kitchen_list] == ["A17"]
    assert set(kitchen_list[0]) == KITCHEN_ORDER_ALLOWED_FIELDS
    assert set(kitchen_list[0]).isdisjoint(KITCHEN_ORDER_FORBIDDEN_FIELDS)

    # Kitchen web view shows A17 ready and hides Ana's alias and B18.
    fresh_client.cookies.set(SESSION_COOKIE_NAME, kitchen_web_tok)
    kitchen_html = fresh_client.get("/cocina")
    assert kitchen_html.status_code == 200
    assert "A17" in kitchen_html.text
    assert "Listo para preparar" in kitchen_html.text
    assert "Ana" not in kitchen_html.text
    assert "B18" not in kitchen_html.text

    # Other shop sees [] and cannot read A17.
    assert fresh_mcp.list_orders(client_token=other_shop_tok) == []
    with pytest.raises(NotFoundError):
        fresh_mcp.get_payment_status(client_token=other_shop_tok, order_id="A17")

    # 6. Revoke owner's chat client: chat loses access, laptop keeps continuity.
    fresh_client.cookies.clear()
    revoke_resp = fresh_client.post(
        f"/v1/clients/{owner_chat_id}/revoke",
        headers={"Authorization": f"Bearer {owner_laptop_tok}"},
    )
    assert revoke_resp.status_code == 200
    with pytest.raises(UnauthorizedError):
        fresh_mcp.list_orders(client_token=owner_chat_tok)
    assert len(fresh_mcp.list_orders(client_token=owner_laptop_tok)) == 2

    # 7. Offboard kitchen employee: revokes both MCP and web sessions for obrador-A.
    offboard_resp = fresh_client.post(
        "/v1/members/ayudante-ficticio/offboard",
        headers={"Authorization": f"Bearer {owner_laptop_tok}"},
    )
    assert offboard_resp.status_code == 200
    with pytest.raises(UnauthorizedError):
        fresh_mcp.list_orders(client_token=kitchen_mcp_tok)


def test_mobile_landing_and_isolated_public_example(dsn: str) -> None:
    app = create_app(dsn)
    client = TestClient(app)

    landing = client.get("/")
    assert landing.status_code == 200
    assert "Ver cómo funciona" in landing.text
    # WhatsApp channel is NOT advertised until tested end-to-end.
    assert "Empezar en WhatsApp" not in landing.text
    # No fabricated-payment button anywhere.
    assert "simular" not in landing.text.lower()

    example = client.get("/ejemplo")
    assert example.status_code == 200
    assert "Ejemplo · datos sintéticos" in example.text
    assert "MXN 350.00" in example.text
    assert "A17" in example.text
    assert "B18" in example.text

    # Public session has zero approval/issue privileges.
    unauth_approve = client.post("/v1/requests/req-1/approve")
    assert unauth_approve.status_code == 401
