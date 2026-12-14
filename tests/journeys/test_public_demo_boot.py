from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime

import httpx
import pytest
from fastapi.testclient import TestClient
from standardwebhooks.webhooks import Webhook

from tavi.db.connection import open_connection
from tavi.domain.errors import ValidationError
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.runtime.demo_boot import ensure_synthetic_demo_seeded
from tavi.runtime.server import create_runtime_app
from tavi.runtime.settings import RuntimeSettings
from tavi.whatsapp.client import WhatsAppCloudClient
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.service import WhatsAppChannelService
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


def test_paas_env_fallbacks_and_fail_closed_auto_seed() -> None:
    cfg = RuntimeSettings.from_env(
        {
            "TAVI_DATABASE_URL": "postgresql://demo:demo@127.0.0.1:5432/tavi",
            "PORT": "10000",
            "RENDER_EXTERNAL_URL": "https://tavi-demo.onrender.com/",
            "TAVI_ENABLE_DEMO_LOGIN": "true",
            "TAVI_AUTO_SEED_DEMO": "true",
        }
    )
    assert cfg.port == 10000
    assert cfg.public_base_url == "https://tavi-demo.onrender.com"
    assert cfg.enable_demo_login is True
    assert cfg.auto_seed_demo is True

    with pytest.raises(ValidationError):
        RuntimeSettings.from_env(
            {
                "TAVI_DATABASE_URL": "postgresql://demo:demo@127.0.0.1:5432/tavi",
                "TAVI_AUTO_SEED_DEMO": "true",
            }
        )


def test_ensure_synthetic_demo_seeded_is_idempotent_across_restarts(dsn: str) -> None:
    assert ensure_synthetic_demo_seeded(dsn) is True
    assert ensure_synthetic_demo_seeded(dsn) is False

    with open_connection(dsn) as conn:
        order_count = conn.execute(
            "SELECT COUNT(*) AS n FROM orders WHERE shop_id = 'obrador-A'"
        ).fetchone()
    assert order_count is not None
    assert int(order_count["n"]) == 2


def test_public_demo_runtime_app_boots_and_serves_juror_surfaces(dsn: str) -> None:
    settings = RuntimeSettings.from_env(
        {
            "TAVI_DATABASE_URL": dsn,
            "TAVI_HOST": "127.0.0.1",
            "PORT": "8000",
            "RENDER_EXTERNAL_URL": "https://tavi-demo.onrender.com",
            "TAVI_ENABLE_DEMO_LOGIN": "true",
            "TAVI_AUTO_SEED_DEMO": "true",
        }
    )
    app = create_runtime_app(settings)
    with TestClient(app) as client:
        for path in (
            "/healthz",
            "/",
            "/simulador",
            "/ficha",
            "/evidencia",
            "/login",
            "/.well-known/tavi-agent.json",
        ):
            resp = client.get(path)
            assert resp.status_code == 200, f"Expected 200 for {path}, got {resp.status_code}"
        for head_path in ("/", "/privacidad", "/ficha", "/healthz", "/evidencia"):
            head_resp = client.head(head_path)
            assert head_resp.status_code == 200, (
                f"Expected 200 for HEAD {head_path}, got {head_resp.status_code}"
            )
        manifest = client.get("/.well-known/tavi-agent.json").json()
        assert manifest["onboarding_url"] == "https://tavi-demo.onrender.com/onboarding-codi"


