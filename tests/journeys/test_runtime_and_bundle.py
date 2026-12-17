from __future__ import annotations

import json
import time
from collections.abc import Iterator
from contextlib import closing
from dataclasses import replace
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from scripts.build_public_bundle import build_public_bundle
from tavi.db.connection import open_connection
from tavi.domain.errors import ValidationError
from tavi.identity.service import IdentityService
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.runtime.pilot import (
    PILOT_COOK,
    PILOT_OWNER,
    PILOT_SHOP,
    bind_pilot_destination,
    prepare_pilot,
)
from tavi.runtime.server import create_runtime_app
from tavi.runtime.settings import RuntimeSettings
from tavi.web.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from tests.contracts._schemas import MCP_ALLOWED_TOOLS
from tests.journeys.test_journeys_slice4 import _pey_config, _sign_webhook
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.journeys

REPO_ROOT = Path(__file__).resolve().parents[2]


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


@pytest.mark.parametrize("queued_before_start", [False, True], ids=["live", "backlog"])
def test_runtime_reconciles_ana_and_luis_automatically(
    dsn: str, monkeypatch: pytest.MonkeyPatch, queued_before_start: bool
) -> None:
    cfg = replace(_pey_config(), environment="production")
    prepare_pilot(dsn, deposit_cents=1)
    identity = IdentityService(dsn)
    origin = "http://localhost:8181"
    bank_account_id = "01" + "0" * 23 + "1"
    qr_ids = iter(("qr-sintetico-ana", "qr-sintetico-luis"))

    def provider(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path == "/codi/qr":
            payload = json.loads(request.content)
            assert payload["amount"] == 0.01
            assert payload["bankAccountId"] == bank_account_id
            qr_id = next(qr_ids)
            return httpx.Response(201, json={"id": qr_id, "qrString": f"TEST_{qr_id}"})
        assert request.method == "GET"
        if request.url.path == "/transaction/codi/qr/qr-sintetico-ana":
            return httpx.Response(200, json={"data": [{"id": "abono-sintetico-ana"}]})
        assert request.url.path == "/transaction/abono-sintetico-ana"
        return httpx.Response(
            200,
            json={
                "id": "abono-sintetico-ana",
                "status": "PAID",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": "qr-sintetico-ana",
                "currency": "MXN",
                "amount": 0.01,
            },
        )

    transport = httpx.MockTransport(provider)
    monkeypatch.setattr(
        "tavi.runtime.server.PeyQrIssuer", partial(PeyQrIssuer, transport=transport)
    )
    monkeypatch.setattr(
        "tavi.runtime.server.PeyTransactionClient",
        partial(PeyTransactionClient, transport=transport),
    )
    settings = RuntimeSettings(
        database_url=dsn,
        public_base_url=origin,
        enable_pilot_login=True,
        pey_environment=cfg.environment,
        pey_integration_id=cfg.integration_id,
        pey_base_url=cfg.base_url,
        pey_api_key=cfg.api_key,
        pey_webhook_secret=cfg.webhook_secret,
    )
    app = create_runtime_app(settings)
    owner = TestClient(app, base_url=origin)
    kitchen = TestClient(app, base_url=origin)
    for client, person, target in ((owner, PILOT_OWNER, "/chat"), (kitchen, PILOT_COOK, "/cocina")):
        code = identity.issue_pilot_access_code(shop_id=PILOT_SHOP, person_id=person)
        opened = client.post(
            "/login/pilot",
            headers={"Origin": origin},
            data={"code": code},
            follow_redirects=False,
        )
        assert opened.status_code == 303
        assert opened.headers["location"] == target

    owner_cookie = owner.cookies[SESSION_COOKIE_NAME]
    kitchen_cookie = kitchen.cookies[SESSION_COOKIE_NAME]
    _, owner_csrf = identity.authenticate_web_session(owner_cookie)
    _, kitchen_csrf = identity.authenticate_web_session(kitchen_cookie)
    csrf = {CSRF_HEADER_NAME: owner_csrf}
    identity.set_shop_bank_account_status(
        shop_id=PILOT_SHOP,
        active_bank_account_id=bank_account_id,
        bank_account_active=False,
        masked_destination="Cuenta de prueba",
    )
    blocked_draft = owner.post(
        "/v1/requests",
        headers=csrf,
        json={"order_id": "A17", "order_revision": 1, "idempotency_key": "draft-A17"},
    )
    assert blocked_draft.status_code == 201
    approve_ana = f"/v1/requests/{blocked_draft.json()['request_id']}/approve"
    blocked_approval = owner.post(approve_ana, headers=csrf)
    assert blocked_approval.status_code == 409
    assert blocked_approval.json()["error"] == "bank_account_inactive"
    assert kitchen.post(approve_ana, headers={CSRF_HEADER_NAME: kitchen_csrf}).status_code == 403
    bind_pilot_destination(dsn, bank_account_id=bank_account_id)
    for order_id in ("A17", "B18"):
        draft = owner.post(
            "/v1/requests",
            headers=csrf,
            json={
                "order_id": order_id,
                "order_revision": 1,
                "idempotency_key": f"draft-{order_id}",
            },
        )
        assert draft.status_code == 201
        approval = owner.post(
            f"/v1/requests/{draft.json()['request_id']}/approve",
            headers=csrf,
        )
        assert approval.json()["status"] == "issued"
        assert owner.get(f"/v1/orders/{order_id}").json()["ready_to_prepare"] is False

    lookup_only = ReconciliationWorker(dsn, cfg, PeyTransactionClient(cfg, transport=transport))
    assert lookup_only.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-ana") == 0
    assert owner.get("/v1/orders/A17").json()["ready_to_prepare"] is False

    raw, headers = _sign_webhook(
        cfg.webhook_secret,
        "entrega-demo-ana",
        {
            "type": "codi.qr.payment_received",
            "codiQrId": "qr-sintetico-ana",
            "transactionId": "abono-sintetico-ana",
            "bankAccountId": bank_account_id,
            "amount": 0.01,
        },
    )
    callback = "/callbacks/pey/primary"
    if queued_before_start:
        assert owner.post(callback, content=raw, headers=headers).json() == {"status": "persisted"}
        assert owner.get("/v1/orders/A17").json()["ready_to_prepare"] is False
        owner.close()
        kitchen.close()
        app = create_runtime_app(settings)
        owner = TestClient(app, base_url=origin, cookies={SESSION_COOKIE_NAME: owner_cookie})
        kitchen = TestClient(app, base_url=origin, cookies={SESSION_COOKIE_NAME: kitchen_cookie})

    with owner, closing(kitchen):
        if not queued_before_start:
            assert owner.post(callback, content=raw, headers=headers).json() == {
                "status": "persisted"
            }
        deadline = time.monotonic() + 4
        while not owner.get("/v1/orders/A17").json()["ready_to_prepare"]:
            assert time.monotonic() < deadline, "the running server did not reconcile A17"
            time.sleep(0.05)
        assert owner.get("/v1/orders/B18").json()["ready_to_prepare"] is False
        assert owner.post(callback, content=raw, headers=headers).json() == {
            "status": "idempotent_duplicate"
        }
        kitchen_view = kitchen.get("/cocina")
        assert kitchen_view.status_code == 200
        assert "A17" in kitchen_view.text
        assert "Listo para preparar" in kitchen_view.text
        assert "B18" not in kitchen_view.text
        assert "Ana" not in kitchen_view.text

    with open_connection(dsn) as conn:
        applications = conn.execute("SELECT order_id, amount_cents FROM payment_applications")
        effects = conn.execute("SELECT order_id FROM release_effects")
        assert applications.fetchall() == [{"order_id": "A17", "amount_cents": 1}]
        assert effects.fetchall() == [{"order_id": "A17"}]


def test_runtime_discovery_agent_card_whatsapp_flag_and_mcp_streamable_http(dsn: str) -> None:
    seeded = seed_synthetic_demo(dsn)
    assert seeded["orders"] == ["A17", "B18"]

    # Default settings: WhatsApp button hidden until verified destination is configured.
    settings_no_wa = RuntimeSettings(
        database_url=dsn,
        public_base_url="https://tavi.example.mx",
        whatsapp_wa_me_url=None,
    )
    app = create_runtime_app(settings_no_wa)

    with TestClient(app) as client:
        assert client.get("/healthz").json() == {"status": "ok", "service": "tavi"}

        manifest = client.get("/.well-known/tavi-agent.json")
        assert manifest.status_code == 200
        m_json = manifest.json()
        assert m_json["non_custodial"] is True
        assert m_json["mcp_endpoint"] == "https://tavi.example.mx/mcp"
        assert set(m_json["tools"]) == MCP_ALLOWED_TOOLS
        assert m_json["auth_model"] == "tool_arg_client_token_with_individual_revocation"

        ficha = client.get("/ficha")
        assert ficha.status_code == 200
        assert "https://tavi.example.mx/mcp" in ficha.text
        assert "no custodial" in ficha.text.lower()

        landing = client.get("/")
        assert landing.status_code == 200
        assert "Cobra con CoDi y organiza tu negocio desde el chat que ya usas" in landing.text
        assert "Tus pedidos, clientes y cobros en lenguaje natural" in landing.text
        assert "Un mismo motor para cada negocio" in landing.text
        assert "Autoempleados y citas" in landing.text
        assert "Oficios móviles y talleres" in landing.text
        assert "Profesionistas independientes" in landing.text
        assert "14 dic 2026" in landing.text
        assert "href='/ficha'" in landing.text
        assert "Ejemplo ficticio" in landing.text
        assert "A17 · Ana" in landing.text
        assert "B18 · Luis" in landing.text
        assert "href='/demo?step=1'>Ver cómo funciona</a>" in landing.text
        assert "Pruébalo en la web" in landing.text
        assert "wa.me" not in landing.text

        # Real MCP Streamable HTTP JSON-RPC handshake + tools/list + tools/call (list_orders).
        # Verify BOTH /mcp (without trailing slash, no 307 downgrade) and /mcp/ respond 200.
        mcp_headers = {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
        }
        init_payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "tavi-test-client", "version": "0.1.0"},
            },
        }
        init_no_slash = client.post(
            "/mcp",
            headers=mcp_headers,
            json=init_payload,
            follow_redirects=False,
        )
        assert init_no_slash.status_code == 200
        assert "location" not in init_no_slash.headers

        init_resp = client.post(
            "/mcp/",
            headers=mcp_headers,
            json=init_payload,
            follow_redirects=False,
        )
        assert init_resp.status_code == 200

        tools_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            follow_redirects=False,
        )
        assert tools_resp.status_code == 200
        tools_body: dict[str, Any] = tools_resp.json()
        tool_names = {t["name"] for t in tools_body["result"]["tools"]}
        assert tool_names == MCP_ALLOWED_TOOLS

        call_resp = client.post(
            "/mcp",
            headers=mcp_headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "list_orders",
                    "arguments": {"client_token": seeded["owner_mcp_token"]},
                },
            },
            follow_redirects=False,
        )
        assert call_resp.status_code == 200
        call_body = call_resp.json()
        assert call_body["result"]["isError"] is False
        assert "A17" in str(call_body["result"])
        assert "B18" in str(call_body["result"])

    # When TAVI_WHATSAPP_WA_ME_URL is explicitly configured after testing, landing shows wa.me CTA.
    settings_with_wa = RuntimeSettings(
        database_url=dsn,
        public_base_url="https://tavi.example.mx",
        whatsapp_wa_me_url="https://wa.me/5215500000000?text=Hola",
    )
    app_wa = create_runtime_app(settings_with_wa)
    with TestClient(app_wa) as client_wa:
        landing_wa = client_wa.get("/")
        assert landing_wa.status_code == 200
        assert "Empezar en WhatsApp" in landing_wa.text
        assert "Pruébalo en la web" in landing_wa.text
        assert "https://wa.me/5215500000000" in landing_wa.text


