from __future__ import annotations

import hashlib
import hmac
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts.build_public_bundle import build_public_bundle
from tavi.chat.deterministic import DeterministicChatAgent
from tavi.db.connection import open_connection
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.runtime.settings import RuntimeSettings
from tavi.web.app import create_app
from tavi.web.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from tavi.whatsapp.client import WhatsAppCloudClient
from tavi.whatsapp.config import WhatsAppCloudConfig
from tavi.whatsapp.service import WhatsAppChannelService
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.whatsapp

REPO_ROOT = Path(__file__).resolve().parents[2]
_TEST_PHONE_NUMBER_ID = "109876543210987"
_TEST_APP_KEY = "synthetic-meta-app-key-for-tests"
_TEST_VERIFY_VALUE = "synthetic-meta-verify-value-for-tests"
_TEST_ACCESS_VALUE = "synthetic-meta-access-value-for-tests"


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


def _sign_meta_payload(raw_body: bytes, signing_key: str = _TEST_APP_KEY) -> str:
    digest = hmac.new(signing_key.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _wait_for_inbox_drained(dsn: str, *, timeout_seconds: float = 10.0) -> None:
    """Wait until the FastAPI lifespan WhatsApp worker drains pending/processing rows."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        with open_connection(dsn) as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS c
                FROM whatsapp_webhook_inbox
                WHERE status IN ('pending', 'processing')
                """
            ).fetchone()
        if row is not None and int(row["c"]) == 0:
            return
        time.sleep(0.01)
    raise AssertionError("Timed out waiting for whatsapp_webhook_inbox to drain")


def _ingest_and_drain(
    service: WhatsAppChannelService,
    *,
    raw_body: bytes,
    signature_header: str | None = None,
) -> dict[str, Any]:
    sig = _sign_meta_payload(raw_body) if signature_header is None else signature_header
    result = service.handle_webhook(raw_body=raw_body, signature_header=sig)
    service.process_pending_inbox()
    return result


def _build_text_webhook(
    *,
    wamid: str,
    sender: str,
    body: str,
    phone_number_id: str = _TEST_PHONE_NUMBER_ID,
) -> bytes:
    payload: dict[str, Any] = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba_123",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": sender,
                                    "timestamp": "1765300000",
                                    "type": "text",
                                    "text": {"body": body},
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _build_button_webhook(
    *,
    wamid: str,
    sender: str,
    button_id: str,
    button_title: str,
    phone_number_id: str = _TEST_PHONE_NUMBER_ID,
) -> bytes:
    payload: dict[str, Any] = {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "waba_123",
                "changes": [
                    {
                        "field": "messages",
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {"phone_number_id": phone_number_id},
                            "messages": [
                                {
                                    "id": wamid,
                                    "from": sender,
                                    "timestamp": "1765300001",
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "button_reply",
                                        "button_reply": {
                                            "id": button_id,
                                            "title": button_title,
                                        },
                                    },
                                }
                            ],
                        },
                    }
                ],
            }
        ],
    }
    return json.dumps(payload, separators=(",", ":")).encode("utf-8")


def _make_wa_app(
    dsn: str,
    *,
    public_base_url: str = "https://tavi.example.mx",
    whatsapp_wa_me_url: str | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    sent_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == f"/v27.0/{_TEST_PHONE_NUMBER_ID}/messages"
        assert request.headers.get("authorization") == f"Bearer {_TEST_ACCESS_VALUE}"
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent_payloads.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.out.{len(sent_payloads)}"}]})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_handler))
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=client,
        public_base_url=public_base_url,
    )
    app = create_app(
        dsn,
        public_base_url=public_base_url,
        whatsapp_wa_me_url=whatsapp_wa_me_url,
        whatsapp_service=service,
    )
    return app, sent_payloads


def test_webhook_get_verification_and_unconfigured_404(dsn: str) -> None:
    app_unconfigured = create_app(dsn)
    with TestClient(app_unconfigured) as client:
        assert client.get("/callbacks/whatsapp").status_code == 404
        assert client.post("/callbacks/whatsapp", content=b"{}").status_code == 404

    app, _ = _make_wa_app(dsn)
    with TestClient(app) as client:
        ok = client.get(
            "/callbacks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": _TEST_VERIFY_VALUE,
                "hub.challenge": "1158201444",
            },
        )
        assert ok.status_code == 200
        assert ok.text == "1158201444"
        assert ok.headers["content-type"].startswith("text/plain")

        bad_token = client.get(
            "/callbacks/whatsapp",
            params={
                "hub.mode": "subscribe",
                "hub.verify_token": "wrong-token",
                "hub.challenge": "1158201444",
            },
        )
        assert bad_token.status_code == 403

        bad_mode = client.get(
            "/callbacks/whatsapp",
            params={
                "hub.mode": "unsubscribe",
                "hub.verify_token": _TEST_VERIFY_VALUE,
                "hub.challenge": "1158201444",
            },
        )
        assert bad_mode.status_code == 403

        missing = client.get("/callbacks/whatsapp", params={"hub.mode": "subscribe"})
        assert missing.status_code == 422


def test_webhook_post_rejects_missing_invalid_or_tampered_signature(dsn: str) -> None:
    app, sent = _make_wa_app(dsn)
    raw = _build_text_webhook(wamid="wamid.sig.1", sender="5215511112222", body="Hola")
    valid_sig = _sign_meta_payload(raw)

    with TestClient(app) as client:
        assert client.post("/callbacks/whatsapp", content=raw).status_code == 403
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw,
                headers={"X-Hub-Signature-256": "md5=deadbeef"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw,
                headers={"X-Hub-Signature-256": "sha256=" + ("0" * 64)},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw, signing_key="wrong-key")},
            ).status_code
            == 403
        )
        tampered = raw.replace(b"Hola", b"Holb")
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=tampered,
                headers={"X-Hub-Signature-256": valid_sig},
            ).status_code
            == 403
        )

    assert sent == []
    conn = open_connection(dsn)
    try:
        row = conn.execute("SELECT COUNT(*) AS c FROM whatsapp_inbound_messages").fetchone()
        assert row is not None
        assert int(row["c"]) == 0
    finally:
        conn.close()


