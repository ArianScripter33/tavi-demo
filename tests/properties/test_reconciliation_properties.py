from __future__ import annotations

import base64
import json
import time
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from standardwebhooks.webhooks import Webhook

from tavi.domain.money import cents_to_mxn_decimal
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient
from tavi.reconciliation.worker import ReconciliationWorker
from tavi.requests.service import IssuanceService
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.properties

_PG_CLUSTER: EphemeralPostgres | None = None


@pytest.fixture(scope="module", autouse=True)
def pg_cluster_lifecycle() -> Iterator[EphemeralPostgres]:
    global _PG_CLUSTER
    cluster = start_ephemeral_postgres()
    _PG_CLUSTER = cluster
    try:
        yield cluster
    finally:
        _PG_CLUSTER = None
        cluster.stop_and_cleanup()


def _pey_config() -> PeyIntegrationConfig:
    hmac_key = "whsec_" + base64.b64encode(b"synthetic-fuzz-key-32-bytes-0001").decode("ascii")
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


_EVENT_STRATEGY = st.lists(
    st.fixed_dictionaries(
        {
            "source": st.sampled_from(["webhook", "provider_lookup"]),
            "delivery_id": st.sampled_from(["del-1", "del-2", "del-3"]),
            "tx_id": st.sampled_from(["tx-valid-1", "tx-valid-2", "tx-partial", "tx-wrong-acct"]),
        }
    ),
    min_size=1,
    max_size=10,
)


@settings(max_examples=25, derandomize=True, deadline=None)
@given(events=_EVENT_STRATEGY)
def test_reconciliation_invariants_hold_under_arbitrary_event_permutations(
    events: list[dict[str, str]],
) -> None:
    assert _PG_CLUSTER is not None
    _PG_CLUSTER.reset_tables()
    dsn = _PG_CLUSTER.dsn
    cfg = _pey_config()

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

    for oid, alias in (("A17", "Ana"), ("B18", "Luis")):
        orders.create_order(
            actor=owner,
            idempotency_key=f"idem-{oid}",
            order_id=oid,
            reference=oid,
            customer_alias=alias,
            product="Pastel",
            total_cents=70000,
            deposit_cents=35000,
        )

    qr_queue = ["qr-sintetico-ana", "qr-sintetico-luis"]
    issuance = IssuanceService(
        dsn,
        identity,
        PeyQrIssuer(
            cfg,
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(201, json={"id": qr_queue.pop(0), "qrString": "QR"})
            ),
        ),
    )
    for oid in ("A17", "B18"):
        req = orders.create_payment_request(
            actor=owner,
            order_id=oid,
            order_revision=1,
            idempotency_key=f"idem-req-{oid}",
        )
        issuance.approve_and_issue(actor=owner, payment_request_id=req["request_id"])

    tx_catalog: dict[str, dict[str, Any]] = {
        "tx-valid-1": {
            "id": "tx-valid-1",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-ana",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": str(cents_to_mxn_decimal(35000)),
        },
        "tx-valid-2": {
            "id": "tx-valid-2",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-ana",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": str(cents_to_mxn_decimal(35000)),
        },
        "tx-partial": {
            "id": "tx-partial",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-ana",
            "currency": "MXN",
            "bankAccountId": "cuenta-ficticia-A",
            "amount": str(cents_to_mxn_decimal(20000)),
        },
        "tx-wrong-acct": {
            "id": "tx-wrong-acct",
            "status": "PAID",
            "paymentMethod": "CODI",
            "payableType": "API_CODI_QR",
            "payableId": "qr-sintetico-ana",
            "currency": "MXN",
            "bankAccountId": "cuenta-discordante-X",
            "amount": str(cents_to_mxn_decimal(35000)),
        },
    }

    active_poll_tx: list[str] = []

    def tx_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/transaction/codi/qr/qr-sintetico-ana":
            return httpx.Response(200, json={"data": [{"id": tid} for tid in active_poll_tx]})
        tid = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(200, json=tx_catalog[tid])

    worker = ReconciliationWorker(
        dsn, cfg, PeyTransactionClient(cfg, transport=httpx.MockTransport(tx_handler))
    )

    seen_tx_ids: set[str] = set()
    seen_valid_tx = False
    delivery_first_tx: dict[str, str] = {}

    for ev in events:
        tx_id = ev["tx_id"]
        if ev["source"] == "webhook":
            delivery = ev["delivery_id"]
            raw, headers = _sign(
                cfg.webhook_secret,
                delivery,
                {
                    "type": "codi.qr.payment_received",
                    "codiQrId": "qr-sintetico-ana",
                    "transactionId": tx_id,
                },
            )
            outcome = worker.ingest_webhook(raw_body=raw, headers=headers)
            if outcome == "persisted":
                delivery_first_tx[delivery] = tx_id
                seen_tx_ids.add(tx_id)
                if tx_id in {"tx-valid-1", "tx-valid-2"}:
                    seen_valid_tx = True
            worker.process_pending_inbox()
        else:
            active_poll_tx[:] = [tx_id]
            worker.poll_qr_for_missing_events(provider_qr_id="qr-sintetico-ana")
            seen_tx_ids.add(tx_id)
            if tx_id in {"tx-valid-1", "tx-valid-2"}:
                seen_valid_tx = True

    stats = worker.snapshot_stats()
    assert stats.applications <= 1
    assert stats.release_effects <= 1
    assert stats.distinct_receipts == len(seen_tx_ids)

    a17 = orders.get_order(actor=owner, order_id="A17")
    b18 = orders.get_order(actor=owner, order_id="B18")

    assert a17["deposit_applied_cents"] + a17["remaining_order_balance_cents"] == a17["total_cents"]
    assert b18["deposit_applied_cents"] + b18["remaining_order_balance_cents"] == b18["total_cents"]
    assert b18["ready_to_prepare"] is False
    assert b18["deposit_applied_cents"] == 0

    if seen_valid_tx:
        assert stats.applications == 1
        assert stats.release_effects == 1
        assert a17["ready_to_prepare"] is True
    else:
        assert stats.applications == 0
        assert stats.release_effects == 0
        assert a17["ready_to_prepare"] is False
