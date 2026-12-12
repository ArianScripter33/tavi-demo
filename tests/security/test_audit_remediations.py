from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from standardwebhooks.webhooks import Webhook

from tavi.domain.errors import ForbiddenError, UncertainIssuanceError, ValidationError
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tavi.web.app import create_app
from tavi.web.security import SESSION_COOKIE_NAME
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.security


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
    hmac_key = "whsec_" + base64.b64encode(b"synthetic-audit-key-32-bytes-001").decode("ascii")
    return PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-never-in-repr-key",
        webhook_secret=hmac_key,
    )


def _sign(secret: str, delivery_id: str, payload: dict[str, Any]) -> tuple[bytes, dict[str, str]]:
    ts = int(time.time())
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    sig = Webhook(secret).sign(delivery_id, datetime.fromtimestamp(ts, tz=UTC), raw.decode("utf-8"))
    return raw, {
        "webhook-id": delivery_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": sig,
    }


def _seed_owner(dsn: str) -> tuple[IdentityService, OrderService, Any, str]:
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    identity.create_shop(
        shop_id="obrador-A",
        name="Obrador A",
        active_bank_account_id="cuenta-ficticia-A",
        bank_account_active=True,
        masked_destination="Cuenta ****1234",
    )
    identity.create_person(
        person_id="duena-ficticia",
        external_issuer="https://accounts.example.test",
        external_sub="sub-duena",
        display_name="Dueña",
    )
    identity.create_person(
        person_id="ayudante-ficticio",
        external_issuer="https://accounts.example.test",
        external_sub="sub-ayudante",
        display_name="Ayudante",
    )
    identity.add_membership(shop_id="obrador-A", person_id="duena-ficticia", role="owner")
    _, web_tok, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner, _ = identity.authenticate_web_session(web_tok)
    return identity, orders, owner, web_tok


def test_concurrent_approve_and_issue_sends_strictly_one_post_codi_qr(dsn: str) -> None:
    cfg = _pey_config()
    identity, orders, owner, _ = _seed_owner(dsn)
    orders.create_order(
        actor=owner,
        idempotency_key="idem-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel",
        total_cents=70000,
        deposit_cents=35000,
    )
    req = orders.create_payment_request(
        actor=owner,
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )

    entered_post = threading.Event()
    allow_post_return = threading.Event()
    post_count = 0
    count_lock = threading.Lock()

    def slow_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal post_count
        with count_lock:
            post_count += 1
        entered_post.set()
        assert allow_post_return.wait(timeout=5)
        return httpx.Response(201, json={"id": "qr-once-only", "qrString": "STR"})

    service = IssuanceService(
        dsn, identity, PeyQrIssuer(cfg, transport=httpx.MockTransport(slow_handler))
    )

    results: dict[str, Any] = {}

    def first_caller() -> None:
        results["first"] = service.approve_and_issue(
            actor=owner, payment_request_id=req["request_id"]
        )

    def second_caller() -> None:
        assert entered_post.wait(timeout=5)
        try:
            service.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
            results["second"] = "unexpected_success"
        except UncertainIssuanceError as exc:
            results["second_error"] = exc
        finally:
            allow_post_return.set()

    t1 = threading.Thread(target=first_caller)
    t2 = threading.Thread(target=second_caller)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert post_count == 1
    assert results["first"].status == "issued"
    assert isinstance(results["second_error"], UncertainIssuanceError)


def test_readonly_owner_token_cannot_escalate_to_iam_operations(dsn: str) -> None:
    identity, _, owner, _ = _seed_owner(dsn)
    _, readonly_tok = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="readonly-agent",
        scopes=["orders:read"],
    )
    other_cli_id, _ = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="sibling",
        scopes=["orders:read"],
    )
    readonly_actor = identity.authenticate_client_token(readonly_tok)

    with pytest.raises(ForbiddenError):
        identity.create_invitation(
            actor=readonly_actor, intended_person_id="ayudante-ficticio", role="owner"
        )
    with pytest.raises(ForbiddenError):
        identity.revoke_client(actor=readonly_actor, client_id=other_cli_id)
    with pytest.raises(ForbiddenError):
        identity.offboard_member(actor=readonly_actor, target_person_id="ayudante-ficticio")
    assert owner.role == "owner"


