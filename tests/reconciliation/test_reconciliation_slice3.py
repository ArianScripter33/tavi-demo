from __future__ import annotations

import base64
import json
import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from standardwebhooks.webhooks import Webhook

from tavi.db.connection import transaction
from tavi.domain.errors import TransientProviderError, UnauthorizedError
from tavi.domain.money import cents_to_mxn_decimal
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.reconciliation

CASE_PATH = Path(__file__).resolve().parents[1] / "cases" / "anticipos_iguales.json"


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
    hmac_key = "whsec_" + base64.b64encode(b"synthetic-reconcile-key-32bytes!").decode("ascii")
    return PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-key",
        webhook_secret=hmac_key,
    )


def _sign_webhook(
    *,
    secret: str,
    delivery_id: str,
    payload: dict[str, Any],
    timestamp: int | None = None,
) -> tuple[bytes, dict[str, str]]:
    ts = int(time.time()) if timestamp is None else timestamp
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    sig = Webhook(secret).sign(delivery_id, datetime.fromtimestamp(ts, tz=UTC), raw.decode("utf-8"))
    headers = {
        "webhook-id": delivery_id,
        "webhook-timestamp": str(ts),
        "webhook-signature": sig,
    }
    return raw, headers


def _setup_two_orders_with_qrs(
    dsn: str,
    cfg: PeyIntegrationConfig,
) -> tuple[IdentityService, OrderService, Any]:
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
    _, web_token, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner, _ = identity.authenticate_web_session(web_token)

    case = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    for order in case["orders"]:
        orders.create_order(
            actor=owner,
            idempotency_key=f"idem-ord-{order['id']}",
            order_id=order["id"],
            reference=order["id"],
            customer_alias=order["customer_alias"],
            product=order["product"],
            total_cents=order["total_cents"],
            deposit_cents=order["deposit_cents"],
        )

    qr_by_order = {req["order"]: req["provider_qr"] for req in case["requests"]}
    issued_order_queue = ["A17", "B18"]

    def issue_handler(_request: httpx.Request) -> httpx.Response:
        oid = issued_order_queue.pop(0)
        return httpx.Response(201, json={"id": qr_by_order[oid], "qrString": f"QR_{oid}"})

    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(cfg, transport=httpx.MockTransport(issue_handler)),
    )
    for oid in ("A17", "B18"):
        req = orders.create_payment_request(
            actor=owner,
            order_id=oid,
            order_revision=1,
            idempotency_key=f"idem-req-{oid}",
        )
        attempt = issuance.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
        assert attempt.provider_qr_id == qr_by_order[oid]

    return identity, orders, owner


def test_reconciliation_reproduces_anticipos_iguales_json_step_by_step(dsn: str) -> None:
    cfg = _pey_config()
    _, orders, owner = _setup_two_orders_with_qrs(dsn, cfg)
    case = json.loads(CASE_PATH.read_text(encoding="utf-8"))
    facts = {f["transaction"]: f for f in case["provider_facts"]}

    def tx_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/transaction/codi/qr/"):
            qr_id = request.url.path.rsplit("/", 1)[-1]
            matching = [
                {"id": f["transaction"]}
                for f in case["provider_facts"]
                if f["provider_qr"] == qr_id
            ]
            return httpx.Response(200, json={"data": matching[:1]})
        tx_id = request.url.path.rsplit("/", 1)[-1]
        fact = facts[tx_id]
        return httpx.Response(
            200,
            json={
                "id": fact["transaction"],
                "status": fact["status"],
                "paymentMethod": "CODI",
                "payableType": "API_CODI_QR",
                "payableId": fact["provider_qr"],
                "currency": fact["currency"],
                "bankAccountId": fact["receiving_account"],
                "amount": str(cents_to_mxn_decimal(fact["amount_cents"])),
            },
        )

    worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(cfg, transport=httpx.MockTransport(tx_handler)),
    )

    for event, expected in zip(
        case["events_in_order"], case["expected_after_each_event"], strict=True
    ):
        fact = facts[event["transaction"]]
        if event["source"] == "webhook":
            raw, headers = _sign_webhook(
                secret=cfg.webhook_secret,
                delivery_id=event["delivery"],
                payload={
                    "type": "codi.qr.payment_received",
                    "codiQrId": fact["provider_qr"],
                    "transactionId": fact["transaction"],
                    "bankAccountId": fact["receiving_account"],
                    "amount": str(cents_to_mxn_decimal(fact["amount_cents"])),
                    "metadata": {
                        "clabe": "012180001234567890",
                        "customerEmail": "ana@example.test",
                    },
                },
            )
            worker.ingest_webhook(raw_body=raw, headers=headers)
            worker.process_pending_inbox()
        else:
            worker.poll_qr_for_missing_events(provider_qr_id=fact["provider_qr"])

        stats = worker.snapshot_stats()
        assert {
            "distinct_receipts": stats.distinct_receipts,
            "applications": stats.applications,
            "release_effects": stats.release_effects,
            "in_review": stats.in_review,
        } == expected

    # Verify exact final order state matches frozen fixture.
    for oid, expected_state in case["expected_order_state"].items():
        view = orders.get_order(actor=owner, order_id=oid)
        assert view["deposit_applied_cents"] == expected_state["deposit_applied_cents"]
        assert (
            view["remaining_order_balance_cents"] == expected_state["remaining_order_balance_cents"]
        )
        assert view["ready_to_prepare"] is expected_state["ready_to_prepare"]


