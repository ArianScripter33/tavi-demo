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

from tavi.db.connection import open_connection
from tavi.domain.clabe import mask_clabe, validate_mx_clabe, validate_optional_rfc
from tavi.domain.errors import ValidationError
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.onboarding import PeyBankAccountClient
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.web.app import create_app
from tavi.web.security import SESSION_COOKIE_NAME
from tests.contracts._schemas import MCP_ALLOWED_TOOLS, MCP_FORBIDDEN_TOOLS
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.journeys

# Synthetic CLABE with valid Banxico 3-7-1 checksum (012180001234567899 -> check digit 9)
_SYNTHETIC_VALID_CLABE = "012180001234567899"
_SYNTHETIC_INVALID_CLABE = "012180001234567890"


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


def test_banxico_clabe_checksum_validator_and_masking() -> None:
    assert validate_mx_clabe(_SYNTHETIC_VALID_CLABE) == _SYNTHETIC_VALID_CLABE
    assert validate_mx_clabe("0121 8000-1234 5678 99") == _SYNTHETIC_VALID_CLABE
    assert mask_clabe(_SYNTHETIC_VALID_CLABE) == "CLABE ****7899"

    with pytest.raises(ValidationError):
        validate_mx_clabe(_SYNTHETIC_INVALID_CLABE)
    with pytest.raises(ValidationError):
        validate_mx_clabe("12345")
    with pytest.raises(ValidationError):
        validate_mx_clabe("01218000123456789A")

    assert validate_optional_rfc("", entity="PERSON") is None
    assert validate_optional_rfc("xaxx010101000", entity="PERSON") == "XAXX010101000"
    assert validate_optional_rfc("ABC010101AB1", entity="BUSINESS") == "ABC010101AB1"
    with pytest.raises(ValidationError):
        validate_optional_rfc("ABC010101AB1", entity="PERSON")


def test_pey_bank_account_client_registers_and_queries_codi_status() -> None:
    secret = "whsec_" + base64.b64encode(b"onboarding-pey-client-secret-32b").decode("ascii")
    cfg = PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-onb",
        base_url="https://synthetic.pey.local",
        api_key="sk_synthetic_onb",
        webhook_secret=secret,
    )
    captured: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/bank-account":
            captured.append(json.loads(request.content.decode("utf-8")))
            return httpx.Response(
                200,
                json={"id": "01JBAVWE4NS5TGXHWGMX3KH23Q", "codiStatus": "PENDING"},
            )
        if (
            request.method == "GET"
            and request.url.path == "/bank-account/01JBAVWE4NS5TGXHWGMX3KH23Q"
        ):
            return httpx.Response(
                200,
                json={"id": "01JBAVWE4NS5TGXHWGMX3KH23Q", "codiStatus": "ACTIVE"},
            )
        return httpx.Response(404)

    client = PeyBankAccountClient(cfg, transport=httpx.MockTransport(handler))
    reg = client.register_bank_account(
        alias="Obrador Demo",
        legal_name="Ana López",
        clabe=_SYNTHETIC_VALID_CLABE,
        entity="PERSON",
        tax_id="XAXX010101000",
    )
    assert reg.bank_account_id == "01JBAVWE4NS5TGXHWGMX3KH23Q"
    assert reg.codi_status == "PENDING"
    assert reg.masked_destination == "CLABE ****7899"
    assert captured[0]["entity"] == "PERSON"
    assert captured[0]["taxId"] == "XAXX010101000"

    status = client.get_bank_account(reg.bank_account_id)
    assert status["codiStatus"] == "ACTIVE"


