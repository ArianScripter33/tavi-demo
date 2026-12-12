from __future__ import annotations

import re
import threading
from collections.abc import Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from tavi.domain.errors import (
    ConflictError,
    ForbiddenError,
    IdempotencyConflictError,
    TaviError,
    UnauthorizedError,
    VersionConflictError,
)
from tavi.identity.service import IdentityService
from tavi.orders.service import OrderService
from tavi.web.approve.routes import build_approve_router
from tavi.web.security import SESSION_COOKIE_NAME
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.orders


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


def _seed_bakery(dsn: str) -> tuple[IdentityService, OrderService, dict[str, Any]]:
    identity = IdentityService(dsn)
    orders = OrderService(dsn, identity)

    identity.create_shop(
        shop_id="obrador-A",
        name="Obrador A",
        active_bank_account_id="cuenta-ficticia-A",
        bank_account_active=True,
        masked_destination="Cuenta ****1234",
    )
    identity.create_shop(
        shop_id="obrador-B",
        name="Obrador B",
        active_bank_account_id="cuenta-ficticia-B",
        bank_account_active=True,
        masked_destination="Cuenta ****9876",
    )

    identity.create_person(
        person_id="duena-ficticia",
        external_issuer="https://accounts.example.test",
        external_sub="sub-duena-a",
        display_name="Dueña A",
    )
    identity.create_person(
        person_id="ayudante-ficticio",
        external_issuer="https://accounts.example.test",
        external_sub="sub-ayudante-a",
        display_name="Ayudante A",
    )
    identity.create_person(
        person_id="cuenta-ajena-ficticia",
        external_issuer="https://accounts.example.test",
        external_sub="sub-ajena",
        display_name="Persona Ajena",
    )

    identity.add_membership(shop_id="obrador-A", person_id="duena-ficticia", role="owner")
    _, owner_web_token, owner_csrf = identity.create_web_session(
        shop_id="obrador-A", person_id="duena-ficticia"
    )
    owner_web_actor, _ = identity.authenticate_web_session(owner_web_token)
    chat_id, chat_token = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="chat_phone",
        scopes=["orders:read", "orders:write", "requests:prepare"],
    )
    laptop_id, laptop_token = identity.grant_client(
        shop_id="obrador-A",
        person_id="duena-ficticia",
        client_name="laptop",
        scopes=["orders:read", "orders:write", "requests:prepare"],
    )

    return (
        identity,
        orders,
        {
            "owner_web_token": owner_web_token,
            "owner_csrf": owner_csrf,
            "owner_web_actor": owner_web_actor,
            "chat_id": chat_id,
            "chat_actor": identity.authenticate_client_token(chat_token),
            "laptop_id": laptop_id,
            "laptop_actor": identity.authenticate_client_token(laptop_token),
        },
    )


def test_two_equal_deposit_orders_and_separate_human_approvals(dsn: str) -> None:
    _, orders, ctx = _seed_bakery(dsn)
    owner = ctx["owner_web_actor"]

    a17 = orders.create_order(
        actor=owner,
        idempotency_key="idem-ord-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel de chocolate",
        total_cents=70000,
        deposit_cents=35000,
    )
    b18 = orders.create_order(
        actor=owner,
        idempotency_key="idem-ord-b18",
        order_id="B18",
        reference="B18",
        customer_alias="Luis",
        product="Pastel de vainilla",
        total_cents=70000,
        deposit_cents=35000,
    )

    req_a = orders.create_payment_request(
        actor=ctx["chat_actor"],
        order_id=a17["order_id"],
        order_revision=1,
        idempotency_key="idem-req-a17",
    )
    req_b = orders.create_payment_request(
        actor=ctx["chat_actor"],
        order_id=b18["order_id"],
        order_revision=1,
        idempotency_key="idem-req-b18",
    )
    assert req_a["request_id"] != req_b["request_id"]
    assert req_a["amount_cents"] == 35000
    assert req_b["amount_cents"] == 35000

    # Non-web agent client cannot approve payment request.
    with pytest.raises(ForbiddenError):
        orders.approve_payment_request(
            actor=ctx["chat_actor"],
            payment_request_id=req_a["request_id"],
        )

    apr_a = orders.approve_payment_request(actor=owner, payment_request_id=req_a["request_id"])
    apr_b = orders.approve_payment_request(actor=owner, payment_request_id=req_b["request_id"])
    assert apr_a.id != apr_b.id
    assert apr_a.order_id == "A17"
    assert apr_b.order_id == "B18"


