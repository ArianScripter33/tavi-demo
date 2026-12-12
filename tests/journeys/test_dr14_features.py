from __future__ import annotations

import base64
import json
import re
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from standardwebhooks.webhooks import Webhook

from tavi.chat.deterministic import DeterministicChatAgent, summarize_orders_metrics
from tavi.db.connection import open_connection
from tavi.domain.errors import ValidationError
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer, validate_mx_payer_phone
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.runtime.demo_boot import ensure_synthetic_demo_seeded
from tavi.web.app import create_app
from tavi.web.security import SESSION_COOKIE_NAME
from tavi.whatsapp.client import WhatsAppCloudClient
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.service import WhatsAppChannelService
from tests.contracts._schemas import find_floats_in_json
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


def test_actionable_liquidity_memory_and_quincena_draft(dsn: str) -> None:
    ensure_synthetic_demo_seeded(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    _, owner_tok, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner_actor, _ = identity.authenticate_web_session(owner_tok)

    orders.create_order(
        actor=owner_actor,
        idempotency_key="dr14-karla-u21",
        order_id="U21",
        reference="U21",
        customer_alias="Fer",
        product="Uñas acrílicas + chamarra beige",
        total_cents=83000,
        deposit_cents=15000,
        delivery_date="2026-12-12",
    )
    order_list = orders.list_orders(actor=owner_actor, limit=50, offset=0)
    metrics = summarize_orders_metrics(order_list)
    assert find_floats_in_json(metrics) == []
    assert metrics["pending_balances"][0]["customer_alias"] == "Fer"
    assert metrics["pending_balances"][0]["pending_balance_mxn"] == "MXN 830.00"
    assert len(metrics["unpaid_deposit_orders"]) == 3
    assert metrics["estimated_link_savings_mxn"] == "MXN 0.00"

    agent = DeterministicChatAgent(orders)
    turn = agent.handle_turn(actor=owner_actor, message="¿Quién me debe esta quincena?")
    assert "Fer (MXN 830.00)" in turn["text"]
    assert "nunca envía recordatorios sin tu confirmación" in turn["text"]


def test_codi_push_issuance_reconciliation_and_isolated_helper_whatsapp_alert(dsn: str) -> None:
    assert validate_mx_payer_phone("+52 55 1234-5678") == "5512345678"
    with pytest.raises(ValidationError):
        validate_mx_payer_phone("12345")

    ensure_synthetic_demo_seeded(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    _, owner_tok, owner_csrf = identity.create_web_session(
        shop_id="obrador-A", person_id="duena-ficticia"
    )
    owner_actor, _ = identity.authenticate_web_session(owner_tok)

    req = orders.create_payment_request(
        actor=owner_actor,
        order_id="A17",
        order_revision=1,
        idempotency_key="dr14-push-req-a17",
    )

    push_calls: list[dict[str, object]] = []
    captured_ref: dict[str, str] = {}

    def _pey_push_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/codi/pn"
        body = json.loads(request.content.decode("utf-8"))
        push_calls.append(body)
        captured_ref["ref"] = str(body["metadata"]["tavi_attempt_ref"])
        return httpx.Response(201, json={"id": "pn_live_001", "status": "PENDING"})

    pey_secret = "whsec_" + base64.b64encode(b"dr14-push-webhook-secret-32bytes").decode("ascii")
    pey_cfg = PeyIntegrationConfig(
        environment="production",
        integration_id="pey-push",
        base_url="https://api.pey.synthetic",
        api_key="sk_synthetic_push",
        webhook_secret=pey_secret,
    )
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(pey_cfg, transport=httpx.MockTransport(_pey_push_handler)),
    )

    wa_sent: list[dict[str, object]] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        wa_sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.dr14.{len(wa_sent)}"}]})

    wa_access = "synthetic-wa-fixture"
    wa_app = "synthetic-wa-app-fixture"
    wa_verify = "synthetic-wa-verify-fixture"
    wa_cfg = WhatsAppCloudConfig(
        phone_number_id="1565232383329547",
        access_token=wa_access,
        app_secret=wa_app,
        verify_token=wa_verify,
        base_url="https://graph.synthetic.local",
    )
    wa_service = WhatsAppChannelService(
        dsn,
        config=wa_cfg,
        orders=orders,
        client=WhatsAppCloudClient(wa_cfg, transport=httpx.MockTransport(_wa_handler)),
        public_base_url="https://tavi.example.mx",
    )
    wa_service.register_owner_notify_target(shop_id="obrador-A", wa_id="525600000001")
    wa_service.register_helper_notify_target(
        shop_id="obrador-A",
        person_id="ayudante-ficticio",
        wa_id="525600000002",
    )

    def _pey_tx_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "tx_pn_001",
                "status": "PAID",
                "amount": 350.0,
                "currency": "MXN",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_PN",
                "payableId": "pn_live_001",
                "bankAccountId": "cuenta-ficticia-A",
                "metadata": {"externalMetadata": {"tavi_attempt_ref": captured_ref["ref"]}},
            },
        )

    worker = ReconciliationWorker(
        dsn,
        pey_cfg,
        PeyTransactionClient(pey_cfg, transport=httpx.MockTransport(_pey_tx_handler)),
        on_payment_applied=wa_service.notify_payment_applied,
    )

    app = create_app(
        dsn,
        issuance=issuance,
        workers_by_binding={"primary": worker},
        public_base_url="https://tavi.example.mx",
        enable_demo_login=True,
    )
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_NAME, owner_tok)

    get_resp = client.get(f"/approve/{req['request_id']}")
    assert get_resp.status_code == 200
    assert "Aprobar y enviar Push CoDi al celular" in get_resp.text

    post_resp = client.post(
        f"/approve/{req['request_id']}",
        data={
            "csrf_token": owner_csrf,
            "delivery_mode": "push",
            "payer_phone": "5512345678",
        },
    )
    assert post_resp.status_code == 200
    assert "Notificación Push CoDi enviada" in post_resp.text
    assert "pn_live_001" in post_resp.text
    assert len(push_calls) == 1
    assert push_calls[0]["phoneNumber"] == "5512345678"
    assert push_calls[0]["bankAccountId"] == "cuenta-ficticia-A"

    # Payer phone must NEVER be stored in PostgreSQL issuance_attempts or audit_log.
    with open_connection(dsn) as conn:
        attempts_dump = str(conn.execute("SELECT * FROM issuance_attempts").fetchall())
        audit_dump = str(conn.execute("SELECT * FROM audit_log").fetchall())
    assert "5512345678" not in attempts_dump
    assert "5512345678" not in audit_dump

    # Re-opening GET /approve/{id} renders the Push card cleanly (no QR SVG).
    reopen = client.get(f"/approve/{req['request_id']}")
    assert reopen.status_code == 200
    assert "Notificación Push CoDi enviada" in reopen.text
    assert "data:image/svg+xml" not in reopen.text

    # Deliver signed codi.pn.payment_received webhook (without codiQrId, matching docs.pey.mx).
    raw_wh = json.dumps(
        {
            "type": "codi.pn.payment_received",
            "transactionId": "tx_pn_001",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": 350,
        }
    ).encode("utf-8")
    ts = int(time.time())
    sig = Webhook(pey_secret).sign("msg_pn_1", datetime.fromtimestamp(ts, tz=UTC), raw_wh.decode())
    hdrs = {"webhook-id": "msg_pn_1", "webhook-timestamp": str(ts), "webhook-signature": sig}
    cb_resp = client.post("/callbacks/pey/primary", content=raw_wh, headers=hdrs)
    assert cb_resp.status_code == 200
    assert worker.process_pending_inbox() == 1

    order_after = orders.get_order(actor=owner_actor, order_id="A17")
    assert order_after["ready_to_prepare"] is True

    # Two distinct WhatsApp alerts sent: full owner alert + closed helper alert (no alias/amount).
    assert len(wa_sent) == 2
    by_to = {str(item["to"]): str(item["text"]["body"]) for item in wa_sent}  # type: ignore[index]
    owner_msg = by_to["525600000001"]
    helper_msg = by_to["525600000002"]
    assert "A17" in owner_msg
    assert "Ana" in owner_msg
    assert "MXN 350.00" in owner_msg
    assert "A17" in helper_msg
    assert "Pastel de chocolate" in helper_msg
    assert "Listo para preparar" in helper_msg
    assert "Ana" not in helper_msg
    assert "MXN" not in helper_msg
    assert "350" not in helper_msg