def test_unlinked_onboarding_buttons_example_mcp_prompt_and_human_handoff(dsn: str) -> None:
    app, sent = _make_wa_app(dsn, public_base_url="https://tavi.example.mx")
    sender = "5215512345678"

    with TestClient(app) as client:
        # 1. Initial onboarding greeting -> 3 interactive buttons (all <= 20 chars)
        raw1 = _build_text_webhook(
            wamid="wamid.onb.1",
            sender=sender,
            body="Quiero registrar mi primer pedido",
        )
        r1 = client.post(
            "/callbacks/whatsapp",
            content=raw1,
            headers={"X-Hub-Signature-256": _sign_meta_payload(raw1)},
        )
        assert r1.status_code == 200
        assert r1.json() == {"status": "ok", "processed": 1, "duplicates": 0}
        _wait_for_inbox_drained(dsn)
        assert len(sent) == 1
        assert sent[0]["type"] == "interactive"
        buttons = sent[0]["interactive"]["action"]["buttons"]
        assert len(buttons) == 3
        for btn in buttons:
            assert len(btn["reply"]["title"]) <= 20

        # 2. Tap 'Ver ejemplo' -> synthetic Ana/Luis MXN 350.00 example
        raw2 = _build_button_webhook(
            wamid="wamid.onb.2",
            sender=sender,
            button_id="wa_example",
            button_title="Ver ejemplo",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw2,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw2)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        assert "Ejemplo · datos sintéticos" in sent[1]["text"]["body"]
        assert "MXN 350.00" in sent[1]["text"]["body"]
        assert "https://tavi.example.mx/demo" in sent[1]["text"]["body"]

        # 3. Tap 'Conectar agentes' -> forwardable MCP prompt
        raw3 = _build_button_webhook(
            wamid="wamid.onb.3",
            sender=sender,
            button_id="wa_connect_mcp",
            button_title="Conectar agentes",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw3,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw3)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        mcp_intro = sent[2]["text"]["body"]
        mcp_body = sent[3]["text"]["body"]
        assert "Muse" in mcp_intro
        assert "Alter" in mcp_intro
        assert "Claude Code" in mcp_intro
        assert "Codex" in mcp_intro
        assert "https://tavi.example.mx/" in mcp_body
        assert "https://tavi.example.mx/ficha" in mcp_body
        assert "https://tavi.example.mx/.well-known/tavi-agent.json" in mcp_body
        assert "https://tavi.example.mx/mcp" in mcp_body
        assert "solo lectura" in mcp_body
        assert "Reenvía este mensaje" not in mcp_body

        # 4. Human handoff compliance
        raw4 = _build_text_webhook(wamid="wamid.onb.4", sender=sender, body="soporte")
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw4,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw4)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        assert "https://tavi.example.mx/ficha" in sent[4]["text"]["body"]
    assert "un operador revisará" not in sent[4]["text"]["body"]


def test_wamid_idempotency_and_status_only_webhook(dsn: str) -> None:
    app, sent = _make_wa_app(dsn)
    raw = _build_text_webhook(wamid="wamid.dup.1", sender="5215599990000", body="Hola")
    sig = _sign_meta_payload(raw)

    with TestClient(app) as client:
        first = client.post(
            "/callbacks/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig}
        )
        second = client.post(
            "/callbacks/whatsapp", content=raw, headers={"X-Hub-Signature-256": sig}
        )
        assert first.status_code == 200
        assert first.json() == {"status": "ok", "processed": 1, "duplicates": 0}
        assert second.status_code == 200
        assert second.json() == {"status": "duplicate", "processed": 0, "duplicates": 1}
        _wait_for_inbox_drained(dsn)
        assert len(sent) == 1

        status_only = json.dumps(
            {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "id": "waba_123",
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "messaging_product": "whatsapp",
                                    "statuses": [{"id": "wamid.out.1", "status": "delivered"}],
                                },
                            }
                        ],
                    }
                ],
            }
        ).encode("utf-8")
        st_resp = client.post(
            "/callbacks/whatsapp",
            content=status_only,
            headers={"X-Hub-Signature-256": _sign_meta_payload(status_only)},
        )
        assert st_resp.status_code == 200
        assert st_resp.json() == {"status": "ok", "processed": 0, "duplicates": 0}
        assert len(sent) == 1


def test_linked_owner_order_and_request_without_auto_approval_plus_kitchen_isolation_and_revocation(
    dsn: str,
) -> None:
    seeded = seed_synthetic_demo(dsn)
    app, sent = _make_wa_app(dsn, public_base_url="https://tavi.example.mx")

    owner_phone = "5215510000001"
    kitchen_phone = "5215510000002"

    # Fetch seeded owner & kitchen person_id and client_grant IDs for obrador-A.
    shop_id = "obrador-A"
    conn = open_connection(dsn)
    try:
        rows = conn.execute(
            """
            SELECT g.id AS grant_id, g.person_id, m.role
            FROM client_grants g
            JOIN memberships m ON m.shop_id = g.shop_id AND m.person_id = g.person_id
            WHERE g.shop_id = %s
            """,
            (shop_id,),
        ).fetchall()
        by_role = {str(r["role"]): (str(r["person_id"]), str(r["grant_id"])) for r in rows}
    finally:
        conn.close()

    owner_person_id, owner_grant_id = by_role["owner"]
    kitchen_person_id, kitchen_grant_id = by_role["kitchen"]

    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        csrf_headers = {CSRF_HEADER_NAME: seeded["owner_csrf_token"]}

        owner_link_resp = client.post(
            "/v1/whatsapp/links",
            headers=csrf_headers,
            json={
                "person_id": owner_person_id,
                "client_grant_id": owner_grant_id,
                "wa_id": f"+{owner_phone}",
            },
        )
        assert owner_link_resp.status_code == 201
        owner_link_id = owner_link_resp.json()["link_id"]

        kitchen_link_resp = client.post(
            "/v1/whatsapp/links",
            headers=csrf_headers,
            json={
                "person_id": kitchen_person_id,
                "client_grant_id": kitchen_grant_id,
                "wa_id": kitchen_phone,
            },
        )
        assert kitchen_link_resp.status_code == 201

        # 1. Owner creates order C19 via WhatsApp
        raw_create = _build_text_webhook(
            wamid="wamid.own.create",
            sender=owner_phone,
            body="pedido C19 | Pastel de fresa | 800.00 | 400.00 | Sofia",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw_create,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw_create)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        assert "C19" in sent[-1]["text"]["body"]
        assert "MXN 400.00" in sent[-1]["text"]["body"]

        # 2. Owner prepares request via WhatsApp -> gets /approve/{id} URL, ZERO auto-approval
        raw_charge = _build_text_webhook(
            wamid="wamid.own.charge",
            sender=owner_phone,
            body="cobrar C19",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw_charge,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw_charge)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        charge_body = sent[-1]["text"]["body"]
        assert "https://tavi.example.mx/approve/req_" in charge_body
        assert "nunca autoaprueba" in charge_body.lower()

        # Verify in PG17: payment_request is pending_approval; 0 approvals, 0 issuance_attempts
        conn = open_connection(dsn)
        try:
            pr = conn.execute(
                "SELECT state FROM payment_requests WHERE shop_id = %s",
                (shop_id,),
            ).fetchall()
            assert len(pr) == 1
            assert str(pr[0]["state"]) == "awaiting_confirmation"
            approvals_cnt = conn.execute("SELECT COUNT(*) AS c FROM approvals").fetchone()
            attempts_cnt = conn.execute("SELECT COUNT(*) AS c FROM issuance_attempts").fetchone()
            assert approvals_cnt is not None
            assert int(approvals_cnt["c"]) == 0
            assert attempts_cnt is not None
            assert int(attempts_cnt["c"]) == 0
        finally:
            conn.close()

        # 3. Kitchen lists orders via WhatsApp -> sees ONLY assigned A17, ZERO customer alias
        raw_k_list = _build_text_webhook(
            wamid="wamid.kit.list",
            sender=kitchen_phone,
            body="pendientes",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw_k_list,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw_k_list)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        k_body = sent[-1]["text"]["body"]
        assert "A17" in k_body
        assert "Ana" not in k_body
        assert "Luis" not in k_body
        assert "Sofia" not in k_body
        assert "C19" not in k_body

        # 4. Kitchen cannot create order or prepare charge
        raw_k_charge = _build_text_webhook(
            wamid="wamid.kit.charge",
            sender=kitchen_phone,
            body="cobrar A17",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw_k_charge,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw_k_charge)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        assert "no tiene permiso" in sent[-1]["text"]["body"].lower()

        # 5. Instant revocation: revoke owner's WhatsApp link -> falls back to unlinked onboarding
        rev = client.post(f"/v1/whatsapp/links/{owner_link_id}/revoke", headers=csrf_headers)
        assert rev.status_code == 200

        raw_after_rev = _build_text_webhook(
            wamid="wamid.own.revoked",
            sender=owner_phone,
            body="pendientes",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw_after_rev,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw_after_rev)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        assert sent[-1]["type"] == "interactive"
        assert "C19" not in json.dumps(sent[-1])

        # 6. Instant revocation via underlying client_grant revocation (kitchen)
        rev_client = client.post(f"/v1/clients/{kitchen_grant_id}/revoke", headers=csrf_headers)
        assert rev_client.status_code == 200

        raw_k_after = _build_text_webhook(
            wamid="wamid.kit.revoked",
            sender=kitchen_phone,
            body="pendientes",
        )
        assert (
            client.post(
                "/callbacks/whatsapp",
                content=raw_k_after,
                headers={"X-Hub-Signature-256": _sign_meta_payload(raw_k_after)},
            ).status_code
            == 200
        )
        _wait_for_inbox_drained(dsn)
        assert sent[-1]["type"] == "interactive"
        assert "A17" not in json.dumps(sent[-1])

    # 7. PII check: raw phone numbers NEVER stored in PostgreSQL tables
    conn = open_connection(dsn)
    try:
        link_rows = conn.execute("SELECT wa_id_hash FROM whatsapp_channel_links").fetchall()
        msg_rows = conn.execute("SELECT sender_hash FROM whatsapp_inbound_messages").fetchall()
        for r in link_rows:
            val = str(r["wa_id_hash"])
            assert len(val) == 64
            assert owner_phone not in val
            assert kitchen_phone not in val
        for r in msg_rows:
            val = str(r["sender_hash"])
            assert len(val) == 64
            assert owner_phone not in val
            assert kitchen_phone not in val
    finally:
        conn.close()


