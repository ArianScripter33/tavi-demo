from __future__ import annotations

import base64
import re
import struct
from collections.abc import Iterator

import httpx
import pytest
from fastapi.testclient import TestClient

from tavi.domain.errors import UnauthorizedError
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.requests.service import IssuanceService
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.web.app import create_app
from tavi.web.qr_render import render_qr_data_uri
from tavi.web.security import SESSION_COOKIE_NAME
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


def test_qr_renderer_generates_valid_svg_data_uri_and_approve_renders_qr(dsn: str) -> None:
    uri = render_qr_data_uri("CODI_QR_TEST_350")
    assert uri.startswith("data:image/svg+xml;base64,")
    decoded = base64.b64decode(uri.split(",", 1)[1]).decode("utf-8")
    assert "<svg" in decoded

    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    owner_actor, _ = identity.authenticate_web_session(seeded["owner_web_session_cookie"])
    req = orders.create_payment_request(
        actor=owner_actor,
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-qr-render-1",
    )

    hmac_key = "whsec_" + base64.b64encode(b"synthetic-qr-key-32-bytes-000001").decode("ascii")
    cfg = PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-key",
        webhook_secret=hmac_key,
    )
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    201,
                    json={"id": "qr-svg-ana", "qrString": "CODI_QR_SYNTHETIC_ESCANEABLE_A17"},
                )
            ),
        ),
    )

    app = create_app(dsn, issuance=issuance)
    with TestClient(app) as client:
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        resp = client.post(
            f"/approve/{req['request_id']}",
            data={"csrf_token": seeded["owner_csrf_token"]},
        )
        assert resp.status_code == 200
        assert "data:image/svg+xml;base64," in resp.text
        assert "Ahora sí ya puedes compartir este código QR con tu cliente" in resp.text
        assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
        assert "img-src 'self' data:" in resp.headers["content-security-policy"]


def test_demo_flow_steps_1_to_5_and_demo_login_gate(dsn: str) -> None:
    seed_synthetic_demo(dsn)

    # Demo login disabled by default -> 403.
    app_locked = create_app(dsn, enable_demo_login=False)
    with TestClient(app_locked) as client:
        for step in range(1, 6):
            demo_resp = client.get(f"/demo?step={step}")
            assert demo_resp.status_code == 200
            assert "Ejemplo interactivo · datos sintéticos" in demo_resp.text
            if step == 3:
                assert "data:image/svg+xml;base64," in demo_resp.text
        denied = client.post("/login/demo", data={"profile": "owner"})
        assert denied.status_code == 403

    # Demo login enabled for jury evaluation preserves draft_ref and redirects cleanly.
    app_demo = create_app(dsn, enable_demo_login=True)
    with TestClient(app_demo) as client:
        unauth = client.get("/panel", follow_redirects=False)
        assert unauth.status_code == 303
        location = unauth.headers["location"]
        assert location.startswith("/login?draft_ref=drf_")
        draft_ref = location.split("draft_ref=", 1)[1]

        login_html = client.get(location)
        assert login_html.status_code == 200
        assert "Entrar como Dueña · Obrador A" in login_html.text

        logged_in = client.post(
            "/login/demo",
            data={"profile": "owner", "draft_ref": draft_ref},
            follow_redirects=True,
        )
        assert logged_in.status_code == 200
        assert "Panel del negocio" in logged_in.text
        assert "A17" in logged_in.text
        assert "B18" in logged_in.text


def test_owner_panel_requires_owner_session_and_lists_orders_and_connected_clients(
    dsn: str,
) -> None:
    seeded = seed_synthetic_demo(dsn)
    app = create_app(dsn, enable_demo_login=True)
    with TestClient(app) as client:
        # Kitchen session gets 403 on /panel.
        kitchen_login = client.post(
            "/login/demo",
            data={"profile": "kitchen"},
            follow_redirects=False,
        )
        assert kitchen_login.status_code == 303
        panel_as_kitchen = client.get("/panel")
        assert panel_as_kitchen.status_code == 403

        # Owner session sees orders + connected clients, never raw tokens or hashes.
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE_NAME, seeded["owner_web_session_cookie"])
        panel_as_owner = client.get("/panel")
        assert panel_as_owner.status_code == 200
        assert "owner-mcp-demo" in panel_as_owner.text
        assert "kitchen-mcp-demo" in panel_as_owner.text
        assert seeded["owner_mcp_token"] not in panel_as_owner.text