def test_security_headers_prevent_clickjacking_and_repr_hides_secrets(dsn: str) -> None:
    cfg = _pey_config()
    assert cfg.api_key not in repr(cfg)
    assert cfg.webhook_secret not in repr(cfg)

    _, orders, owner, web_tok = _seed_owner(dsn)
    orders.create_order(
        actor=owner,
        idempotency_key="idem-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel",
        total_cents=70000,
        deposit_cents=35000,
    )
    req = orders.create_payment_request(
        actor=owner,
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )

    app = create_app(dsn)
    client = TestClient(app)
    client.cookies.set(SESSION_COOKIE_NAME, web_tok)
    resp = client.get(f"/approve/{req['request_id']}")
    assert resp.status_code == 200
    assert resp.headers["x-frame-options"] == "DENY"
    assert "frame-ancestors 'none'" in resp.headers["content-security-policy"]
    assert resp.headers["x-content-type-options"] == "nosniff"
    assert resp.headers["cache-control"] == "no-store"


def test_poison_pill_webhook_event_type_and_path_traversal_do_not_stall_queue(dsn: str) -> None:
    cfg = _pey_config()
    identity, orders, owner, _ = _seed_owner(dsn)
    orders.create_order(
        actor=owner,
        idempotency_key="idem-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel",
        total_cents=70000,
        deposit_cents=35000,
    )
    req = orders.create_payment_request(
        actor=owner, order_id="A17", order_revision=1, idempotency_key="idem-req-a17"
    )
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(201, json={"id": "qr-a17", "qrString": "STR"})
            ),
        ),
    )
    issuance.approve_and_issue(actor=owner, payment_request_id=req["request_id"])

    tx_client = PeyTransactionClient(
        cfg,
        transport=httpx.MockTransport(
            lambda r: (
                httpx.Response(400)
                if r.url.path.endswith("tx-400")
                else httpx.Response(
                    200,
                    json={
                        "id": "tx-good-after-poison",
                        "status": "PAID",
                        "paymentMethod": "CODI",
                        "payableType": "API_CODI_QR",
                        "payableId": "qr-a17",
                        "currency": "MXN",
                        "bankAccountId": "cuenta-ficticia-A",
                        "amount": "350.00",
                    },
                )
            )
        ),
    )
    with pytest.raises(ValidationError):
        tx_client.get_transaction("../admin/secret")

    worker = ReconciliationWorker(dsn, cfg, tx_client)

    # 1. Unsupported event_type, 2. HTTP 400 poison pill, 3. Valid payment after both.
    for did, body in (
        ("del-other", {"type": "codi.qr.expired", "codiQrId": "qr-a17", "transactionId": "tx-0"}),
        (
            "del-400",
            {"type": "codi.qr.payment_received", "codiQrId": "qr-a17", "transactionId": "tx-400"},
        ),
        (
            "del-good",
            {
                "type": "codi.qr.payment_received",
                "codiQrId": "qr-a17",
                "transactionId": "tx-good-after-poison",
                "bankAccountId": "cuenta-ficticia-A",
                "amount": "350.00",
            },
        ),
    ):
        raw, headers = _sign(cfg.webhook_secret, did, body)
        worker.ingest_webhook(raw_body=raw, headers=headers)

    assert worker.process_pending_inbox(batch_size=10) == 3
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is True