def test_secrets_redaction_landing_disclaimers_and_public_bundle(dsn: str, tmp_path: Path) -> None:
    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
    )
    assert _TEST_ACCESS_VALUE not in repr(cfg)
    assert _TEST_APP_KEY not in repr(cfg)
    assert _TEST_VERIFY_VALUE not in repr(cfg)

    settings = RuntimeSettings(
        database_url=dsn,
        whatsapp_phone_number_id=_TEST_PHONE_NUMBER_ID,
        whatsapp_access_token=_TEST_ACCESS_VALUE,
        whatsapp_app_secret=_TEST_APP_KEY,
        whatsapp_verify_token=_TEST_VERIFY_VALUE,
    )
    assert _TEST_ACCESS_VALUE not in repr(settings)
    assert _TEST_APP_KEY not in repr(settings)
    assert _TEST_VERIFY_VALUE not in repr(settings)
    assert settings.to_whatsapp_config() is not None

    app, _ = _make_wa_app(
        dsn,
        public_base_url="https://tavi.example.mx",
        whatsapp_wa_me_url="https://wa.me/5215500000000?text=Hola",
    )
    with TestClient(app) as client:
        landing = client.get("/")
        assert landing.status_code == 200
        assert "Empezar en WhatsApp" in landing.text
        assert "Sin registro ni dinero real" in landing.text

        manifest = client.get("/.well-known/tavi-agent.json").json()
        assert manifest["whatsapp_webhook_configured"] is True

    exported = build_public_bundle(REPO_ROOT, tmp_path / "bundle")
    assert "src/tavi/whatsapp/service.py" in exported
    assert "db/006_whatsapp.sql" in exported


def test_whatsapp_owner_natural_language_delegates_to_chat_agent_without_auto_approval(
    dsn: str,
) -> None:
    seeded = seed_synthetic_demo(dsn)
    sent_payloads: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent_payloads.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.llm.{len(sent_payloads)}"}]})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_handler))
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=client,
        public_base_url="https://tavi.example.mx",
        chat_agent=DeterministicChatAgent(orders),
    )

    owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])
    clients_list = identity.list_shop_clients(actor=owner_actor)
    owner_cid = next(c["client_id"] for c in clients_list if c["client_name"] == "owner-mcp-demo")
    kitchen_cid = next(
        c["client_id"] for c in clients_list if c["client_name"] == "kitchen-mcp-demo"
    )
    service.link_phone(
        actor=owner_actor,
        person_id="duena-ficticia",
        client_grant_id=str(owner_cid),
        wa_id="5215599990001",
    )
    service.link_phone(
        actor=owner_actor,
        person_id="ayudante-ficticio",
        client_grant_id=str(kitchen_cid),
        wa_id="5215599990002",
    )

    # 1. Owner natural-language order creation via chat_agent
    raw_create = _build_text_webhook(
        wamid="wamid.nl.create.1",
        sender="5215599990001",
        body="Anota un pastel de fresa de 800 con 400 de anticipo para Sofía",
    )
    _ingest_and_drain(service, raw_body=raw_create)
    assert "C19" in sent_payloads[-1]["text"]["body"]

    # 2. Owner natural-language CoDi request -> web approval link, zero auto-approval
    raw_prep = _build_text_webhook(
        wamid="wamid.nl.prep.1",
        sender="5215599990001",
        body="Prepara el cobro CoDi para A17",
    )
    _ingest_and_drain(service, raw_body=raw_prep)
    assert "https://tavi.example.mx/approve/req_" in sent_payloads[-1]["text"]["body"]

    # 3. Kitchen free text NEVER invokes owner chat_agent
    raw_k = _build_text_webhook(
        wamid="wamid.nl.kitchen.1",
        sender="5215599990002",
        body="Prepara el cobro CoDi para A17",
    )
    _ingest_and_drain(service, raw_body=raw_k)
    assert sent_payloads[-1]["type"] == "interactive"

    with open_connection(dsn) as conn:
        approvals = conn.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()
        attempts = conn.execute("SELECT COUNT(*) AS n FROM issuance_attempts").fetchone()
    assert approvals is not None
    assert int(approvals["n"]) == 0
    assert attempts is not None
    assert int(attempts["n"]) == 0