def test_idempotency_double_click_conflict_and_distinct_keys_same_version(dsn: str) -> None:
    _, orders, ctx = _seed_bakery(dsn)
    owner = ctx["owner_web_actor"]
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

    first = orders.create_payment_request(
        actor=ctx["chat_actor"],
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-1",
    )
    retry = orders.create_payment_request(
        actor=ctx["chat_actor"],
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-1",
    )
    assert first["request_id"] == retry["request_id"]

    with pytest.raises(IdempotencyConflictError):
        orders.create_payment_request(
            actor=ctx["chat_actor"],
            order_id="A17",
            order_revision=1,
            idempotency_key="idem-req-1",
            expiration_seconds=3600,
        )

    # Different client with different key for same (shop, order, rev, purpose) gets active draft.
    second_client = orders.create_payment_request(
        actor=ctx["laptop_actor"],
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-other-key",
    )
    assert second_client["request_id"] == first["request_id"]


@pytest.mark.parametrize("first_actor_key", ["chat_actor", "laptop_actor"])
def test_competing_sql_connections_both_orders_and_approval_invalidation(
    dsn: str,
    first_actor_key: str,
) -> None:
    _, orders, ctx = _seed_bakery(dsn)
    owner = ctx["owner_web_actor"]
    orders.create_order(
        actor=owner,
        idempotency_key="idem-ord-a17",
        order_id="A17",
        reference="A17",
        customer_alias="Ana",
        product="Pastel de chocolate",
        delivery_date="2026-12-11",
        total_cents=70000,
        deposit_cents=35000,
    )
    req = orders.create_payment_request(
        actor=ctx["chat_actor"],
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )
    approval = orders.approve_payment_request(actor=owner, payment_request_id=req["request_id"])
    assert orders.get_approval_status(approval_id=approval.id) == "valid"

    second_actor_key = "laptop_actor" if first_actor_key == "chat_actor" else "chat_actor"
    first_actor = ctx[first_actor_key]
    second_actor = ctx[second_actor_key]

    read_barrier = threading.Barrier(2)
    first_committed = threading.Event()
    results: dict[str, Any] = {}

    def run_first() -> None:
        seen = orders.get_order(actor=first_actor, order_id="A17")
        assert seen["revision"] == 1
        read_barrier.wait(timeout=5)
        results["first"] = orders.patch_order(
            actor=first_actor,
            order_id="A17",
            expected_revision=1,
            delivery_date="2026-12-12",
        )
        first_committed.set()

    def run_second() -> None:
        seen = orders.get_order(actor=second_actor, order_id="A17")
        assert seen["revision"] == 1
        read_barrier.wait(timeout=5)
        assert first_committed.wait(timeout=5)
        try:
            orders.patch_order(
                actor=second_actor,
                order_id="A17",
                expected_revision=1,
                product="Pastel de chocolate sin nueces",
            )
        except VersionConflictError as exc:
            results["second_error"] = exc

    t1 = threading.Thread(target=run_first)
    t2 = threading.Thread(target=run_second)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert results["first"]["revision"] == 2
    assert results["first"]["delivery_date"] == "2026-12-12"
    err: VersionConflictError = results["second_error"]
    assert err.status_code == 412
    assert err.current_revision == 2
    assert err.preserved_proposal == {"product": "Pastel de chocolate sin nueces"}
    assert orders.get_approval_status(approval_id=approval.id) == "invalidated"


def test_invitation_wrong_account_and_concurrent_single_use_redeem(dsn: str) -> None:
    identity, _, ctx = _seed_bakery(dsn)
    owner = ctx["owner_web_actor"]

    inv = identity.create_invitation(
        actor=owner,
        intended_person_id="ayudante-ficticio",
        role="kitchen",
        ttl_hours=24,
    )

    with pytest.raises(ForbiddenError):
        identity.redeem_invitation(
            authenticated_person_id="cuenta-ajena-ficticia",
            raw_secret=inv.secret,
        )

    barrier = threading.Barrier(2)
    successes: list[str] = []
    conflicts: list[Exception] = []
    lock = threading.Lock()

    def attempt_redeem() -> None:
        barrier.wait(timeout=5)
        try:
            mem_id = identity.redeem_invitation(
                authenticated_person_id="ayudante-ficticio",
                raw_secret=inv.secret,
            )
            with lock:
                successes.append(mem_id)
        except ConflictError as exc:
            with lock:
                conflicts.append(exc)

    threads = [threading.Thread(target=attempt_redeem) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)

    assert len(successes) == 1
    assert len(conflicts) == 1

    with pytest.raises(ConflictError):
        identity.redeem_invitation(
            authenticated_person_id="ayudante-ficticio",
            raw_secret=inv.secret,
        )