def test_pey_test_account_null_id_reconciles_and_sends_proactive_whatsapp_once(dsn: str) -> None:
    """C6 flow: null bankAccountId + exact tavi_attempt_ref reconciles A17 & alerts WhatsApp."""
    ensure_synthetic_demo_seeded(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    identity.set_shop_bank_account_status(
        shop_id="obrador-A",
        active_bank_account_id="default",
        bank_account_active=True,
        masked_destination="Cuenta pruebas Pey",
    )
    _, owner_tok, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner_actor, _ = identity.authenticate_web_session(owner_tok)
    orders.create_order(
        actor=owner_actor,
        idempotency_key="c6-proactive-a17",
        order_id="C6A",
        reference="C6A",
        customer_alias="Ana",
        product="Pastel de chocolate",
        total_cents=2,
        deposit_cents=1,
    )
    req = orders.create_payment_request(
        actor=owner_actor,
        order_id="C6A",
        order_revision=1,
        idempotency_key="c6-proactive-req",
    )

    captured_ref: dict[str, str] = {}

    def _pey_issue_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        captured_ref["ref"] = str(body["metadata"]["tavi_attempt_ref"])
        return httpx.Response(
            201,
            json={"id": "qr_c6_live_01", "qrString": "CODI_QR_DATA", "status": "PENDING"},
        )

    pey_secret = "whsec_" + base64.b64encode(b"c6-proactive-pey-webhook-secret1").decode("ascii")
    pey_cfg = PeyIntegrationConfig(
        environment="production",
        integration_id="pey-c6",
        base_url="https://api.pey.synthetic",
        api_key="sk_synthetic_c6",
        webhook_secret=pey_secret,
        allow_test_account_null_id=True,
    )
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(pey_cfg, transport=httpx.MockTransport(_pey_issue_handler)),
    )
    issuance.approve_and_issue(actor=owner_actor, payment_request_id=str(req["request_id"]))

    wa_sent: list[dict[str, object]] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        wa_sent.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": f"wamid.alert.{len(wa_sent)}"}]})

    wa_access = "synthetic-access-fixture"
    wa_app = "synthetic-app-fixture"
    wa_verify = "synthetic-verify-fixture"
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
    og_c6, _ = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="wa-owner-c6",
        scopes=["orders:read", "orders:write", "requests:prepare"],
    )
    wa_service.link_phone(
        actor=owner_actor,
        person_id="duena-ficticia",
        client_grant_id=og_c6,
        wa_id="525663984554",
    )
    wa_service.register_owner_notify_target(shop_id="obrador-A", wa_id="525663984554")

    def _pey_tx_handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "id": "tx_c6_real_01",
                "status": "PAID",
                "amount": 0.01,
                "currency": "MXN",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": "qr_c6_live_01",
                "metadata": {"externalMetadata": {"tavi_attempt_ref": captured_ref["ref"]}},
            },
        )

    worker = ReconciliationWorker(
        dsn,
        pey_cfg,
        PeyTransactionClient(pey_cfg, transport=httpx.MockTransport(_pey_tx_handler)),
        on_payment_applied=wa_service.notify_payment_applied,
    )
    raw_wh = json.dumps(
        {
            "type": "codi.qr.payment_received",
            "data": {
                "codiQrId": "qr_c6_live_01",
                "transactionId": "tx_c6_real_01",
                "bankAccountId": None,
                "amount": 0.01,
            },
        }
    ).encode("utf-8")
    ts = int(time.time())
    sig = Webhook(pey_secret).sign("msg_c6_1", datetime.fromtimestamp(ts, tz=UTC), raw_wh.decode())
    hdrs = {"webhook-id": "msg_c6_1", "webhook-timestamp": str(ts), "webhook-signature": sig}
    assert worker.ingest_webhook(raw_body=raw_wh, headers=hdrs, now_timestamp=ts) == "persisted"
    assert worker.process_pending_inbox() == 1
    # Replay same delivery -> idempotent, zero duplicate WhatsApp alerts
    assert (
        worker.ingest_webhook(raw_body=raw_wh, headers=hdrs, now_timestamp=ts)
        == "idempotent_duplicate"
    )
    assert worker.process_pending_inbox() == 0

    order_after = orders.get_order(actor=owner_actor, order_id="C6A")
    assert order_after["ready_to_prepare"] is True
    assert len(wa_sent) == 1
    body_text = str(wa_sent[0]["text"]["body"])  # type: ignore[index]
    assert "C6A" in body_text
    assert "Ana" in body_text
    assert "MXN 0.01" in body_text
    assert "Listo para preparar" in body_text