def test_panel_helper_onboarding_offboarding_and_three_phase_codi_onboarding(dsn: str) -> None:
    ensure_synthetic_demo_seeded(dsn)
    identity = IdentityService(dsn)
    _, owner_tok, owner_csrf = identity.create_web_session(
        shop_id="obrador-A", person_id="duena-ficticia"
    )
    app = create_app(
        dsn,
        public_base_url="https://tavi.example.mx",
        enable_pilot_login=True,
    )
    owner_client = TestClient(app)
    owner_client.cookies.set(SESSION_COOKIE_NAME, owner_tok)

    # 1. /onboarding-codi shows the 3-phase Puente Activo.
    onb = owner_client.get("/onboarding-codi")
    assert onb.status_code == 200
    assert "Puente Activo de 3 Fases" in onb.text
    assert "Fase 1 · Hoy" in onb.text
    assert "Fase 2 · Horas 24 y 48" in onb.text
    assert "Fase 3 · Días 3 a 5" in onb.text

    # 2. Owner onboards a new helper assigned to A17 from /panel.
    panel = owner_client.get("/panel")
    assert panel.status_code == 200
    assert "Equipo y ayudantes (rol solo lectura)" in panel.text

    created_resp = owner_client.post(
        "/panel/helpers",
        data={
            "csrf_token": owner_csrf,
            "display_name": "Beto · Cocina",
            "assign_order_id": "A17",
        },
    )
    assert created_resp.status_code == 200
    assert created_resp.headers.get("cache-control") == "no-store"
    assert "Beto · Cocina" in created_resp.text
    code_match = re.search(r"<code>(tavi_pilot_[A-Za-z0-9_-]+)</code>", created_resp.text)
    assert code_match is not None
    access_code = code_match.group(1)

    # 3. Helper redeems one-time code, sees ONLY A17 on /cocina, and gets 403 on /panel & /chat.
    helper_client = TestClient(app, base_url="https://tavi.example.mx")
    login_resp = helper_client.post(
        "/login/pilot",
        data={"code": access_code},
        headers={"Origin": "https://tavi.example.mx", "Sec-Fetch-Site": "same-origin"},
        follow_redirects=False,
    )
    assert login_resp.status_code == 303
    assert login_resp.headers["location"] == "/cocina"

    cocina = helper_client.get("/cocina")
    assert cocina.status_code == 200
    assert "A17" in cocina.text
    assert "B18" not in cocina.text
    assert "Ana" not in cocina.text
    assert helper_client.get("/panel").status_code == 403
    assert helper_client.get("/chat").status_code == 403

    # 4. Owner offboards Beto from /panel; helper session is immediately revoked.
    members = identity.list_shop_members(
        actor=identity.authenticate_web_session(owner_tok)[0],
    )
    beto = next(m for m in members if m["display_name"] == "Beto · Cocina")
    offboard_resp = owner_client.post(
        f"/panel/members/{beto['person_id']}/offboard",
        data={"csrf_token": owner_csrf},
        follow_redirects=False,
    )
    assert offboard_resp.status_code == 303
    assert offboard_resp.headers["location"] == "/panel?msg=member_offboarded"

    revoked_check = helper_client.get("/cocina", follow_redirects=False)
    assert revoked_check.status_code == 303
    assert revoked_check.headers["location"].startswith("/login")