def test_whatsapp_typing_indicator_and_mx_521_retry(dsn: str) -> None:
    """Inbound message fires typing indicator first; MX 521 400 (#131030) retries as 52."""
    raw_requests: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        parsed = json.loads(request.content.decode("utf-8"))
        raw_requests.append(parsed)
        if parsed.get("to") == "5215663984554":
            return httpx.Response(
                400,
                json={"error": {"code": 131030, "message": "Recipient phone number not in list"}},
            )
        return httpx.Response(200, json={"messages": [{"id": f"wamid.ok.{len(raw_requests)}"}]})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_handler))
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=client,
        public_base_url="https://tavi.example.mx",
    )

    raw_in = _build_text_webhook(
        wamid="wamid.mx.typing.1",
        sender="5215663984554",
        body="Hola",
    )
    res = _ingest_and_drain(
        service,
        raw_body=raw_in,
        signature_header=_sign_meta_payload(raw_in),
    )
    assert res == {"status": "ok", "processed": 1, "duplicates": 0}
    assert len(raw_requests) == 3
    assert raw_requests[0] == {
        "messaging_product": "whatsapp",
        "status": "read",
        "message_id": "wamid.mx.typing.1",
        "typing_indicator": {"type": "text"},
    }
    assert raw_requests[1]["to"] == "5215663984554"
    assert raw_requests[2]["to"] == "525663984554"


def test_whatsapp_markdown_normalizer_and_interactive_list_limits() -> None:
    from tavi.domain.errors import ValidationError
    from tavi.whatsapp.client import ListRow, ListSection
    from tavi.whatsapp.service import normalize_whatsapp_markdown

    raw = (
        "### Resumen de hoy\n\n\n"
        "* **A17 · Ana**: anticipo __MXN 350.00__\n"
        "* Abre *https://tavi-demo.onrender.com/beta/enter?code=ab_cd&next=/approve/req_1* ya.\n"
        "* También `https://tavi-demo.onrender.com/ficha`."
    )
    normalized = normalize_whatsapp_markdown(raw)
    assert normalized == (
        "*Resumen de hoy*\n\n"
        "- *A17 · Ana*: anticipo *MXN 350.00*\n"
        "- Abre https://tavi-demo.onrender.com/beta/enter?code=ab_cd&next=/approve/req_1 ya.\n"
        "- También https://tavi-demo.onrender.com/ficha."
    )
    assert "**" not in normalized
    assert "###" not in normalized

    # Meta WhatsApp Cloud API list limits validation
    with pytest.raises(ValidationError, match="1-24"):
        ListRow(id="r1", title="x" * 25)
    with pytest.raises(ValidationError, match="72"):
        ListRow(id="r1", title="A17", description="d" * 73)
    with pytest.raises(ValidationError, match="1-10"):
        ListSection(title="Pedidos", rows=[])

    captured: list[dict[str, Any]] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"messages": [{"id": "wamid.list.1"}]})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_ok_handler))
    res = client.send_interactive_list(
        to_wa_id="5215512345678",
        header="TAVI · Pedidos",
        body="Elige un pedido:",
        footer="Sin autoaprobación",
        button_text="Elegir pedido",
        sections=[
            ListSection(
                title="Pendientes",
                rows=[ListRow(id="wa_prep_order:A17", title="A17 · Ana", description="MXN 350.00")],
            )
        ],
    )
    assert res.ok is True
    assert captured[0]["type"] == "interactive"
    assert captured[0]["interactive"]["type"] == "list"
    assert captured[0]["interactive"]["action"]["button"] == "Elegir pedido"
    assert captured[0]["interactive"]["action"]["sections"][0]["rows"][0]["id"] == (
        "wa_prep_order:A17"
    )
    with pytest.raises(ValidationError, match="1-20"):
        client.send_interactive_list(
            to_wa_id="5215512345678",
            body="Body",
            button_text="b" * 21,
            sections=[ListSection(title="S", rows=[ListRow(id="1", title="R")])],
        )