def test_public_demo_access_cannot_start_with_pey_credentials(dsn: str) -> None:
    cfg = _pey_config()
    settings = RuntimeSettings(
        database_url=dsn,
        enable_demo_login=True,
        pey_base_url=cfg.base_url,
        pey_api_key=cfg.api_key,
        pey_webhook_secret=cfg.webhook_secret,
    )
    with pytest.raises(ValidationError, match="TAVI_ENABLE_DEMO_LOGIN"):
        create_runtime_app(settings)


def test_public_bundle_exports_only_positive_listed_files_with_zero_private_leaks(
    tmp_path: Path,
) -> None:
    out_dir = tmp_path / "public_bundle"
    exported = build_public_bundle(REPO_ROOT, out_dir)

    assert "README.md" in exported
    assert "pyproject.toml" in exported
    assert "src/tavi/mcp/server.py" in exported
    assert "db/001_orders.sql" in exported
    assert "scripts/build_public_bundle.py" in exported
    assert "scripts/public_bundle_files.txt" in exported
    assert "scripts/eval_chat_openrouter.py" not in exported
    assert "docs/CONTRACT.md" in exported
    assert "docs/ENTREGA_PUBLICA.md" in exported
    assert "docs/EVALUACION_SIMULA.md" in exported
    assert "docs/INVESTIGACION_Y_DECISIONES.md" in exported
    assert "docs/FEATURE_MAP.md" not in exported

    for path in exported:
        assert not path.startswith("research/")
        assert not path.startswith("outputs/")
        assert not path.startswith(".private/")
        assert not path.startswith(".git/")
        assert path != "docs/SINTESIS_ESTRATEGICA.md"
        assert path != "docs/ADOPCION_Y_FINANCIAMIENTO.md"
        assert path != "docs/DIRECCION_CREATIVA.md"
        assert path != "docs/CODEX_HANDOFF.md"


