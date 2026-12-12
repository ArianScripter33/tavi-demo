from __future__ import annotations

import hashlib
import hmac
import json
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
        assert "Atención humana" in sent[4]["text"]["body"]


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
    service.handle_webhook(raw_body=raw_create, signature_header=_sign_meta_payload(raw_create))
    assert "C19" in sent_payloads[-1]["text"]["body"]

    # 2. Owner natural-language CoDi request -> web approval link, zero auto-approval
    raw_prep = _build_text_webhook(
        wamid="wamid.nl.prep.1",
        sender="5215599990001",
        body="Prepara el cobro CoDi para A17",
    )
    service.handle_webhook(raw_body=raw_prep, signature_header=_sign_meta_payload(raw_prep))
    assert "https://tavi.example.mx/approve/req_" in sent_payloads[-1]["text"]["body"]

    # 3. Kitchen free text NEVER invokes owner chat_agent
    raw_k = _build_text_webhook(
        wamid="wamid.nl.kitchen.1",
        sender="5215599990002",
        body="Prepara el cobro CoDi para A17",
    )
    service.handle_webhook(raw_body=raw_k, signature_header=_sign_meta_payload(raw_k))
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
    res = service.handle_webhook(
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
