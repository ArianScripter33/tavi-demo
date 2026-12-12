from __future__ import annotations

import base64
import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from tavi.domain.errors import AccountInactiveError, UncertainIssuanceError
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.pey.config import PeyIntegrationConfig
from tavi.pey.issue import PeyQrIssuer
from tavi.requests.service import IssuanceService
from tests.contracts._schemas import (
    validate_pey_qr_request_payload,
    validate_pey_qr_response_payload,
)
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.issue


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


def _synthetic_pey_config() -> PeyIntegrationConfig:
    test_hmac_key = "whsec_" + base64.b64encode(b"synthetic-test-key-32-bytes-0001").decode("ascii")
    return PeyIntegrationConfig(
        environment="synthetic_offline",
        integration_id="pey-obrador-A",
        base_url="https://synthetic.pey.local",
        api_key="synthetic-key-only",
        webhook_secret=test_hmac_key,
    )


def _seed_order_and_request(
    dsn: str,
    *,
    bank_account_active: bool = True,
) -> tuple[IdentityService, OrderService, Any, dict[str, Any]]:
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)
    identity.create_shop(
        shop_id="obrador-A",
        name="Obrador A",
        active_bank_account_id="cuenta-ficticia-A",
        bank_account_active=bank_account_active,
        masked_destination="Cuenta ****1234",
    )
    identity.create_person(
        person_id="duena-ficticia",
        external_issuer="https://accounts.example.test",
        external_sub="sub-duena-a",
        display_name="Dueña A",
    )
    identity.add_membership(shop_id="obrador-A", person_id="duena-ficticia", role="owner")
    _, web_token, _ = identity.create_web_session(shop_id="obrador-A", person_id="duena-ficticia")
    owner_actor, _ = identity.authenticate_web_session(web_token)
    orders.create_order(
        actor=owner_actor,
        idempotency_key="idem-ord-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel de chocolate",
        total_cents=70000,
        deposit_cents=35000,
    )
    req = orders.create_payment_request(
        actor=owner_actor,
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )
    return identity, orders, owner_actor, req


def test_issue_qr_matches_pey_spec_and_returns_same_attempt_on_repeat(dsn: str) -> None:
    identity, _orders, owner, req = _seed_order_and_request(dsn, bank_account_active=True)
    captured_payloads: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.url.path == "/codi/qr"
        body = json.loads(request.content.decode("utf-8"))
        validate_pey_qr_request_payload(body)
        captured_payloads.append(body)
        resp_body = {"id": "qr-sintetico-ana", "qrString": "CODI_QR_SYNTHETIC_ANA"}
        validate_pey_qr_response_payload(resp_body)
        return httpx.Response(201, json=resp_body)

    issuer = PeyQrIssuer(_synthetic_pey_config(), transport=httpx.MockTransport(handler))
    service = IssuanceService(dsn, identity, issuer)

    first = service.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
    assert first.status == "issued"
    assert first.provider_qr_id == "qr-sintetico-ana"
    assert first.provider_qr_string == "CODI_QR_SYNTHETIC_ANA"
    assert len(captured_payloads) == 1
    assert captured_payloads[0]["amount"] == "350.00"
    assert captured_payloads[0]["bankAccountId"] == "cuenta-ficticia-A"

    # Repeating approve_and_issue returns same attempt with ZERO extra HTTP calls.
    second = service.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
    assert second.id == first.id
    assert len(captured_payloads) == 1


def test_inactive_bank_account_rejected_with_zero_http_calls(dsn: str) -> None:
    identity, _orders, owner, req = _seed_order_and_request(dsn, bank_account_active=False)
    http_calls = 0

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(201, json={"id": "qr-never", "qrString": "NEVER"})

    issuer = PeyQrIssuer(_synthetic_pey_config(), transport=httpx.MockTransport(handler))
    service = IssuanceService(dsn, identity, issuer)

    with pytest.raises(AccountInactiveError):
        service.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
    assert http_calls == 0


def test_timeout_after_send_marks_outcome_unknown_and_blocks_blind_reissue(dsn: str) -> None:
    identity, _orders, owner, req = _seed_order_and_request(dsn, bank_account_active=True)
    http_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        raise httpx.ReadTimeout("Timed out waiting for Pey response", request=request)

    issuer = PeyQrIssuer(_synthetic_pey_config(), transport=httpx.MockTransport(handler))
    service = IssuanceService(dsn, identity, issuer)

    attempt = service.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
    assert attempt.status == "outcome_unknown"
    assert attempt.provider_qr_id is None
    assert http_calls == 1

    # Retrying approval or execution MUST fail without sending a second blind POST.
    with pytest.raises(UncertainIssuanceError):
        service.approve_and_issue(actor=owner, payment_request_id=req["request_id"])
    with pytest.raises(UncertainIssuanceError):
        service.execute_issuance(attempt_id=attempt.id)
    assert http_calls == 1
