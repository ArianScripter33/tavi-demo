from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from standardwebhooks.webhooks import Webhook

from tavi.db.connection import transaction
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.recovery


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
    hmac_key = "whsec_" + base64.b64encode(b"synthetic-recovery-key-32bytes!!").decode("ascii")
    return PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-key",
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


def _seed_issued_order(dsn: str, cfg: PeyIntegrationConfig) -> tuple[Any, OrderService]:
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
    identity.add_membership(shop_id="obrador-A", person_id="duena-ficticia", role="owner")
    _, web_tok, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner, _ = identity.authenticate_web_session(web_tok)
    orders.create_order(
        actor=owner,
        idempotency_key="idem-ord-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel de chocolate",
        total_cents=70000,
        deposit_cents=35000,
    )
    req = orders.create_payment_request(
        actor=owner,
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(201, json={"id": "qr-sintetico-ana", "qrString": "QR"})
            ),
        ),
    )
    issuance.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
    return owner, orders


def test_worker_crash_after_inbox_persist_and_503_recovers_with_exact_totals(dsn: str) -> None:
    cfg = _pey_config()
    owner, _ = _seed_issued_order(dsn, cfg)

    # First worker ingests webhook, hits 503 during lookup, then "crashes" (dropped instance).
    failing_worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(cfg, transport=httpx.MockTransport(lambda _r: httpx.Response(503))),
    )
    raw, headers = _sign(
        cfg.webhook_secret,
        "entrega-crash-1",
        {
            "type": "codi.qr.payment_received",
            "codiQrId": "qr-sintetico-ana",
            "transactionId": "abono-crash-1",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": "350.00",
        },
    )
    assert failing_worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"
    assert failing_worker.process_pending_inbox() == 0
    assert failing_worker.snapshot_stats().applications == 0

    # Advance the scheduled retry without sleeping or bypassing the recovery path.
    with transaction(dsn) as conn:
        pending = conn.execute(
            "SELECT status, next_attempt_at > received_at AS delayed FROM webhook_inbox"
        ).fetchone()
        assert pending == {"status": "pending", "delayed": True}
        conn.execute("UPDATE webhook_inbox SET next_attempt_at = NOW()")

    # Restarted worker recovers pending inbox once Pey responds 200.
    healthy_worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(
                    200,
                    json={
                        "id": "abono-crash-1",
                        "status": "PAID",
                        "paymentMethod": "CODI",
                        "payableType": "API_CODI_QR",
                        "payableId": "qr-sintetico-ana",
                        "currency": "MXN",
                        "bankAccountId": "cuenta-ficticia-A",
                        "amount": "350.00",
                    },
                )
            ),
        ),
    )
    assert healthy_worker.process_pending_inbox() == 1
    before_restart = healthy_worker.snapshot_stats()

    # Reconnect fresh services and verify persisted totals match identically.
    fresh_identity = IdentityService(dsn)
    fresh_orders = OrderService(dsn, fresh_identity)
    fresh_view = fresh_orders.get_order(actor=owner, order_id="A17")
    after_restart = healthy_worker.snapshot_stats()

    assert before_restart == after_restart
    assert after_restart.distinct_receipts == 1
    assert after_restart.applications == 1
    assert after_restart.release_effects == 1
    assert fresh_view["deposit_applied_cents"] == 35000
    assert fresh_view["remaining_order_balance_cents"] == 35000
    assert fresh_view["ready_to_prepare"] is True


def test_transient_lookup_does_not_block_later_webhooks(dsn: str) -> None:
    cfg = _pey_config()
    owner, orders = _seed_issued_order(dsn, cfg)
    lookups = []

    def provider(request: httpx.Request) -> httpx.Response:
        tx_id = request.url.path.rsplit("/", 1)[-1]
        lookups.append(tx_id)
        if tx_id == "abono-todavia-indisponible":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "id": tx_id,
                "status": "PAID",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": "qr-sintetico-ana",
                "currency": "MXN",
                "bankAccountId": "cuenta-ficticia-A",
                "amount": "350.00",
            },
        )

    worker = ReconciliationWorker(
        dsn, cfg, PeyTransactionClient(cfg, transport=httpx.MockTransport(provider))
    )
    for tx_id in ("abono-todavia-indisponible", "abono-verificable"):
        raw, headers = _sign(
            cfg.webhook_secret,
            f"entrega-{tx_id}",
            {
                "type": "codi.qr.payment_received",
                "codiQrId": "qr-sintetico-ana",
                "transactionId": tx_id,
                "bankAccountId": "cuenta-ficticia-A",
                "amount": "350.00",
            },
        )
        assert worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"

    assert worker.process_pending_inbox() == 1
    assert lookups == ["abono-todavia-indisponible", "abono-verificable"]
    assert worker.snapshot_stats().release_effects == 1
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is True