def test_web_panel_adversarial_remediations_xss_dos_csp_and_cookies(dsn: str) -> None:
    identity, orders, owner, owner_web_tok = _seed_owner(dsn)

    # CRITICAL-1: malicious order_id attempting HTML attribute injection MUST be rejected.
    with pytest.raises(ValidationError):
        orders.create_order(
            actor=owner,
            idempotency_key="idem-xss-oid",
            order_id="!'/></form><form method='post' action='/approve/req_x'>",
            reference="X1",
            product="Pastel",
            total_cents=70000,
            deposit_cents=35000,
        )

    # MAJOR-4: oversized product/reference and phone-like reference rejected cleanly.
    with pytest.raises(ValidationError):
        orders.create_order(
            actor=owner,
            idempotency_key="idem-pii-ref",
            reference="5512345678",
            product="Pastel",
            total_cents=70000,
            deposit_cents=35000,
        )
    with pytest.raises(ValidationError):
        orders.create_order(
            actor=owner,
            idempotency_key="idem-big-prod",
            reference="X2",
            product="P" * 500,
            total_cents=70000,
            deposit_cents=35000,
        )

    # Seed valid A17 so duplicate reference & panel form errors can be verified.
    orders.create_order(
        actor=owner,
        idempotency_key="idem-valid-a17",
        order_id="A17",
        reference="A17",
        product="Pastel",
        total_cents=70000,
        deposit_cents=35000,
    )

    app = create_app(
        dsn,
        public_base_url="https://tavi.example.mx",
        enable_demo_login=True,
    )
    with TestClient(app) as client:
        # MINOR-1: strict CSP without 'unsafe-inline', with base-uri 'none', Referrer-Policy, HSTS.
        home = client.get("/")
        assert home.status_code == 200
        csp = home.headers["content-security-policy"]
        assert "base-uri 'none'" in csp
        assert "unsafe-inline" not in csp
        assert home.headers["referrer-policy"] == "same-origin"
        assert "max-age=31536000" in home.headers["strict-transport-security"]
        assert "/static/tavi.css?v=" in home.text

        # MAJOR-2: cross-origin & sandboxed null-origin POST /login/demo blocked; same-origin works.
        cross = client.post(
            "/login/demo",
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
            data={"profile": "owner"},
        )
        assert cross.status_code == 403
        sandboxed_null = client.post(
            "/login/demo",
            headers={"Origin": "null"},
            data={"profile": "owner"},
        )
        assert sandboxed_null.status_code == 403
        same_origin_null = client.post(
            "/login/demo",
            headers={"Origin": "null", "Sec-Fetch-Site": "same-origin"},
            data={"profile": "owner"},
            follow_redirects=False,
        )
        assert same_origin_null.status_code == 303
        assert "secure" in same_origin_null.headers["set-cookie"].lower()
        client.cookies.clear()

        # MAJOR-3: malformed request_id on /approve does not insert DB drafts (returns 404).
        bad_approve = client.get("/approve/" + ("A" * 200), follow_redirects=False)
        assert bad_approve.status_code == 404

        # MAJOR-1: scientific notation DoS (1e999999 / 1e500000) & duplicate ref never 500.
        _, csrf = identity.authenticate_web_session(owner_web_tok)
        client.cookies.set(SESSION_COOKIE_NAME, owner_web_tok)

        for bad_amt in ("1e999999", "1e500000", "92233720368547758.08"):
            r_amt = client.post(
                "/panel/orders",
                data={
                    "csrf_token": csrf,
                    "reference": "B99",
                    "product": "Pastel",
                    "total_mxn": bad_amt,
                    "deposit_mxn": "10.00",
                },
                follow_redirects=False,
            )
            assert r_amt.status_code == 303
            assert r_amt.headers["location"] == "/panel?err=invalid_order"

        r_dup = client.post(
            "/panel/orders",
            data={
                "csrf_token": csrf,
                "reference": "A17",
                "product": "Otro pastel",
                "total_mxn": "500.00",
                "deposit_mxn": "250.00",
            },
            follow_redirects=False,
        )
        assert r_dup.status_code == 303
        assert r_dup.headers["location"] == "/panel?err=duplicate_order"