def test_brand_static_assets_and_styled_html_across_all_views(dsn: str) -> None:
    seed_synthetic_demo(dsn)
    app = create_app(
        dsn,
        public_base_url="https://tavi.example.mx",
        enable_demo_login=True,
    )
    with TestClient(app) as client:
        css_resp = client.get("/static/tavi.css")
        assert css_resp.status_code == 200
        assert css_resp.headers["content-type"].startswith("text/css")
        assert "--tavi-bone" in css_resp.text
        assert "--tavi-emerald" in css_resp.text
        assert "public" in css_resp.headers.get("cache-control", "")
        assert "no-store" not in css_resp.headers.get("cache-control", "")

        fav_resp = client.get("/static/favicon.svg")
        assert fav_resp.status_code == 200
        assert fav_resp.headers["content-type"].startswith("image/svg+xml")
        assert "<svg" in fav_resp.text

        hero_resp = client.get("/static/hero-taller.webp")
        assert hero_resp.status_code == 200
        assert hero_resp.headers["content-type"].startswith("image/webp")
        assert hero_resp.content[:4] == b"RIFF"
        assert hero_resp.content[8:12] == b"WEBP"
        assert len(hero_resp.content) < 90_000

        og_resp = client.get("/static/og-tavi.png")
        assert og_resp.status_code == 200
        assert og_resp.headers["content-type"].startswith("image/png")
        assert og_resp.content[:8] == b"\x89PNG\r\n\x1a\n"
        og_w, og_h = struct.unpack(">II", og_resp.content[16:24])
        assert (og_w, og_h) == (1200, 630)

        chat_css = client.get("/static/tavi-chat.css")
        assert chat_css.status_code == 200
        assert chat_css.headers["content-type"].startswith("text/css")
        assert "public" in chat_css.headers.get("cache-control", "")

        chat_js = client.get("/static/tavi-chat.js")
        assert chat_js.status_code == 200
        assert chat_js.headers["content-type"].startswith("application/javascript")
        assert "X-CSRF-Token" in chat_js.text

        avatar_svg = client.get("/static/tavi-avatar.svg")
        assert avatar_svg.status_code == 200
        assert avatar_svg.headers["content-type"].startswith("image/svg+xml")
        assert "<svg" in avatar_svg.text

        landing = client.get("/")
        assert landing.status_code == 200
        assert "https://tavi.example.mx/static/og-tavi.png" in landing.text
        assert "/static/hero-taller.webp" in landing.text
        assert "href='/simulador'" in landing.text
        assert "tavi-role-owner" in landing.text
        assert "tavi-role-kitchen" in landing.text
        assert "Empezar en WhatsApp" not in landing.text
        assert "73.9%" in landing.text
        assert "PAIF 2026" in landing.text
        assert "Circulares 9/2026" in landing.text

        sim = client.get("/simulador")
        assert sim.status_code == 200
        assert "data-demo-fallback='true'" in sim.text
        assert "tavi-mcp-prompt" in sim.text
        assert "https://tavi.example.mx/mcp" in sim.text
        assert "href='/login'" in sim.text
        assert "href='/demo?step=1'" in sim.text
        for scenario in ("reposteria", "unas", "tecnico", "salud", "floreria", "mascotas"):
            assert f"data-scenario='{scenario}'" in sim.text

        evidencia = client.get("/evidencia")
        assert evidencia.status_code == 200
        assert "2,448" in evidencia.text
        assert "NoLostEdit" in evidencia.text
        assert "707" in evidencia.text
        assert "Circular 9/2026" in evidencia.text

        demo_studio = client.get("/demo?step=1&caso=estudio")
        assert demo_studio.status_code == 200
        assert "Café Aurora" in demo_studio.text

        demo_services = client.get("/demo?step=1&caso=servicios")
        assert demo_services.status_code == 200
        assert "Terraza Juárez" in demo_services.text

        for path in ("/", "/ficha", "/demo", "/ejemplo", "/login", "/evidencia"):
            resp = client.get(path)
            assert resp.status_code == 200
            assert "/static/tavi.css" in resp.text
            assert "/static/favicon.svg" in resp.text
            assert "tavi-shell" in resp.text


