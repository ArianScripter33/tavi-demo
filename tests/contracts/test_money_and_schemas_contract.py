from __future__ import annotations

from decimal import Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st

from tests.contracts._schemas import (
    KITCHEN_ORDER_ALLOWED_FIELDS,
    KITCHEN_ORDER_FORBIDDEN_FIELDS,
    MCP_ALLOWED_TOOLS,
    MCP_FORBIDDEN_TOOLS,
    OWNER_ORDER_ALLOWED_FIELDS,
    PROVIDER_SECRET_AND_BANK_FORBIDDEN_FIELDS,
    REQUEST_LIFECYCLE_STATES,
    cents_to_mxn_decimal,
    mxn_decimal_to_cents,
    validate_pey_qr_request_payload,
    validate_pey_qr_response_payload,
    verify_pey_transaction_contract,
)

pytestmark = pytest.mark.contract


@given(st.integers(min_value=0, max_value=100_000_000))
def test_money_cents_mxn_round_trip(cents: int) -> None:
    mxn = cents_to_mxn_decimal(cents)
    assert mxn_decimal_to_cents(mxn) == cents
    assert mxn_decimal_to_cents(str(mxn)) == cents


def test_money_exact_examples_and_invalid_inputs() -> None:
    assert cents_to_mxn_decimal(35000) == Decimal("350.00")
    assert cents_to_mxn_decimal(1) == Decimal("0.01")
    assert mxn_decimal_to_cents("350.00") == 35000
    assert mxn_decimal_to_cents("0.01") == 1

    with pytest.raises(TypeError):
        cents_to_mxn_decimal(350.0)
    with pytest.raises(TypeError):
        cents_to_mxn_decimal(True)
    with pytest.raises(ValueError, match="non-negative"):
        cents_to_mxn_decimal(-1)

    with pytest.raises(TypeError):
        mxn_decimal_to_cents(350.0)
    with pytest.raises(TypeError):
        mxn_decimal_to_cents(False)
    for bad in ("-0.01", "350.005", "NaN", "Infinity", "", "abc"):
        with pytest.raises(ValueError, match=r".+"):
            mxn_decimal_to_cents(bad)


def test_mcp_tool_surface_is_closed_and_disjoint_from_forbidden_actions() -> None:
    expected_tools = {
        "create_order",
        "create_payment_request",
        "get_payment_status",
        "list_orders",
    }
    assert expected_tools == MCP_ALLOWED_TOOLS
    assert MCP_ALLOWED_TOOLS.isdisjoint(MCP_FORBIDDEN_TOOLS)


def test_role_projections_exclude_forbidden_fields() -> None:
    assert KITCHEN_ORDER_ALLOWED_FIELDS.isdisjoint(KITCHEN_ORDER_FORBIDDEN_FIELDS)
    assert "customer_alias" not in KITCHEN_ORDER_ALLOWED_FIELDS
    assert "customer_alias" in OWNER_ORDER_ALLOWED_FIELDS
    assert OWNER_ORDER_ALLOWED_FIELDS.isdisjoint(PROVIDER_SECRET_AND_BANK_FORBIDDEN_FIELDS)
    assert {"draft", "awaiting_confirmation", "outcome_unknown", "reconciled", "fulfilled"} <= (
        REQUEST_LIFECYCLE_STATES
    )


def test_pey_qr_request_and_response_border_contract() -> None:
    valid_request: dict[str, object] = {
        "amount": "350.00",
        "concept": "Anticipo pedido A17",
        "expiration": 1800,
        "bankAccountId": "cuenta-ficticia-A",
        "metadata": {"tavi_request_ref": "req-opaca-001"},
    }
    validate_pey_qr_request_payload(valid_request)
    validate_pey_qr_response_payload({"id": "qr-sintetico-ana", "qrString": "CODI_QR_SYNTHETIC"})

    with pytest.raises(TypeError):
        validate_pey_qr_request_payload({**valid_request, "amount": 350.0})
    with pytest.raises(ValueError, match="personal data"):
        validate_pey_qr_request_payload({**valid_request, "concept": "Pago ana@example.com"})
    with pytest.raises(ValueError, match="personal data"):
        validate_pey_qr_request_payload({**valid_request, "concept": "CLABE 012180001234567890"})
    with pytest.raises(ValueError, match="personal data"):
        validate_pey_qr_request_payload({**valid_request, "concept": "Tel 5512345678"})
    with pytest.raises(ValueError, match="bankAccountId"):
        validate_pey_qr_request_payload({**valid_request, "bankAccountId": ""})
    with pytest.raises(ValueError, match="qrString"):
        validate_pey_qr_response_payload({"id": "qr-sintetico-ana", "qrString": ""})


@pytest.mark.parametrize(
    ("override", "expected_reason"),
    [
        ({"id": "qr-sintetico-ana"}, "transaction_id_equals_qr_id"),
        ({"status": "PENDING"}, "status_not_paid"),
        ({"paymentMethod": "SPEI"}, "payment_method_not_codi"),
        ({"payableType": "PAYMENT_LINK"}, "payable_type_not_api_codi_qr"),
        ({"payableId": "qr-sintetico-luis"}, "payable_id_mismatch"),
        ({"currency": "USD"}, "currency_mismatch"),
        ({"bankAccountId": "cuenta-discordante-X"}, "bank_account_mismatch"),
        ({"amount": "200.00"}, "amount_mismatch"),
        ({"amount": 350.0}, "invalid_amount_format"),
    ],
)
def test_pey_transaction_verification_rejects_any_single_mismatch(
    override: dict[str, object],
    expected_reason: str,
) -> None:
    valid_tx: dict[str, object] = {
        "id": "abono-sintetico-1",
        "status": "PAID",
        "paymentMethod": "CODI",
        "payableType": "API_CODI_QR",
        "payableId": "qr-sintetico-ana",
        "currency": "MXN",
        "bankAccountId": "cuenta-ficticia-A",
        "amount": "350.00",
    }
    ok, reason = verify_pey_transaction_contract(
        valid_tx,
        expected_qr_id="qr-sintetico-ana",
        expected_account_id="cuenta-ficticia-A",
        expected_amount_cents=35000,
    )
    assert ok is True
    assert reason == "ok"

    mutated = {**valid_tx, **override}
    mutated_ok, mutated_reason = verify_pey_transaction_contract(
        mutated,
        expected_qr_id="qr-sintetico-ana",
        expected_account_id="cuenta-ficticia-A",
        expected_amount_cents=35000,
    )
    assert mutated_ok is False
    assert mutated_reason == expected_reason
