from __future__ import annotations

import base64
import json
import time
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from standardwebhooks.webhooks import Webhook

from tavi.domain.errors import ValidationError
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.events import verify_and_filter_pey_webhook
from tavi.pey.issue import PeyQrIssuer
from tavi.pey.transactions import PeyTransactionClient, parse_and_verify_transaction

pytestmark = pytest.mark.reconciliation


def _prod_cfg(webhook_secret: str) -> PeyIntegrationConfig:
    return PeyIntegrationConfig(
        environment="production",
        integration_id="pey-prod-compat",
        base_url="https://synthetic.pey.local",
        api_key="sk_synthetic_prod_compat",
        webhook_secret=webhook_secret,
    )


def test_pey_qr_issuer_sends_numeric_amount_and_omits_default_bank_account_in_production() -> None:
    captured: list[dict[str, Any]] = []
    secret = "whsec_" + base64.b64encode(b"prod-wire-compat-secret-32-bytes").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        captured.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(201, json={"id": "qr_prod_01", "qrString": "CODI_PROD_001"})

    issuer = PeyQrIssuer(_prod_cfg(secret), transport=httpx.MockTransport(handler))
    res = issuer.create_qr(
        amount_cents=1,
        order_reference="A17",
        expiration_seconds=1800,
        bank_account_id="default",
        opaque_metadata_ref="att_prod_01",
    )
    assert res.status == "issued"
    assert res.provider_qr_id == "qr_prod_01"
    assert captured[0]["amount"] == 0.01
    assert isinstance(captured[0]["amount"], float)
    assert "bankAccountId" not in captured[0]


def test_pey_transaction_client_parses_numeric_amount_as_decimal_and_accepts_default_account() -> (
    None
):
    secret = "whsec_" + base64.b64encode(b"prod-wire-compat-secret-32-bytes").decode("ascii")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/transaction/tx_prod_01":
            return httpx.Response(
                200,
                content=json.dumps(
                    {
                        "id": "tx_prod_01",
                        "payableId": "qr_prod_01",
                        "payableType": "API_CODI_QR",
                        "paymentMethod": "CODI",
                        "status": "PAID",
                        "currency": "MXN",
                        "bankAccountId": "ba_real_ulid_5713",
                        "amount": 0.01,
                    }
                ).encode("utf-8"),
                headers={"content-type": "application/json"},
            )
        if request.url.path == "/transaction/codi/qr/qr_prod_01":
            if request.url.params.get("nextToken") == "tok_2":
                return httpx.Response(
                    200, json={"items": [{"id": "tx_prod_02"}], "nextToken": None}
                )
            return httpx.Response(200, json={"items": [{"id": "tx_prod_01"}], "nextToken": "tok_2"})
        return httpx.Response(404)

    client = PeyTransactionClient(_prod_cfg(secret), transport=httpx.MockTransport(handler))
    tx = client.get_transaction("tx_prod_01")
    ok, reason, fact = parse_and_verify_transaction(
        tx,
        expected_qr_id="qr_prod_01",
        expected_account_id="default",
        expected_amount_cents=1,
    )
    assert ok is True
    assert reason == "ok"
    assert fact is not None
    assert fact.amount_cents == 1

    # Explicit ULID still enforces strict equality
    ok_mismatch, reason_mismatch, _ = parse_and_verify_transaction(
        tx,
        expected_qr_id="qr_prod_01",
        expected_account_id="ba_other_ulid",
        expected_amount_cents=1,
    )
    assert ok_mismatch is False
    assert reason_mismatch == "bank_account_mismatch"

    # Empty bankAccountId is still rejected even when expected_account_id == "default"
    tx_empty_ba = dict(tx)
    tx_empty_ba["bankAccountId"] = ""
    ok_empty, reason_empty, _ = parse_and_verify_transaction(
        tx_empty_ba,
        expected_qr_id="qr_prod_01",
        expected_account_id="default",
        expected_amount_cents=1,
    )
    assert ok_empty is False
    assert reason_empty == "bank_account_mismatch"

    # Opt-in Pey test-account mode: accepts null bankAccountId ONLY if tavi_attempt_ref matches
    tx_null_with_ref = dict(tx)
    tx_null_with_ref["bankAccountId"] = None
    tx_null_with_ref["metadata"] = {"externalMetadata": {"tavi_attempt_ref": "tavi_ref_exact_1"}}
    ok_ref, reason_ref, fact_ref = parse_and_verify_transaction(
        tx_null_with_ref,
        expected_qr_id="qr_prod_01",
        expected_account_id="default",
        expected_amount_cents=1,
        expected_attempt_ref="tavi_ref_exact_1",
        allow_default_key_null_account=True,
    )
    assert ok_ref is True
    assert reason_ref == "ok"
    assert fact_ref is not None
    assert fact_ref.bank_account_id == "default"

    ok_bad_ref, reason_bad_ref, _ = parse_and_verify_transaction(
        tx_null_with_ref,
        expected_qr_id="qr_prod_01",
        expected_account_id="default",
        expected_amount_cents=1,
        expected_attempt_ref="tavi_ref_other",
        allow_default_key_null_account=True,
    )
    assert ok_bad_ref is False
    assert reason_bad_ref == "attempt_ref_mismatch"

    # Pagination supports items + nextToken
    assert client.list_qr_transaction_ids("qr_prod_01") == ["tx_prod_01", "tx_prod_02"]


def test_transaction_lookup_rejects_detail_for_another_transaction() -> None:
    transport = httpx.MockTransport(
        lambda _: httpx.Response(200, json={"id": "tx_different", "amount": 0.01})
    )
    client = PeyTransactionClient(_prod_cfg("synthetic"), transport=transport)
    with pytest.raises(ValidationError, match="does not match lookup"):
        client.get_transaction("tx_requested")


def test_webhook_verifier_normalizes_numeric_amount_and_nested_data() -> None:
    secret = "whsec_" + base64.b64encode(b"prod-wire-compat-secret-32-bytes").decode("ascii")
    raw_body = json.dumps(
        {
            "type": "codi.qr.payment_received",
            "data": {
                "codiQrId": "qr_prod_01",
                "transactionId": "tx_prod_01",
                "bankAccountId": "ba_real_ulid_5713",
                "amount": 0.01,
                "payerClabe": "012180000000000001",
            },
        }
    ).encode("utf-8")
    ts = int(time.time())
    msg_id = "msg_prod_wire_01"
    sig = Webhook(secret).sign(msg_id, datetime.fromtimestamp(ts, tz=UTC), raw_body.decode("utf-8"))
    verified = verify_and_filter_pey_webhook(
        raw_body=raw_body,
        headers={
            "webhook-id": msg_id,
            "webhook-timestamp": str(ts),
            "webhook-signature": sig,
        },
        webhook_secret=secret,
        now_timestamp=ts,
    )
    assert verified.event_type == "codi.qr.payment_received"
    assert verified.filtered_payload["codiQrId"] == "qr_prod_01"
    assert verified.filtered_payload["transactionId"] == "tx_prod_01"
    assert verified.filtered_payload["amount"] == "0.01"
    assert "payerClabe" not in verified.filtered_payload