def test_panel_interactive_forms_e2e_and_csrf_session_revocation(dsn: str) -> None:
    seeded = seed_synthetic_demo(dsn)
    identity = IdentityService(dsn)

    hmac_key = "whsec_" + base64.b64encode(b"synthetic-panel-key-32-bytes-001").decode("ascii")
    cfg = PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-key",
        webhook_secret=hmac_key,
    )
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    201,
                    json={"id": "qr-panel-c21", "qrString": "CODI_QR_SYNTHETIC_C21_450"},
                )
            ),
        ),
    )
    app = create_app(dsn, issuance=issuance, enable_demo_login=True)

    with TestClient(app) as client:
        # 1. Owner logs in via /login/demo -> lands on /panel
        login_resp = client.post("/login/demo", data={"profile": "owner"}, follow_redirects=False)
        assert login_resp.status_code == 303
        owner_cookie = client.cookies.get(SESSION_COOKIE_NAME)
        assert owner_cookie is not None

        panel_html = client.get("/panel?msg=<script>alert(1)</script>")
        assert panel_html.status_code == 200
        assert "<script>alert(1)</script>" not in panel_html.text

        csrf_match = re.search(r"name='csrf_token' value='([^']+)'", panel_html.text)
        assert csrf_match is not None
        csrf_token = csrf_match.group(1)

        # 2. Negative CSRF checks on all 4 POST forms
        assert (
            client.post(
                "/panel/orders",
                data={
                    "csrf_token": "invalid-csrf",
                    "reference": "C99",
                    "product": "Pastel",
                    "total_mxn": "500.00",
                    "deposit_mxn": "250.00",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/panel/orders/A17/request",
                data={"csrf_token": "invalid-csrf", "order_revision": "1"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                "/logout",
                data={"csrf_token": "invalid-csrf"},
            ).status_code
            == 403
        )

        # 3. Form 1: Owner creates order P29 via POST /panel/orders
        create_resp = client.post(
            "/panel/orders",
            data={
                "csrf_token": csrf_token,
                "idempotency_key": "web-e2e-p29",
                "reference": "P29",
                "product": "Pastel de tres leches",
                "total_mxn": "900.00",
                "deposit_mxn": "450.00",
                "customer_alias": "Sofia",
            },
            follow_redirects=False,
        )
        assert create_resp.status_code == 303
        assert create_resp.headers["location"] == "/panel?msg=order_created"

        panel_after_create = client.get("/panel?msg=order_created")
        assert panel_after_create.status_code == 200
        assert "Pedido registrado en PostgreSQL." in panel_after_create.text
        assert "P29" in panel_after_create.text
        assert "Sofia" in panel_after_create.text

        # Find P29 order_id from OrderService
        p29_orders = [
            o
            for o in OrderService(dsn, identity).list_orders(
                actor=identity.authenticate_web_session(owner_cookie)[0]
            )
            if o["reference"] == "P29"
        ]
        assert len(p29_orders) == 1
        p29_id = str(p29_orders[0]["order_id"])

        # 4. Form 2: Owner clicks 'Preparar cobro CoDi' -> redirects 303 to /approve/{req_id}
        req_resp = client.post(
            f"/panel/orders/{p29_id}/request",
            data={
                "csrf_token": csrf_token,
                "order_revision": "1",
                "idempotency_key": "web-e2e-req-p29",
            },
            follow_redirects=False,
        )
        assert req_resp.status_code == 303
        approve_url = req_resp.headers["location"]
        assert approve_url.startswith("/approve/req_")

        approve_get = client.get(approve_url)
        assert approve_get.status_code == 200
        assert "P29" in approve_get.text
        assert "MXN 450.00" in approve_get.text

        approve_post = client.post(approve_url, data={"csrf_token": csrf_token})
        assert approve_post.status_code == 200
        assert "data:image/svg+xml;base64," in approve_post.text
        assert "qr-panel-c21" in approve_post.text
        assert "← Volver al chat de TAVI" in approve_post.text
        assert "BBVA" in approve_post.text
        req_id_only = approve_url.rsplit("/", 1)[-1]
        assert f"/chat?approved_req={req_id_only}" in approve_post.text

        # Revisiting GET /approve/{req_id} after issuance shows the emitted QR (not the form)
        revisit = client.get(approve_url)
        assert revisit.status_code == 200
        assert "data:image/svg+xml;base64," in revisit.text
        assert "QR CoDi emitido" in revisit.text
        assert "← Volver al chat de TAVI" in revisit.text

        # Returning to /chat?approved_req={req_id} preserves continuity without wiping the turn
        chat_return = client.get(f"/chat?approved_req={req_id_only}")
        assert chat_return.status_code == 200
        assert f"data-approved-req='{req_id_only}'" in chat_return.text
        assert "BBVA" in chat_return.text
        assert f"href='/approve/{req_id_only}'" in chat_return.text

        # 5. Form 3: Owner revokes kitchen-mcp-demo client via POST /panel/clients/{cid}/revoke
        clients_list = identity.list_shop_clients(
            actor=identity.authenticate_web_session(owner_cookie)[0]
        )
        kitchen_client = next(c for c in clients_list if c["client_name"] == "kitchen-mcp-demo")
        kitchen_cid = str(kitchen_client["client_id"])

        assert (
            client.post(
                f"/panel/clients/{kitchen_cid}/revoke",
                data={"csrf_token": "wrong"},
            ).status_code
            == 403
        )
        revoke_resp = client.post(
            f"/panel/clients/{kitchen_cid}/revoke",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert revoke_resp.status_code == 303
        assert revoke_resp.headers["location"] == "/panel?msg=client_revoked"
        with pytest.raises(UnauthorizedError):
            identity.authenticate_client_token(seeded["kitchen_mcp_token"])

        # 6. Form 4: Owner logs out via POST /logout -> server-side session revocation
        logout_resp = client.post(
            "/logout",
            data={"csrf_token": csrf_token},
            follow_redirects=False,
        )
        assert logout_resp.status_code == 303
        assert logout_resp.headers["location"] == "/login"

        # Replaying the old owner cookie MUST fail (redirects to /login)
        client.cookies.clear()
        client.cookies.set(SESSION_COOKIE_NAME, owner_cookie)
        replay_resp = client.get("/panel", follow_redirects=False)
        assert replay_resp.status_code == 303
        assert replay_resp.headers["location"].startswith("/login?draft_ref=")

        # 7. Kitchen session cannot invoke any owner panel POST form (even with kitchen CSRF)
        client.cookies.clear()
        k_login = client.post("/login/demo", data={"profile": "kitchen"}, follow_redirects=False)
        assert k_login.status_code == 303
        cocina_html = client.get("/cocina")
        assert cocina_html.status_code == 200
        assert "A17" in cocina_html.text
        assert "Ana" not in cocina_html.text
        assert "Sofia" not in cocina_html.text
        assert "P29" not in cocina_html.text
        assert "Pastel de tres leches" not in cocina_html.text

        k_csrf_match = re.search(r"name='csrf_token' value='([^']+)'", cocina_html.text)
        assert k_csrf_match is not None
        k_csrf = k_csrf_match.group(1)

        assert (
            client.post(
                "/panel/orders",
                data={
                    "csrf_token": k_csrf,
                    "reference": "X1",
                    "product": "Hack",
                    "total_mxn": "100.00",
                    "deposit_mxn": "50.00",
                },
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/panel/orders/{p29_id}/request",
                data={"csrf_token": k_csrf, "order_revision": "1"},
            ).status_code
            == 403
        )
        assert (
            client.post(
                f"/panel/clients/{kitchen_cid}/revoke",
                data={"csrf_token": k_csrf},
            ).status_code
            == 403
        )
        # Kitchen CAN log out cleanly with its own CSRF
        k_logout = client.post("/logout", data={"csrf_token": k_csrf}, follow_redirects=False)
        assert k_logout.status_code == 303
        assert k_logout.headers["location"] == "/login"


def test_conversational_chat_workspace_e2e_with_csrf_and_real_postgres(dsn: str) -> None:
    seed_synthetic_demo(dsn)
    app = create_app(dsn, enable_demo_login=True)

    with TestClient(app) as client:
        # Unauthenticated /chat redirects to /login?draft_ref=...
        unauth = client.get("/chat", follow_redirects=False)
        assert unauth.status_code == 303
        assert unauth.headers["location"].startswith("/login?draft_ref=drf_")

        # Default owner /login/demo (without draft_ref) lands directly on /chat
        login_resp = client.post("/login/demo", data={"profile": "owner"}, follow_redirects=False)
        assert login_resp.status_code == 303
        assert login_resp.headers["location"] == "/chat"

        chat_page = client.get("/chat")
        assert chat_page.status_code == 200
        assert "data-api-url='/v1/chat/turn'" in chat_page.text
        assert "data-demo-fallback='false'" in chat_page.text
        assert "tavi-mcp-prompt" in chat_page.text
        assert "A17" in chat_page.text
        assert "B18" in chat_page.text
        csp = chat_page.headers["content-security-policy"]
        assert "script-src 'self'" in csp
        assert "connect-src 'self'" in csp
        assert "'unsafe-inline'" not in csp

        csrf_match = re.search(r"data-csrf-token='([^']+)'", chat_page.text)
        assert csrf_match is not None
        csrf_token = csrf_match.group(1)

        # Missing or invalid CSRF on POST /v1/chat/turn -> 403
        assert (
            client.post("/v1/chat/turn", json={"message": "hola", "action": ""}).status_code == 403
        )
        assert (
            client.post(
                "/v1/chat/turn",
                json={"message": "hola", "action": ""},
                headers={"X-CSRF-Token": "wrong-csrf"},
            ).status_code
            == 403
        )

        # list_orders returns real PG17 orders and closed kitchen projection
        turn_list = client.post(
            "/v1/chat/turn",
            json={"message": "¿Qué pedidos puedo empezar?", "action": "list_orders"},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert turn_list.status_code == 200
        list_body = turn_list.json()
        assert len(list_body["orders"]) == 2
        for k_item in list_body["kitchen_orders"]:
            assert set(k_item.keys()) == {"reference", "product", "ready_to_prepare"}

        # Create order conversationally -> persists in PG17
        turn_create = client.post(
            "/v1/chat/turn",
            json={
                "message": "Anota un pastel de fresa de 800 con 400 de anticipo para Sofía",
                "action": "",
            },
            headers={"X-CSRF-Token": csrf_token},
        )
        assert turn_create.status_code == 200
        create_body = turn_create.json()
        assert create_body["orders"][0]["reference"] == "C19"
        assert create_body["orders"][0]["deposit_mxn"] == "MXN 400.00"
        assert create_body["actions"][0]["action"] == "prepare:C19"

        # Prepare CoDi request -> real /approve/{req_id} card (never auto-approved)
        turn_prep = client.post(
            "/v1/chat/turn",
            json={"message": "Preparar cobro CoDi para A17", "action": "prepare:A17"},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert turn_prep.status_code == 200
        prep_body = turn_prep.json()
        approve_url = prep_body["approval_card"]["approve_url"]
        assert approve_url.startswith("/approve/req_")
        assert client.get(approve_url).status_code == 200

        # Future conceptual pizza chip carries explicit badge
        turn_pizza = client.post(
            "/v1/chat/turn",
            json={"message": "Pedir pizza para el equipo", "action": "future_pizza"},
            headers={"X-CSRF-Token": csrf_token},
        )
        assert turn_pizza.status_code == 200
        assert turn_pizza.json()["future_badge"] == "Visión futura · ejemplo conceptual"

        # Kitchen session gets 403 on GET /chat and POST /v1/chat/turn
        client.cookies.clear()
        client.post("/login/demo", data={"profile": "kitchen"}, follow_redirects=False)
        assert client.get("/chat").status_code == 403
        cocina_html = client.get("/cocina").text
        k_csrf_match = re.search(r"name='csrf_token' value='([^']+)'", cocina_html)
        assert k_csrf_match is not None
        assert (
            client.post(
                "/v1/chat/turn",
                json={"message": "hola", "action": "list_orders"},
                headers={"X-CSRF-Token": k_csrf_match.group(1)},
            ).status_code
            == 403
        )