def test_invalid_signature_stale_timestamp_and_payload_conflict(dsn: str) -> None:
    cfg = _pey_config()
    _setup_two_orders_with_qrs(dsn, cfg)

    worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(cfg, transport=httpx.MockTransport(lambda _r: httpx.Response(500))),
    )
    payload = {
        "type": "codi.qr.payment_received",
        "codiQrId": "qr-sintetico-ana",
        "transactionId": "abono-sintetico-1",
    }
    raw, headers = _sign_webhook(secret=cfg.webhook_secret, delivery_id="del-1", payload=payload)

    # Bad signature rejected before trusting IDs.
    with pytest.raises(UnauthorizedError):
        worker.ingest_webhook(
            raw_body=raw,
            headers={**headers, "webhook-signature": "v1,invalid-signature"},
        )

    # Stale timestamp rejected.
    stale_ts = int(time.time()) - 900
    raw_stale, headers_stale = _sign_webhook(
        secret=cfg.webhook_secret, delivery_id="del-stale", payload=payload, timestamp=stale_ts
    )
    with pytest.raises(UnauthorizedError):
        worker.ingest_webhook(raw_body=raw_stale, headers=headers_stale)

    # Same delivery_id with conflicting payload triggers conflict without effects.
    assert worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"
    raw_diff, headers_diff = _sign_webhook(
        secret=cfg.webhook_secret,
        delivery_id="del-1",
        payload={**payload, "transactionId": "abono-alterado"},
    )
    assert worker.ingest_webhook(raw_body=raw_diff, headers=headers_diff) == "conflict"
    assert worker.snapshot_stats().release_effects == 0


def test_wrong_account_wrong_amount_late_payment_and_transient_recovery(dsn: str) -> None:
    cfg = _pey_config()
    _, orders, owner = _setup_two_orders_with_qrs(dsn, cfg)

    tx_map: dict[str, dict[str, Any]] = {
        "tx-wrong-acct": {
            "id": "tx-wrong-acct",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-ana",
            "currency": "MXN",
            "bankAccountId": "cuenta-discordante-X",
            "amount": "350.00",
        },
        "tx-partial": {
            "id": "tx-partial",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-ana",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": "200.00",
        },
        "tx-late-rev1": {
            "id": "tx-late-rev1",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-luis",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": "350.00",
        },
    }
    transient_codes = [404, 429, 503]

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/transaction/codi/qr/qr-sintetico-ana":
            if transient_codes:
                return httpx.Response(transient_codes.pop(0))
            return httpx.Response(
                200, json={"data": [{"id": "tx-wrong-acct"}, {"id": "tx-partial"}]}
            )
        if request.url.path == "/transaction/codi/qr/qr-sintetico-luis":
            return httpx.Response(200, json={"data": [{"id": "tx-late-rev1"}]})
        tx_id = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=tx_map[tx_id])

    worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(cfg, transport=httpx.MockTransport(handler)),
    )

    # 404, 429, 503 leave state open without crashing or releasing.
    for _ in range(3):
        with pytest.raises(TransientProviderError):
            worker.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-ana")

    # Next poll succeeds; wrong account and partial payment both go to review with 0 releases.
    worker.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-ana")
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is False

    # Edit B18 to revision 2, then observe late payment for rev 1 QR -> review, 0 releases.
    orders.patch_order(
        actor=owner,
        order_id="B18",
        expected_revision=1,
        deposit_cents=45000,
    )
    worker.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-luis")
    assert orders.get_order(actor=owner, order_id="B18")["ready_to_prepare"] is False

    stats = worker.snapshot_stats()
    assert stats.distinct_receipts == 3
    assert stats.applications == 0
    assert stats.release_effects == 0
    assert set(stats.in_review) == {"tx-wrong-acct", "tx-partial", "tx-late-rev1"}