def test_conflicting_webhook_invalidates_in_flight_claim(dsn: str) -> None:
    cfg = _pey_config()
    owner, orders = _seed_issued_order(dsn, cfg)
    event = {
        "type": "codi.qr.payment_received",
        "codiQrId": "qr-sintetico-ana",
        "transactionId": "abono-controvertido",
        "bankAccountId": "cuenta-ficticia-A",
        "amount": "350.00",
    }

    def provider(_request: httpx.Request) -> httpx.Response:
        raw, headers = _sign(
            cfg.webhook_secret, "entrega-en-conflicto", event | {"amount": "351.00"}
        )
        assert worker.ingest_webhook(raw_body=raw, headers=headers) == "conflict"
        return httpx.Response(
            200,
            json={
                "id": event["transactionId"],
                "status": "PAID",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": event["codiQrId"],
                "currency": "MXN",
                "bankAccountId": event["bankAccountId"],
                "amount": event["amount"],
            },
        )

    worker = ReconciliationWorker(
        dsn, cfg, PeyTransactionClient(cfg, transport=httpx.MockTransport(provider))
    )
    raw, headers = _sign(cfg.webhook_secret, "entrega-en-conflicto", event)
    assert worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"
    worker.process_pending_inbox()

    assert worker.snapshot_stats().release_effects == 0
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is False
    with transaction(dsn) as conn:
        assert conn.execute("SELECT status FROM webhook_inbox").fetchone() == {"status": "conflict"}


def test_expired_inbox_claim_must_be_reacquired_before_applying(dsn: str) -> None:
    cfg = _pey_config()
    _seed_issued_order(dsn, cfg)
    case = {
        "type": "codi.qr.payment_received",
        "codiQrId": "qr-sintetico-ana",
        "transactionId": "abono-desde-otro-turno",
        "bankAccountId": "cuenta-ficticia-A",
        "amount": "350.00",
    }
    lookups = 0

    def provider(_request: httpx.Request) -> httpx.Response:
        nonlocal lookups
        lookups += 1
        if lookups == 1:
            with transaction(dsn) as conn:
                conn.execute("UPDATE webhook_inbox SET locked_until = NOW() - INTERVAL '1 second'")
        return httpx.Response(
            200,
            json={
                "id": case["transactionId"],
                "status": "PAID",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": case["codiQrId"],
                "currency": "MXN",
                "bankAccountId": case["bankAccountId"],
                "amount": case["amount"],
            },
        )

    worker = ReconciliationWorker(
        dsn, cfg, PeyTransactionClient(cfg, transport=httpx.MockTransport(provider))
    )
    raw, headers = _sign(cfg.webhook_secret, "entrega-reclamo-vencido", case)
    assert worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"
    assert worker.process_pending_inbox(batch_size=1) == 0
    assert worker.snapshot_stats().release_effects == 0
    assert worker.process_pending_inbox(batch_size=1) == 1
    assert worker.snapshot_stats().release_effects == 1


def test_paginated_qr_polling_recovers_missing_webhook_across_two_pages(dsn: str) -> None:
    cfg = _pey_config()
    owner, orders = _seed_issued_order(dsn, cfg)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/transaction/codi/qr/qr-sintetico-ana":
            if request.url.params.get("cursor") == "page-2":
                return httpx.Response(200, json={"data": [{"id": "abono-page-2"}]})
            return httpx.Response(
                200,
                json={"data": [{"id": "abono-page-1"}], "nextCursor": "page-2"},
            )
        tx_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json={
                "id": tx_id,
                "status": "PAID",
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": "qr-sintetico-ana",
                "currency": "MXN",
                "bankAccountId": "cuenta-ficticia-A",
                "amount": "350.00",
            },
        )

    worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(cfg, transport=httpx.MockTransport(handler)),
    )
    assert worker.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-ana") == 2

    stats = worker.snapshot_stats()
    assert stats.distinct_receipts == 2
    assert stats.applications == 1
    assert stats.release_effects == 1
    assert stats.in_review == ["abono-page-2"]
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is True