def test_whatsapp_early_beta_judge_interactive_flow_and_prefilled_wa_me(dsn: str) -> None:
    # 1. Prefilled wa.me on landing + GET /whatsapp redirect (configured vs unconfigured)
    app_no_wa, _ = _make_wa_app(dsn, public_base_url="https://tavi-demo.onrender.com")
    with TestClient(app_no_wa) as client:
        r_fallback = client.get("/whatsapp", follow_redirects=False)
        assert r_fallback.status_code == 302
        assert r_fallback.headers["location"] == "/simulador"

    app_bare_wa, _ = _make_wa_app(
        dsn,
        public_base_url="https://tavi-demo.onrender.com",
        whatsapp_wa_me_url="https://wa.me/5215511112222",
    )
    with TestClient(app_bare_wa) as client:
        landing = client.get("/")
        assert "https://wa.me/5215511112222?text=Hola%2C%20quiero%20probar%20TAVI" in landing.text
        r_wa = client.get("/whatsapp", follow_redirects=False)
        assert r_wa.status_code == 302
        assert r_wa.headers["location"] == (
            "https://wa.me/5215511112222?text=Hola%2C%20quiero%20probar%20TAVI"
        )

    app_custom_wa, _ = _make_wa_app(
        dsn,
        public_base_url="https://tavi-demo.onrender.com",
        whatsapp_wa_me_url="https://wa.me/5215511112222?text=Custom",
    )
    with TestClient(app_custom_wa) as client:
        r_custom = client.get("/whatsapp", follow_redirects=False)
        assert r_custom.status_code == 302
        assert r_custom.headers["location"] == "https://wa.me/5215511112222?text=Custom"

    # 2. Early Beta interactive judge flow (buttons -> list -> approve -> simulate -> cocina)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    sent: list[dict[str, Any]] = []

    def _beta_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/media"):
            return httpx.Response(200, json={"id": "media_beta_qr_1"})
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.beta.{len(sent)}"}]})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    wa_service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_beta_handler)),
        public_base_url="https://tavi-demo.onrender.com",
        chat_agent=DeterministicChatAgent(orders),
        enable_self_serve_beta=True,
        issue_beta_handoff=lambda sid, pid: identity.issue_beta_handoff_code(
            shop_id=sid, person_id=pid
        ),
    )
    beta_app = create_app(
        dsn,
        public_base_url="https://tavi-demo.onrender.com",
        whatsapp_service=wa_service,
        enable_beta_sandbox_approval=True,
        on_beta_payment_simulated=wa_service.notify_payment_applied,
    )

    judge_phone = "5215544443333"
    # Bare prefilled greeting -> instant 3-button welcome (single message, zero double-bubble)
    raw_hi = _build_text_webhook(
        wamid="wamid.judge.1",
        sender=judge_phone,
        body="Hola, quiero probar TAVI",
    )
    _ingest_and_drain(wa_service, raw_body=raw_hi)
    assert len(sent) == 1
    assert sent[-1]["type"] == "interactive"
    assert sent[-1]["interactive"]["type"] == "button"
    welcome = sent[-1]["interactive"]["body"]["text"]
    assert "datos sintéticos" in welcome
    assert "sin dinero real" in welcome
    assert "PostgreSQL" not in welcome
    btn_ids = [b["reply"]["id"] for b in sent[-1]["interactive"]["action"]["buttons"]]
    assert btn_ids == ["wa_charge_a17", "wa_list_orders", "wa_connect_mcp"]

    # Owner "pendientes" and bare "cobrar" -> native interactive list
    for idx, word in enumerate(("pendientes", "cobrar"), start=2):
        raw_list = _build_text_webhook(wamid=f"wamid.judge.{idx}", sender=judge_phone, body=word)
        _ingest_and_drain(wa_service, raw_body=raw_list)
        assert sent[-1]["type"] == "interactive"
        assert sent[-1]["interactive"]["type"] == "list"
        rows = sent[-1]["interactive"]["action"]["sections"][0]["rows"]
        assert any(r["id"] == "wa_prep_order:A17" for r in rows)

    # Tap list_reply wa_prep_order:A17 -> /beta/enter?...&next=/approve/... with 0 approvals
    list_reply_raw = json.dumps(
        {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "waba_123",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"phone_number_id": _TEST_PHONE_NUMBER_ID},
                                "messages": [
                                    {
                                        "id": "wamid.judge.4",
                                        "from": judge_phone,
                                        "timestamp": "1765300004",
                                        "type": "interactive",
                                        "interactive": {
                                            "type": "list_reply",
                                            "list_reply": {
                                                "id": "wa_prep_order:A17",
                                                "title": "A17 · Ana",
                                            },
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        },
        separators=(",", ":"),
    ).encode("utf-8")
    _ingest_and_drain(wa_service, raw_body=list_reply_raw)
    prep_body = str(sent[-1]["text"]["body"])
    assert "https://tavi-demo.onrender.com/beta/enter?" in prep_body
    assert "next=%2Fapprove%2Freq_" in prep_body

    # Tap "mi panel" and "ver cocina" -> 1-tap /beta/enter links
    raw_panel = _build_text_webhook(wamid="wamid.judge.5", sender=judge_phone, body="mi panel")
    _ingest_and_drain(wa_service, raw_body=raw_panel)
    assert "next=%2Fpanel" in str(sent[-1]["text"]["body"])

    raw_cocina = _build_text_webhook(wamid="wamid.judge.6", sender=judge_phone, body="ver cocina")
    _ingest_and_drain(wa_service, raw_body=raw_cocina)
    assert "next=%2Fcocina" in str(sent[-1]["text"]["body"])

    # Approve and simulate payment -> WhatsApp alert contains /beta/enter link to /cocina
    import re

    m_url = re.search(r"https://tavi-demo\.onrender\.com(/beta/enter\?[^\s]+)", prep_body)
    assert m_url is not None
    with TestClient(beta_app, base_url="https://tavi-demo.onrender.com") as judge_client:
        r_enter = judge_client.get(m_url.group(1), follow_redirects=False)
        assert r_enter.status_code == 303
        approve_path = r_enter.headers["location"]
        r_get = judge_client.get(approve_path)
        csrf_m = re.search(r"name='csrf_token' value='([^']+)'", r_get.text)
        assert csrf_m is not None
        csrf_val = csrf_m.group(1)
        assert (
            judge_client.post(
                approve_path, data={"csrf_token": csrf_val, "delivery_mode": "qr"}
            ).status_code
            == 200
        )
        assert (
            judge_client.post(
                f"{approve_path}/simulate-paid", data={"csrf_token": csrf_val}
            ).status_code
            == 200
        )
    alert_body = str(sent[-1]["text"]["body"])
    assert "Abono CoDi verificado por Pey" in alert_body
    assert "https://tavi-demo.onrender.com/beta/enter?" in alert_body
    assert "next=%2Fcocina" in alert_body

    # 3. Kitchen role isolation: plain text on "pendientes" & forbidden on "cobrar" / wa_charge_a17
    judge_actor = wa_service._resolve_linked_actor(judge_phone)
    assert judge_actor is not None
    helper_id = judge_actor.person_id.replace("-owner-", "-helper-")
    helper_grant_id, _ = identity.grant_client(
        shop_id=judge_actor.shop_id,
        person_id=helper_id,
        client_name="beta-helper-wa",
        scopes=["orders:read"],
    )
    helper_phone = "5215599998888"
    wa_service.link_phone(
        actor=judge_actor,
        person_id=helper_id,
        client_grant_id=helper_grant_id,
        wa_id=helper_phone,
    )
    raw_k_list = _build_text_webhook(wamid="wamid.hk.1", sender=helper_phone, body="pendientes")
    _ingest_and_drain(wa_service, raw_body=raw_k_list)
    assert sent[-1]["type"] == "text"
    assert "A17" in str(sent[-1]["text"]["body"])
    assert "Ana" not in str(sent[-1]["text"]["body"])

    raw_k_charge = _build_button_webhook(
        wamid="wamid.hk.2",
        sender=helper_phone,
        button_id="wa_charge_a17",
        button_title="Cobrar A17 (Ana)",
    )
    _ingest_and_drain(wa_service, raw_body=raw_k_charge)
    assert "no tiene permiso" in str(sent[-1]["text"]["body"]).lower()


def test_gemini_transcriber_payload_mime_normalization_and_error_handling() -> None:
    from tavi.domain.errors import ValidationError
    from tavi.whatsapp.transcribe import (
        MAX_TRANSCRIBE_AUDIO_BYTES,
        GeminiAudioTranscriber,
        GeminiTranscribeConfig,
        extract_interaction_text,
        normalize_audio_mime_type,
    )

    assert normalize_audio_mime_type("audio/ogg; codecs=opus") == "audio/ogg"
    assert normalize_audio_mime_type("audio/mp4") == "audio/m4a"
    assert normalize_audio_mime_type(None) == "audio/ogg"
    with pytest.raises(ValidationError, match="Unsupported audio MIME"):
        normalize_audio_mime_type("image/png")

    gemini_key_val = "synthetic-gemini-value-for-tests"
    cfg = GeminiTranscribeConfig(
        api_key=gemini_key_val,
        base_url="https://gemini.synthetic.local",
    )
    assert gemini_key_val not in repr(cfg)

    seen_requests: list[tuple[str, str | None, dict[str, Any]]] = []

    def _gemini_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8"))
        seen_requests.append((request.url.path, request.headers.get("x-goog-api-key"), body))
        if body["input"][0]["mime_type"] == "audio/wav":
            return httpx.Response(500, json={"error": "upstream_down"})
        return httpx.Response(
            200,
            json={
                "id": "interactions/synth_1",
                "status": "completed",
                "steps": [
                    {
                        "id": "step_001",
                        "type": "model_output",
                        "content": [
                            {
                                "type": "text",
                                "text": "Prepara el cobro CoDi de Ana por 350 pesos.",
                            }
                        ],
                    }
                ],
            },
        )

    transcriber = GeminiAudioTranscriber(cfg, transport=httpx.MockTransport(_gemini_handler))
    out = transcriber.transcribe(audio_bytes=b"OggS-fake-opus", mime_type="audio/ogg; codecs=opus")
    assert out == "Prepara el cobro CoDi de Ana por 350 pesos."
    assert len(seen_requests) == 1
    path, hdr_key, req_json = seen_requests[0]
    assert path == "/v1beta/interactions"
    assert hdr_key == gemini_key_val
    assert req_json["model"] == "gemini-transcribe-1"
    assert req_json["store"] is False
    assert req_json["input"][0]["type"] == "audio"
    assert req_json["input"][0]["mime_type"] == "audio/ogg"
    t_cfg = req_json["generation_config"]["transcription_config"]
    assert t_cfg["mode"] == "smart"
    assert t_cfg["language_codes"] == ["es-419"]
    assert "CoDi" in t_cfg["custom_vocabulary"]

    # Error handling: HTTP 500, empty bytes, oversized audio, unsupported MIME
    assert transcriber.transcribe(audio_bytes=b"RIFF", mime_type="audio/wav") is None
    assert transcriber.transcribe(audio_bytes=b"", mime_type="audio/ogg") is None
    assert (
        transcriber.transcribe(
            audio_bytes=b"x" * (MAX_TRANSCRIBE_AUDIO_BYTES + 1),
            mime_type="audio/ogg",
        )
        is None
    )
    assert transcriber.transcribe(audio_bytes=b"png", mime_type="image/png") is None

    # Extraction handles output_text, steps, and outputs response variants
    assert extract_interaction_text({"output_text": "Hola"}) == "Hola"
    assert extract_interaction_text({"outputs": [{"type": "text", "text": "Listo"}]}) == "Listo"
    assert extract_interaction_text({"status": "completed"}) is None


def test_whatsapp_voice_note_e2e_transcription_pii_guard_ssrf_and_kitchen_isolation(
    dsn: str,
) -> None:
    from tavi.whatsapp.transcribe import GeminiAudioTranscriber, GeminiTranscribeConfig

    def _build_audio_webhook(*, wamid: str, sender: str, media_id: str) -> bytes:
        payload: dict[str, Any] = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "waba_123",
                    "changes": [
                        {
                            "field": "messages",
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"phone_number_id": _TEST_PHONE_NUMBER_ID},
                                "messages": [
                                    {
                                        "id": wamid,
                                        "from": sender,
                                        "timestamp": "1765300010",
                                        "type": "audio",
                                        "audio": {
                                            "id": media_id,
                                            "mime_type": "audio/ogg; codecs=opus",
                                            "voice": True,
                                        },
                                    }
                                ],
                            },
                        }
                    ],
                }
            ],
        }
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    sent: list[dict[str, Any]] = []
    evil_hits: list[str] = []
    gemini_calls = 0
    next_transcript: list[str | None] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "evil.example":
            evil_hits.append(str(request.url))
            return httpx.Response(200, content=b"stolen")
        if request.method == "GET" and request.url.path.endswith("/media_ssrf"):
            return httpx.Response(
                200,
                json={"url": "https://evil.example/steal", "mime_type": "audio/ogg; codecs=opus"},
            )
        if request.method == "GET" and request.url.path.startswith("/v27.0/media_"):
            mid = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(
                200,
                json={
                    "url": f"https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid={mid}",
                    "mime_type": "audio/ogg; codecs=opus",
                    "file_size": 128,
                },
            )
        if request.method == "GET" and request.url.host == "lookaside.fbsbx.com":
            assert request.headers.get("authorization") == f"Bearer {_TEST_ACCESS_VALUE}"
            return httpx.Response(
                200,
                content=b"OggS-voice-bytes",
                headers={"content-type": "audio/ogg; codecs=opus"},
            )
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.v.{len(sent)}"}]})

    def _gemini_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal gemini_calls
        gemini_calls += 1
        text = next_transcript.pop(0) if next_transcript else None
        if text is None:
            return httpx.Response(503, json={"error": "temporary_unavailable"})
        return httpx.Response(200, json={"output_text": text})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    wa_client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler))
    transcriber = GeminiAudioTranscriber(
        GeminiTranscribeConfig(api_key="synth-gemini", base_url="https://gemini.synthetic.local"),
        transport=httpx.MockTransport(_gemini_handler),
    )

    # 1. SSRF guard: untrusted download host is blocked before sending Bearer token
    assert wa_client.download_media(media_id="media_ssrf") is None
    assert evil_hits == []

    # 2. Unlinked sender when self_serve_beta=False NEVER spends Gemini quota
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    strict_service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=wa_client,
        public_base_url="https://tavi-demo.onrender.com",
        chat_agent=DeterministicChatAgent(orders),
        transcriber=transcriber,
        enable_self_serve_beta=False,
    )
    raw_unlinked = _build_audio_webhook(
        wamid="wamid.v.unlinked", sender="5215500099999", media_id="media_unlinked"
    )
    _ingest_and_drain(strict_service, raw_body=raw_unlinked)
    assert gemini_calls == 0

    # 3. Early Beta owner voice note -> creates order + prepares CoDi without auto-approval
    beta_service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=wa_client,
        public_base_url="https://tavi-demo.onrender.com",
        chat_agent=DeterministicChatAgent(orders),
        transcriber=transcriber,
        enable_self_serve_beta=True,
        issue_beta_handoff=lambda sid, pid: identity.issue_beta_handoff_code(
            shop_id=sid, person_id=pid
        ),
    )
    owner_phone = "5215577776666"
    next_transcript.append("Anota un pastel de fresa de 800 con 400 de anticipo para Sofía")
    raw_v1 = _build_audio_webhook(wamid="wamid.v.1", sender=owner_phone, media_id="media_1")
    _ingest_and_drain(beta_service, raw_body=raw_v1)
    assert any("Escuché" in str(m.get("text", {}).get("body", "")) for m in sent)
    assert "C19" in str(sent[-1]["text"]["body"])

    next_transcript.append("Prepara el cobro CoDi de Ana")
    raw_v2 = _build_audio_webhook(wamid="wamid.v.2", sender=owner_phone, media_id="media_2")
    _ingest_and_drain(beta_service, raw_body=raw_v2)
    assert "https://tavi-demo.onrender.com/beta/enter?" in str(sent[-1]["text"]["body"])
    assert "next=%2Fapprove%2Freq_" in str(sent[-1]["text"]["body"])

    # 4. Dictated CLABE in voice note is blocked by PII guard and NEVER echoed back
    sent_before_pii = len(sent)
    next_transcript.append("Mi CLABE es 012180001234567899 para activar CoDi")
    raw_v3 = _build_audio_webhook(wamid="wamid.v.3", sender=owner_phone, media_id="media_3")
    _ingest_and_drain(beta_service, raw_body=raw_v3)
    pii_msgs = " ".join(str(m.get("text", {}).get("body", "")) for m in sent[sent_before_pii:])
    assert "012180001234567899" not in pii_msgs
    assert "/onboarding-codi" in pii_msgs or "onboarding-codi" in pii_msgs

    # 5. Kitchen helper voice note CANNOT prepare charges or invoke owner chat_agent
    owner_actor = beta_service._resolve_linked_actor(owner_phone)
    assert owner_actor is not None
    helper_id = owner_actor.person_id.replace("-owner-", "-helper-")
    helper_grant_id, _ = identity.grant_client(
        shop_id=owner_actor.shop_id,
        person_id=helper_id,
        client_name="beta-helper-voice",
        scopes=["orders:read"],
    )
    helper_phone = "5215577775555"
    beta_service.link_phone(
        actor=owner_actor,
        person_id=helper_id,
        client_grant_id=helper_grant_id,
        wa_id=helper_phone,
    )
    next_transcript.append("cobrar A17")
    raw_vk = _build_audio_webhook(wamid="wamid.v.kit", sender=helper_phone, media_id="media_k")
    _ingest_and_drain(beta_service, raw_body=raw_vk)
    assert "no tiene permiso" in str(sent[-1]["text"]["body"]).lower()

    # 6. Gemini 503 failure -> graceful Spanish fallback without crashing webhook
    next_transcript.append(None)
    raw_v_err = _build_audio_webhook(wamid="wamid.v.err", sender=owner_phone, media_id="media_err")
    _ingest_and_drain(beta_service, raw_body=raw_v_err)
    assert "No pude transcribir tu nota de voz" in str(sent[-1]["text"]["body"])

    with open_connection(dsn) as conn:
        approvals = conn.execute("SELECT COUNT(*) AS n FROM approvals").fetchone()
        attempts = conn.execute("SELECT COUNT(*) AS n FROM issuance_attempts").fetchone()
    assert approvals is not None
    assert int(approvals["n"]) == 0
    assert attempts is not None
    assert int(attempts["n"]) == 0