@pytest.mark.parametrize(
    "signed_destination",
    [{}, {"bankAccountId": None}, {"bankAccountId": "cuenta-discordante-X"}],
    ids=["omitted", "null", "wrong"],
)
def test_transaction_without_account_needs_a_matching_signed_destination(
    dsn: str, signed_destination: dict[str, str | None]
) -> None:
    cfg = _pey_config()
    _, orders, owner = _setup_two_orders_with_qrs(dsn, cfg)
    transaction_detail = {
        "id": "tx-destino",
        "status": "PAID",
        "paymentMethod": "CODI",
        "payableType": "API_CODI_QR",
        "payableId": "qr-sintetico-ana",
        "currency": "MXN",
        "amount": "350.00",
        "bankAccountId": None,
    }
    worker = ReconciliationWorker(
        dsn,
        cfg,
        PeyTransactionClient(
            cfg, transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json=transaction_detail)
            )
        ),
    )
    event = {
        "type": "codi.qr.payment_received",
        "codiQrId": "qr-sintetico-ana",
        "transactionId": "tx-destino",
        "amount": "350.00",
        **signed_destination,
    }
    raw, headers = _sign_webhook(
        secret=cfg.webhook_secret, delivery_id="evt-destino", payload=event
    )
    assert worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"
    assert worker.process_pending_inbox() == 1
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is False
    assert orders.get_order(actor=owner, order_id="B18")["ready_to_prepare"] is False
    if signed_destination.get("bankAccountId") is None:
        assert worker.snapshot_stats().distinct_receipts == 0
        with transaction(dsn) as conn:
            inbox = conn.execute("SELECT status, last_error FROM webhook_inbox").fetchone()
        assert inbox == {"status": "rejected", "last_error": "missing_destination_evidence"}
        raw, headers = _sign_webhook(
            secret=cfg.webhook_secret,
            delivery_id="evt-destino-completo",
            payload={**event, "bankAccountId": "cuenta-ficticia-A"},
        )
        assert worker.ingest_webhook(raw_body=raw, headers=headers) == "persisted"
        assert worker.process_pending_inbox() == 1
        assert worker.snapshot_stats().applications == 1
        assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is True
    else:
        assert worker.snapshot_stats().in_review == ["tx-destino"]


def test_two_concurrent_workers_apply_and_release_exactly_once(dsn: str) -> None:
    cfg = _pey_config()
    _, orders, owner = _setup_two_orders_with_qrs(dsn, cfg)

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/transaction/codi/qr/qr-sintetico-ana":
            return httpx.Response(200, json={"data": [{"id": "abono-sintetico-1"}]})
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

    worker_a = ReconciliationWorker(
        dsn, cfg, PeyTransactionClient(cfg, transport=httpx.MockTransport(handler))
    )
    worker_b = ReconciliationWorker(
        dsn, cfg, PeyTransactionClient(cfg, transport=httpx.MockTransport(handler))
    )

    raw, headers = _sign_webhook(
        secret=cfg.webhook_secret,
        delivery_id="entrega-concurrente-1",
        payload={
            "type": "codi.qr.payment_received",
            "codiQrId": "qr-sintetico-ana",
            "transactionId": "abono-sintetico-1",
        },
    )
    worker_a.ingest_webhook(raw_body=raw, headers=headers)

    barrier = threading.Barrier(2)

    def run_inbox() -> None:
        barrier.wait(timeout=5)
        worker_a.process_pending_inbox()

    def run_poll() -> None:
        barrier.wait(timeout=5)
        worker_b.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-ana")

    t1 = threading.Thread(target=run_inbox)
    t2 = threading.Thread(target=run_poll)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    stats = worker_a.snapshot_stats()
    assert stats.distinct_receipts == 1
    assert stats.applications == 1
    assert stats.release_effects == 1
    assert stats.in_review == []
    assert orders.get_order(actor=owner, order_id="A17")["ready_to_prepare"] is True
    assert orders.get_order(actor=owner, order_id="B18")["ready_to_prepare"] is False