def test_client_revocation_and_concurrent_offboarding_serialization(dsn: str) -> None:
    identity, orders, ctx = _seed_bakery(dsn)
    owner = ctx["owner_web_actor"]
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

    # Revoke chat client; laptop remains active.
    identity.revoke_client(actor=owner, client_id=ctx["chat_id"])
    with pytest.raises(UnauthorizedError):
        orders.list_orders(actor=ctx["chat_actor"])
    assert len(orders.list_orders(actor=ctx["laptop_actor"])) == 1

    # Add second owner to test concurrent offboarding vs patch serialization without deadlocks.
    identity.add_membership(shop_id="obrador-A", person_id="ayudante-ficticio", role="owner")
    _, emp_token = identity.grant_client(
        shop_id="obrador-A",
        person_id="ayudante-ficticio",
        client_name="emp-phone",
        scopes=["orders:read", "orders:write"],
    )
    emp_actor = identity.authenticate_client_token(emp_token)

    barrier = threading.Barrier(2)
    outcomes: dict[str, str] = {}

    def do_offboard() -> None:
        barrier.wait(timeout=5)
        identity.offboard_member(actor=owner, target_person_id="ayudante-ficticio")
        outcomes["offboard"] = "ok"

    def do_patch() -> None:
        barrier.wait(timeout=5)
        try:
            orders.patch_order(
                actor=emp_actor,
                order_id="A17",
                expected_revision=1,
                product="Pastel editado",
            )
            outcomes["patch"] = "committed_before_offboard"
        except UnauthorizedError:
            outcomes["patch"] = "blocked_by_offboard"

    t1 = threading.Thread(target=do_offboard)
    t2 = threading.Thread(target=do_patch)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)

    assert outcomes["offboard"] == "ok"
    assert outcomes["patch"] in {"committed_before_offboard", "blocked_by_offboard"}
    with pytest.raises(UnauthorizedError):
        orders.get_order(actor=emp_actor, order_id="A17")


def test_web_approval_preserves_order_across_login_and_enforces_csrf(dsn: str) -> None:
    identity, orders, ctx = _seed_bakery(dsn)
    owner = ctx["owner_web_actor"]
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
        actor=ctx["chat_actor"],
        order_id="A17",
        order_revision=1,
        idempotency_key="idem-req-a17",
    )

    app = FastAPI()

    @app.exception_handler(TaviError)
    def handle_tavi_error(_request: Any, exc: TaviError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.error_code})

    app.include_router(build_approve_router(identity, orders))
    client = TestClient(app)

    # Unauthenticated visit redirects with opaque draft_ref (no order data in URL).
    unauth = client.get(f"/approve/{req['request_id']}", follow_redirects=False)
    assert unauth.status_code == 303
    location = unauth.headers["location"]
    assert location.startswith("/login?draft_ref=drf_")
    assert "Ana" not in location
    assert "350" not in location

    match = re.search(r"draft_ref=([^&]+)", location)
    assert match is not None
    draft_ref = match.group(1)

    # Returning after login restores exact approval screen.
    client.cookies.set(SESSION_COOKIE_NAME, ctx["owner_web_token"])
    returned = client.get(f"/login/return?draft_ref={draft_ref}", follow_redirects=True)
    assert returned.status_code == 200
    assert "A17" in returned.text
    assert "MXN 350.00" in returned.text

    # Invalid CSRF rejected.
    bad_csrf = client.post(
        f"/approve/{req['request_id']}",
        data={"csrf_token": "wrong-csrf"},
    )
    assert bad_csrf.status_code == 403

    # Valid CSRF succeeds.
    good_csrf = client.post(
        f"/approve/{req['request_id']}",
        data={"csrf_token": ctx["owner_csrf"]},
    )
    assert good_csrf.status_code == 200
    assert "Aprobación registrada" in good_csrf.text
