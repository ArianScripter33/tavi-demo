from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.contracts._schemas import SUPPORTED_CURRENCY, find_floats_in_json, is_strict_int

pytestmark = pytest.mark.contract

REPO_ROOT = Path(__file__).resolve().parents[2]
SCENARIOS_PATH = REPO_ROOT / "tests" / "cases" / "c1_c5_escenarios.json"
TLA_PATH = REPO_ROOT / "specs" / "formal" / "pedidos" / "OrderEdits.tla"
CFG_PATH = REPO_ROOT / "specs" / "formal" / "pedidos" / "OrderEdits.cfg"

REQUIRED_SCENARIO_IDS: frozenset[str] = frozenset(
    {
        "c1_two_equal_deposits_only_a_released",
        "c1_concurrent_edit_version_conflict_both_orders",
        "c2_idempotent_retry_same_key_same_payload",
        "c2_idempotency_key_conflict_different_payload",
        "c2_different_keys_same_order_revision_deposit",
        "c2_duplicate_webhook_and_polling_and_second_tx_same_qr",
        "c3_invalid_webhook_signature_rejected",
        "c3_stale_webhook_timestamp_rejected",
        "c3_wrong_receiving_account_in_review",
        "c3_mismatched_amount_partial_and_overpay_in_review",
        "c3_non_authoritative_signals_keep_waiting",
        "c3_edit_invalidates_approval_and_late_payment_on_superseded_revision",
        "c4_timeout_after_post_codi_qr_outcome_unknown",
        "c4_transient_lookup_error_and_worker_crash_recovery",
        "c5_role_and_shop_isolation_owner_kitchen_other_shop",
        "c5_invitation_single_use_wrong_account_and_concurrent_redeem",
        "c5_client_revocation_and_employee_offboarding_concurrency",
    }
)

_CLABE_18_RE = re.compile(r"(?<!\d)\d{18}(?!\d)")
_LIVE_KEY_RE = re.compile(r"\b(sk_live_|pk_live_|pey_live_|whsec_[A-Za-z0-9]{16,})\b")


def _load_catalog() -> dict[str, Any]:
    raw: Any = json.loads(SCENARIOS_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict)
    return raw


def test_c1_c5_catalog_metadata_zero_floats_and_no_real_secrets() -> None:
    raw_text = SCENARIOS_PATH.read_text(encoding="utf-8")
    assert _CLABE_18_RE.search(raw_text) is None
    assert _LIVE_KEY_RE.search(raw_text) is None

    catalog = _load_catalog()
    assert catalog["schema_version"] == 1
    assert catalog["environment"] == "synthetic_offline"
    assert catalog["currency"] == SUPPORTED_CURRENCY
    assert find_floats_in_json(catalog) == []

    base_case_path = SCENARIOS_PATH.parent / str(catalog["base_case_file"])
    assert base_case_path.is_file()
    assert "C6" in catalog["excluded_from_offline"]


def test_c1_c5_catalog_covers_all_required_criteria_and_scenarios() -> None:
    catalog = _load_catalog()
    scenarios = catalog["scenarios"]
    assert isinstance(scenarios, list)

    seen_ids: set[str] = set()
    covered_criteria: set[str] = set()

    for scenario in scenarios:
        scenario_id = scenario["id"]
        assert isinstance(scenario_id, str)
        assert scenario_id not in seen_ids, f"Duplicate scenario id: {scenario_id}"
        seen_ids.add(scenario_id)

        criteria = scenario["acceptance_criteria"]
        assert isinstance(criteria, list)
        assert criteria
        assert "C6" not in criteria, f"Offline scenario {scenario_id} must not claim C6"
        covered_criteria.update(criteria)

        slice_target = scenario["slice_target"]
        assert is_strict_int(slice_target)
        assert slice_target in {1, 2, 3, 4, 5}

        assert isinstance(scenario["actions"], list)
        assert scenario["actions"]
        assert isinstance(scenario["expected"], dict)
        assert scenario["expected"]

    assert covered_criteria == {"C1", "C2", "C3", "C4", "C5"}
    assert REQUIRED_SCENARIO_IDS.issubset(seen_ids)


def test_formal_tla_spec_and_cfg_declare_four_verified_invariants() -> None:
    assert TLA_PATH.is_file()
    assert CFG_PATH.is_file()

    tla_text = TLA_PATH.read_text(encoding="utf-8")
    cfg_text = CFG_PATH.read_text(encoding="utf-8")

    for invariant in (
        "NoLostEdit",
        "RevocationRespected",
        "CurrentConsent",
        "OneIntentPerRevision",
    ):
        assert f"{invariant} ==" in tla_text
        assert invariant in cfg_text