def test_whatsapp_per_sender_rate_limiter_protects_live_mode_quotas(dsn: str) -> None:
    from tavi.whatsapp.transcribe import GeminiAudioTranscriber, GeminiTranscribeConfig

    sent: list[dict[str, Any]] = []
    gemini_calls = 0

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET" and request.url.path.startswith("/v27.0/media_"):
            return httpx.Response(
                200,
                json={
                    "url": "https://lookaside.fbsbx.com/whatsapp_business/attachments/?mid=rl",
                    "mime_type": "audio/ogg; codecs=opus",
                    "file_size": 64,
                },
            )
        if request.method == "GET" and request.url.host == "lookaside.fbsbx.com":
            return httpx.Response(200, content=b"OggS-rl")
        parsed = json.loads(request.content.decode("utf-8"))
        if parsed.get("status") != "read":
            sent.append(parsed)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.rl.{len(sent)}"}]})

    def _gemini_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal gemini_calls
        gemini_calls += 1
        return httpx.Response(200, json={"output_text": "Hola"})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    service = WhatsAppChannelService(
        dsn,
        config=cfg,
        orders=orders,
        client=WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler)),
        public_base_url="https://tavi-demo.onrender.com",
        chat_agent=DeterministicChatAgent(orders),
        transcriber=GeminiAudioTranscriber(
            GeminiTranscribeConfig(api_key="synth-rl", base_url="https://gemini.synthetic.local"),
            transport=httpx.MockTransport(_gemini_handler),
        ),
        enable_self_serve_beta=True,
        rate_limit_window_seconds=600.0,
        max_messages_per_window=3,
        max_voice_notes_per_window=1,
    )

    def _audio_payload(wamid: str, sender: str, media_id: str) -> bytes:
        return json.dumps(
            {
                "object": "whatsapp_business_account",
                "entry": [
                    {
                        "id": "waba_123",
                        "changes": [
                            {
                                "field": "messages",
                                "value": {
                                    "messaging_product": "whatsapp",
                                    "metadata": {"phone_number_id": _TEST_PHONE_NUMBER_ID},
                                    "messages": [
                                        {
                                            "id": wamid,
                                            "from": sender,
                                            "timestamp": "1765300050",
                                            "type": "audio",
                                            "audio": {
                                                "id": media_id,
                                                "mime_type": "audio/ogg; codecs=opus",
                                            },
                                        }
                                    ],
                                },
                            }
                        ],
                    }
                ],
            },
            separators=(",", ":"),
        ).encode("utf-8")

    spammer = "5215588881111"
    other_judge = "5215588882222"

    # 1st voice note allowed (1 Gemini call)
    raw1 = _audio_payload("wamid.rl.1", spammer, "media_1")
    _ingest_and_drain(service, raw_body=raw1)
    assert gemini_calls == 1

    # 2nd voice note hits voice cap -> single polite notice, 0 extra Gemini calls
    raw2 = _audio_payload("wamid.rl.2", spammer, "media_2")
    _ingest_and_drain(service, raw_body=raw2)
    assert gemini_calls == 1
    assert "límite temporal" in str(sent[-1]["text"]["body"]).lower()

    # Subsequent text flood beyond cap -> silently dropped after 1 notice (no reply amplification)
    for idx in (3, 4, 5, 6):
        raw_t = _build_text_webhook(wamid=f"wamid.rl.{idx}", sender=spammer, body="pendientes")
        _ingest_and_drain(service, raw_body=raw_t)
    sent_after_flood = len(sent)
    raw7 = _build_text_webhook(wamid="wamid.rl.7", sender=spammer, body="pendientes")
    _ingest_and_drain(service, raw_body=raw7)
    assert len(sent) == sent_after_flood

    # Another judge on a different phone is completely unaffected
    raw_ok = _build_text_webhook(wamid="wamid.rl.other", sender=other_judge, body="Hola")
    _ingest_and_drain(service, raw_body=raw_ok)
    assert sent[-1]["type"] == "interactive"