@pytest.mark.parametrize("private_entry", ["env", "symlink", "overlap"])
def test_public_bundle_preserves_previous_package_if_source_is_unsafe(
    tmp_path: Path, private_entry: str
) -> None:
    source = tmp_path / "source"
    output = tmp_path / "package"
    build_public_bundle(REPO_ROOT, source)
    build_public_bundle(REPO_ROOT, output)
    previous = output / "README.md"
    previous.write_text("previous checked package\n")

    if private_entry == "env":
        (source / "tests" / ".env.local").write_text("synthetic-private-file\n")
        manifest = source / "scripts" / "public_bundle_files.txt"
        manifest.write_text(manifest.read_text() + "tests/.env.local\n")
    elif private_entry == "symlink":
        private_fixture = tmp_path / "private_fixture.txt"
        private_fixture.write_text("synthetic-private-file\n")
        public_fixture = source / "tests" / "__init__.py"
        public_fixture.unlink()
        public_fixture.symlink_to(private_fixture)
    else:
        with pytest.raises(ValueError, match="overlaps a source path"):
            build_public_bundle(source, source / "docs")
        assert (source / "docs" / "CONTRACT.md").is_file()
        return

    with pytest.raises(RuntimeError, match=r"Private|Symlink"):
        build_public_bundle(source, output)
    assert previous.read_text() == "previous checked package\n"


def test_public_bundle_only_copies_files_in_manifest(tmp_path: Path) -> None:
    source = tmp_path / "source"
    build_public_bundle(REPO_ROOT, source)
    (source / "tests" / "local-notes.txt").write_text("synthetic-private-file\n")
    assert "tests/local-notes.txt" not in build_public_bundle(source, tmp_path / "package")