def test_day_one_value_web_onboarding_zero_clabe_storage_and_webhook_activation(dsn: str) -> None:
    """Day-1 Value: pending shop works for orders/kitchen -> web onboarding -> webhook activates."""
    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    # Day 1 before CoDi onboarding: no receiving bank account configured yet
    identity.set_shop_bank_account_status(
        shop_id="obrador-A",
        active_bank_account_id=None,
        bank_account_active=False,
        masked_destination="Pendiente de alta CoDi",
    )

    secret = "whsec_" + base64.b64encode(b"onboarding-webhook-secret-32byte").decode("ascii")
    pey_cfg = PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-onb-e2e",
        base_url="https://synthetic.pey.local",
        api_key="sk_synthetic_onb_e2e",
        webhook_secret=secret,
    )
    worker = ReconciliationWorker(
        dsn,
        pey_cfg,
        PeyTransactionClient(
            pey_cfg, transport=httpx.MockTransport(lambda _r: httpx.Response(404))
        ),
    )
    app = create_app(
        dsn,
        workers_by_binding={"primary": worker},
        public_base_url="https://tavi.example.mx",
        enable_demo_login=True,
    )

    with TestClient(app) as client:
        # 1. Agent discovery advertises onboarding_url & day_one_capabilities; MCP stays closed
        manifest = client.get("/.well-known/tavi-agent.json").json()
        assert manifest["onboarding_url"] == "https://tavi.example.mx/onboarding-codi"
        assert manifest["bank_onboarding_channel"] == "authenticated_web_only_never_chat_or_mcp"
        assert "create_order" in manifest["day_one_capabilities"]
        assert set(manifest["tools"]) == MCP_ALLOWED_TOOLS
        assert "change_bank_account" in MCP_FORBIDDEN_TOOLS
        assert "change_bank_account" not in manifest["tools"]

        # 2. Day 1: Owner creates order & chats even while Banxico is PENDING
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        csrf = seeded["owner_csrf_token"]
        create_turn = client.post(
            "/v1/chat/turn",
            json={
                "message": (
                    "Anota un pastel de fresa de 800 con 400 de anticipo para Sofía 2026-12-12"
                ),
                "action": "",
            },
            headers={"X-CSRF-Token": csrf},
        )
        assert create_turn.status_code == 200
        assert create_turn.json()["orders"][0]["delivery_date"] == "2026-12-12"

        # Asking to collect CoDi before activation redirects gracefully to /onboarding-codi
        prep_turn = client.post(
            "/v1/chat/turn",
            json={"message": "Preparar cobro CoDi para A17", "action": "prepare:A17"},
            headers={"X-CSRF-Token": csrf},
        )
        assert prep_turn.status_code == 200
        assert "/onboarding-codi" in prep_turn.json()["text"]

        # Zero-CLABE-in-chat guard redirects CLABE/onboarding questions to /onboarding-codi
        clabe_turn = client.post(
            "/v1/chat/turn",
            json={"message": "¿Cómo doy de alta mi CLABE para activar CoDi?", "action": ""},
            headers={"X-CSRF-Token": csrf},
        )
        assert clabe_turn.status_code == 200
        assert "/onboarding-codi" in clabe_turn.json()["text"]

        # 3. Fast web onboarding validates Banxico CLABE + CSRF + Terms; never stores raw CLABE
        onb_get = client.get("/onboarding-codi")
        assert onb_get.status_code == 200
        assert "Valor desde el Día 1" in onb_get.text
        assert "Pendiente en Banxico" in onb_get.text
        csrf_match = re.search(r"name='csrf_token' value='([^']+)'", onb_get.text)
        assert csrf_match is not None
        form_csrf = csrf_match.group(1)

        # Invalid CLABE checksum rejected cleanly
        bad_clabe = client.post(
            "/onboarding-codi",
            data={
                "csrf_token": form_csrf,
                "legal_name": "Ana López",
                "clabe": _SYNTHETIC_INVALID_CLABE,
                "entity": "PERSON",
                "terms_accepted": "yes",
            },
            follow_redirects=False,
        )
        assert bad_clabe.status_code == 303
        assert bad_clabe.headers["location"] == "/onboarding-codi?err=invalid_clabe"

        # Valid CLABE + Terms succeeds
        ok_onb = client.post(
            "/onboarding-codi",
            data={
                "csrf_token": form_csrf,
                "legal_name": "Ana López",
                "clabe": _SYNTHETIC_VALID_CLABE,
                "entity": "PERSON",
                "tax_id": "XAXX010101000",
                "terms_accepted": "yes",
            },
            follow_redirects=False,
        )
        assert ok_onb.status_code == 303
        assert ok_onb.headers["location"] == "/onboarding-codi?msg=submitted"

        # Assert raw 18-digit CLABE NEVER persisted anywhere in shops or audit_log
        with open_connection(dsn) as conn:
            shop_row = conn.execute(
                "SELECT bank_account_active, masked_destination FROM shops WHERE id = 'obrador-A'"
            ).fetchone()
            audit_rows = conn.execute("SELECT details_json::text AS txt FROM audit_log").fetchall()
        assert shop_row is not None
        assert bool(shop_row["bank_account_active"]) is False
        assert shop_row["masked_destination"] == "CLABE ****7899"
        assert all(_SYNTHETIC_VALID_CLABE not in str(r["txt"]) for r in audit_rows)

        # Simulate Pey returning the PENDING ULID while Banxico validates (up to 5 business days)
        identity.set_shop_bank_account_status(
            shop_id="obrador-A",
            active_bank_account_id="01JBAVWE4NS5TGXHWGMX3KH23Q",
            bank_account_active=False,
            masked_destination="CLABE ****7899",
        )

        # 4. Signed Pey bank_account.updated (ACTIVE) unlocks CoDi automatically!
        raw_wh, hdrs = _sign_webhook(
            secret,
            "deliv-ba-active-1",
            {
                "type": "bank_account.updated",
                "bankAccountId": "01JBAVWE4NS5TGXHWGMX3KH23Q",
                "codiStatus": "ACTIVE",
            },
        )
        assert (
            client.post("/callbacks/pey/primary", content=raw_wh, headers=hdrs).status_code == 200
        )
        worker.process_pending_inbox()

        with open_connection(dsn) as conn:
            activated_row = conn.execute(
                "SELECT bank_account_active FROM shops WHERE id = 'obrador-A'"
            ).fetchone()
        assert activated_row is not None
        assert bool(activated_row["bank_account_active"]) is True

        owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])
        req = orders.create_payment_request(
            actor=owner_actor,
            order_id="A17",
            order_revision=1,
            idempotency_key="post-activation-a17",
        )
        assert req["request_id"].startswith("req_")
        assert req["masked_destination"] == "CLABE ****7899"