def test_whatsapp_ayudante_onboarding_redemption_isolation_and_payment_alert(dsn: str) -> None:
    """Option A + /ayudante: owner creates helper in WhatsApp and helper redeems without beta-*."""
    import re

    from tavi.domain.models import PaymentAppliedNotice

    seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    sent: list[dict[str, Any]] = []

    def _wa_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/messages"):
            body = json.loads(request.content.decode("utf-8"))
            if body.get("status") != "read":
                sent.append(body)
        return httpx.Response(200, json={"messages": [{"id": f"wamid.out.{len(sent)}"}]})

    cfg = WhatsAppCloudConfig(
        phone_number_id=_TEST_PHONE_NUMBER_ID,
        access_token=_TEST_ACCESS_VALUE,
        app_secret=_TEST_APP_KEY,
        verify_token=_TEST_VERIFY_VALUE,
        base_url="https://graph.synthetic.local",
    )
    client = WhatsAppCloudClient(cfg, transport=httpx.MockTransport(_wa_handler))
    service = WhatsAppChannelService(
        dsn=dsn,
        orders=orders,
        client=client,
        config=cfg,
        public_base_url="https://tavi-demo.onrender.com",
        chat_agent=DeterministicChatAgent(orders),
        enable_self_serve_beta=True,
    )

    owner_phone = "5215599990001"
    helper_phone = "5215599990002"

    # Link owner to obrador-A first (simulating an active business owner).
    _, owner_tok, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner_actor, _ = identity.authenticate_web_session(owner_tok)
    owner_grant_id, _ = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="wa-owner-ayudante-test",
        scopes=["orders:read", "orders:write", "requests:prepare", "members:manage"],
    )
    service.link_phone(
        actor=owner_actor,
        person_id="duena-ficticia",
        client_grant_id=owner_grant_id,
        wa_id=owner_phone,
    )

    # 1. Owner sends /ayudante -> receives concise help + /panel URL.
    raw_help = _build_text_webhook(wamid="wamid.hlp.1", sender=owner_phone, body="/ayudante")
    _ingest_and_drain(service, raw_body=raw_help)
    assert "/ayudante Beto" in str(sent[-1]["text"]["body"])
    assert "/panel" in str(sent[-1]["text"]["body"])

    # 2. PII in /ayudante arguments (phone number) is blocked.
    raw_pii = _build_text_webhook(
        wamid="wamid.hlp.2",
        sender=owner_phone,
        body="/ayudante Beto 5512345678",
    )
    _ingest_and_drain(service, raw_body=raw_pii)
    assert "no escribas teléfonos" in str(sent[-1]["text"]["body"]).lower()

    # 3. Owner creates Beto assigned to A17 -> 2 bubbles, code NOT stored in whatsapp_chat_turns.
    before_count = len(sent)
    raw_create = _build_text_webhook(
        wamid="wamid.hlp.3",
        sender=owner_phone,
        body="/ayudante Beto A17",
    )
    _ingest_and_drain(service, raw_body=raw_create)
    assert len(sent) - before_count == 2
    owner_bubble = str(sent[-2]["text"]["body"])
    forward_bubble = str(sent[-1]["text"]["body"])
    assert "Beto" in owner_bubble
    assert "A17" in owner_bubble
    code_match = re.search(r"(tavi_pilot_[A-Za-z0-9_-]{43})", forward_bubble)
    assert code_match is not None
    access_code = code_match.group(1)

    conn = open_connection(dsn)
    try:
        leaked = conn.execute(
            "SELECT COUNT(*) AS c FROM whatsapp_chat_turns WHERE content LIKE '%tavi_pilot_%'"
        ).fetchone()
        assert leaked is not None
        assert int(leaked["c"]) == 0
    finally:
        conn.close()

    # 4. Unlinked helper phone sending invalid tavi_pilot_ code MUST NOT spawn a beta-* shop!
    raw_bad = _build_text_webhook(
        wamid="wamid.hlp.4",
        sender=helper_phone,
        body="tavi_pilot_invalid_short",
    )
    _ingest_and_drain(service, raw_body=raw_bad)
    assert "no es válido" in str(sent[-1]["text"]["body"]).lower()
    conn = open_connection(dsn)
    try:
        beta_shops = conn.execute(
            "SELECT COUNT(*) AS c FROM shops WHERE id LIKE 'beta-%'"
        ).fetchone()
        assert beta_shops is not None
        assert int(beta_shops["c"]) == 0
    finally:
        conn.close()

    # 5. Owner accidentally sending code to their own linked chat does NOT rebind owner.
    raw_owner_self = _build_text_webhook(
        wamid="wamid.hlp.5",
        sender=owner_phone,
        body=access_code,
    )
    _ingest_and_drain(service, raw_body=raw_owner_self)
    assert "ya está vinculado" in str(sent[-1]["text"]["body"]).lower()

    # 6. Unlinked helper phone redeems valid code -> links as kitchen to obrador-A, sees ONLY A17.
    before_redeem = len(sent)
    raw_redeem = _build_text_webhook(
        wamid="wamid.hlp.6",
        sender=helper_phone,
        body=access_code,
    )
    _ingest_and_drain(service, raw_body=raw_redeem)
    assert len(sent) - before_redeem == 2
    confirm_msg = str(sent[-2]["text"]["body"])
    orders_msg = str(sent[-1]["text"]["body"])
    assert "Beto" in confirm_msg
    assert "A17" in orders_msg
    assert "B18" not in orders_msg
    assert "Ana" not in orders_msg
    assert "MXN" not in orders_msg

    # Verify zero beta-* shops were created for helper_phone.
    conn = open_connection(dsn)
    try:
        beta_shops_2 = conn.execute(
            "SELECT COUNT(*) AS c FROM shops WHERE id LIKE 'beta-%'"
        ).fetchone()
        assert beta_shops_2 is not None
        assert int(beta_shops_2["c"]) == 0
    finally:
        conn.close()

    # 7. Helper cannot invoke /ayudante.
    raw_hlp_cmd = _build_text_webhook(
        wamid="wamid.hlp.7",
        sender=helper_phone,
        body="/ayudante Otro",
    )
    _ingest_and_drain(service, raw_body=raw_hlp_cmd)
    assert "solo la dueña" in str(sent[-1]["text"]["body"]).lower()

    # 8. Replay of consumed code from a third unlinked phone fails.
    third_phone = "5215599990003"
    raw_replay = _build_text_webhook(
        wamid="wamid.hlp.8",
        sender=third_phone,
        body=access_code,
    )
    _ingest_and_drain(service, raw_body=raw_replay)
    assert "no es válido" in str(sent[-1]["text"]["body"]).lower()

    # 9. Payment applied on A17 sends isolated kitchen alert directly to Beto's phone.
    before_alert = len(sent)
    notified = service.notify_payment_applied(
        PaymentAppliedNotice(
            shop_id="obrador-A",
            order_id="A17",
            reference="A17",
            customer_alias="Ana",
            product="Pastel de chocolate",
            amount_cents=35000,
            total_cents=70000,
            deposit_applied_cents=35000,
            transaction_id="tx_ayudante_001",
            ready_to_prepare=True,
        )
    )
    assert notified is True
    helper_alerts = [m for m in sent[before_alert:] if m.get("to") == helper_phone]
    assert len(helper_alerts) == 1
    helper_alert_body = str(helper_alerts[0]["text"]["body"])
    assert "A17" in helper_alert_body
    assert "Ana" not in helper_alert_body
    assert "MXN" not in helper_alert_body

    # 10. Offboarding Beto revokes WhatsApp link and lets Beto's phone redeem a fresh code cleanly.
    members = identity.list_shop_members(actor=owner_actor)
    beto = next(m for m in members if m["display_name"] == "Beto")
    identity.offboard_member(actor=owner_actor, target_person_id=str(beto["person_id"]))

    fresh_helper = identity.create_helper_member(
        actor=owner_actor,
        display_name="Beto Reingreso",
        assign_order_id="B18",
    )
    raw_relink = _build_text_webhook(
        wamid="wamid.hlp.9",
        sender=helper_phone,
        body=str(fresh_helper["access_code"]),
    )
    _ingest_and_drain(service, raw_body=raw_relink)
    assert "B18" in str(sent[-1]["text"]["body"])
    assert "A17" not in str(sent[-1]["text"]["body"])
