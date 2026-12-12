from __future__ import annotations

import stat
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from tavi.db.connection import transaction
from tavi.domain.errors import UnauthorizedError, ValidationError
from tavi.identity.service import IdentityService, hash_secret
from tavi.runtime.pilot import (
    PILOT_COOK,
    PILOT_OWNER,
    PILOT_SHOP,
    bind_pilot_destination,
    main,
    prepare_pilot,
    write_pilot_access,
)
from tavi.runtime.server import create_runtime_app
from tavi.runtime.settings import RuntimeSettings
from tavi.web.security import CSRF_HEADER_NAME, SESSION_COOKIE_NAME
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.journeys

_ORIGIN = "https://piloto.tavi.example.test"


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
    prepare_pilot(pg_cluster.dsn, deposit_cents=1)
    return pg_cluster.dsn


def _sign_in(client: TestClient, code: str, origin: str = _ORIGIN) -> int:
    return client.post(
        "/login/pilot",
        data={"code": code},
        headers={"Origin": origin},
        follow_redirects=False,
    ).status_code


def test_private_sessions_separate_roles_and_keep_pilot_unfunded(dsn: str, tmp_path: Path) -> None:
    access_file = write_pilot_access(dsn, tmp_path)
    assert stat.S_IMODE(access_file.stat().st_mode) == 0o600
    codes = dict(line.split("=", 1) for line in access_file.read_text().splitlines())
    owner_code, kitchen_code = codes["duena"], codes["cocina"]
    identity = IdentityService(dsn)
    with pytest.raises(UnauthorizedError):
        identity.authenticate_web_session(owner_code)

    app = create_runtime_app(
        RuntimeSettings.from_env(
            {
                "TAVI_DATABASE_URL": dsn,
                "TAVI_PUBLIC_BASE_URL": f"{_ORIGIN}:443",
                "TAVI_ENABLE_PILOT_LOGIN": "true",
            }
        )
    )
    with closing(TestClient(app, base_url=_ORIGIN.replace("https://", "http://"))) as http:
        assert "Código privado de acceso" not in http.get("/login").text
        assert _sign_in(http, owner_code) == 403
    with (
        TestClient(app, base_url=_ORIGIN) as owner,
        closing(TestClient(app, base_url=_ORIGIN)) as kitchen,
    ):
        login = owner.get("/login")
        assert "Código privado de acceso" in login.text
        assert "/login/demo" not in login.text
        assert login.headers["cache-control"] == "no-store"
        assert _sign_in(owner, owner_code, origin="http://piloto.tavi.example.test") == 403
        assert owner.post("/login/pilot", data={"code": owner_code}).status_code == 403
        signed_in = owner.post(
            "/login/pilot",
            data={"code": owner_code},
            headers={"Origin": _ORIGIN},
            follow_redirects=False,
        )
        assert signed_in.status_code == 303
        assert signed_in.headers["location"] == "/chat"
        assert "Secure" in signed_in.headers["set-cookie"]
        assert "HttpOnly" in signed_in.headers["set-cookie"]
        assert owner_code not in signed_in.headers["set-cookie"]
        assert _sign_in(kitchen, owner_code) == 401
        assert _sign_in(owner, kitchen_code) == 403
        assert _sign_in(kitchen, kitchen_code) == 303
        assert owner.cookies[SESSION_COOKIE_NAME] != kitchen.cookies[SESSION_COOKIE_NAME]

        with transaction(dsn) as conn:
            shop = conn.execute(
                "SELECT bank_account_active, active_bank_account_id FROM shops WHERE id = %s",
                (PILOT_SHOP,),
            ).fetchone()
        assert shop == {"bank_account_active": False, "active_bank_account_id": None}
        assert owner.get("/chat").status_code == 200
        assert kitchen.get("/chat").status_code == 403
        assert kitchen.get("/panel").status_code == 403
        assert kitchen.get("/v1/orders/B18").status_code == 404
        kitchen_order = kitchen.get("/v1/orders/A17").json()
        assert "customer_alias" not in kitchen_order
        assert kitchen_order["ready_to_prepare"] is False
        assert "Esperando anticipo" in kitchen.get("/cocina").text

        _, csrf = identity.authenticate_web_session(owner.cookies[SESSION_COOKIE_NAME])
        csrf_headers = {CSRF_HEADER_NAME: csrf}
        owner_orders = owner.get("/v1/orders").json()["items"]
        assert {(o["reference"], o["deposit_cents"]) for o in owner_orders} == {
            ("A17", 1),
            ("B18", 1),
        }
        request_data = {"order_id": "A17", "order_revision": 1, "idempotency_key": "pilot-a17"}
        _, kitchen_csrf = identity.authenticate_web_session(kitchen.cookies[SESSION_COOKIE_NAME])
        assert (
            kitchen.post(
                "/v1/requests",
                json=request_data,
                headers={CSRF_HEADER_NAME: kitchen_csrf},
            ).status_code
            == 403
        )
        request = owner.post("/v1/requests", json=request_data, headers=csrf_headers)
        assert request.status_code == 409
        assert request.json()["error"] == "bank_account_inactive"


def test_private_code_expires_and_membership_revocation_blocks_redeem(dsn: str) -> None:
    identity = IdentityService(dsn)
    expired = identity.issue_pilot_access_code(shop_id=PILOT_SHOP, person_id=PILOT_OWNER)
    with transaction(dsn) as conn:
        conn.execute(
            "UPDATE web_sessions SET expires_at = NOW() WHERE session_token_hash = %s",
            (hash_secret(expired),),
        )
    with pytest.raises(UnauthorizedError):
        identity.redeem_pilot_access_code(expired)

    kitchen_code = identity.issue_pilot_access_code(shop_id=PILOT_SHOP, person_id=PILOT_COOK)
    _, owner_token, _ = identity.create_web_session(shop_id=PILOT_SHOP, person_id=PILOT_OWNER)
    owner_actor, _ = identity.authenticate_web_session(owner_token)
    identity.offboard_member(actor=owner_actor, target_person_id=PILOT_COOK)
    with pytest.raises(UnauthorizedError):
        identity.redeem_pilot_access_code(kitchen_code)
    with transaction(dsn) as conn:
        session = conn.execute(
            "SELECT status FROM web_sessions WHERE session_token_hash = %s",
            (hash_secret(kitchen_code),),
        ).fetchone()
    assert session == {"status": "revoked"}


def test_only_one_concurrent_redeem_can_create_a_session(dsn: str) -> None:
    identity = IdentityService(dsn)
    code = identity.issue_pilot_access_code(shop_id=PILOT_SHOP, person_id=PILOT_OWNER)

    def redeem() -> str | None:
        try:
            token, _ = identity.redeem_pilot_access_code(code)
        except UnauthorizedError:
            return None
        return token

    with ThreadPoolExecutor(max_workers=2) as pool:
        attempts = (pool.submit(redeem), pool.submit(redeem))
        tokens = [token for attempt in attempts if (token := attempt.result()) is not None]
    assert len(tokens) == 1
    actor, _ = identity.authenticate_web_session(tokens[0])
    assert actor.role == "owner"


def test_pilot_login_default_is_closed_and_rejects_unsafe_startup(dsn: str) -> None:
    default_app = create_runtime_app(RuntimeSettings(database_url=dsn))
    with TestClient(default_app) as client:
        assert "Código privado de acceso" not in client.get("/login").text
        assert _sign_in(client, "ficticio") == 403
    with pytest.raises(ValidationError, match="HTTPS"):
        create_runtime_app(
            RuntimeSettings(
                database_url=dsn,
                enable_pilot_login=True,
                public_base_url="http://piloto.tavi.example.test",
            )
        )
    with pytest.raises(ValidationError, match="loopback"):
        create_runtime_app(
            RuntimeSettings(database_url=dsn, enable_pilot_login=True, host="pilot.example.test")
        )
    with pytest.raises(ValidationError, match="TAVI_ENABLE_DEMO_LOGIN"):
        create_runtime_app(
            RuntimeSettings(database_url=dsn, enable_pilot_login=True, enable_demo_login=True)
        )


def test_operator_cannot_bootstrap_existing_or_remote_database(dsn: str, tmp_path: Path) -> None:
    with pytest.raises(ValidationError, match="sin comercios existentes"):
        prepare_pilot(dsn, deposit_cents=1)
    external_dsn = "host=127.0.0.1 hostaddr=192.0.2.1 dbname=outside"
    with pytest.raises(ValidationError, match="host local"):
        prepare_pilot(external_dsn, deposit_cents=1)
    with pytest.raises(ValidationError, match="host local"):
        write_pilot_access(external_dsn, tmp_path)
    assert not list(tmp_path.iterdir())


def test_bind_destination_uses_explicit_provider_id(
    dsn: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    account_id = "01" + "0" * 23 + "1"
    monkeypatch.setenv("TAVI_C6_DATABASE_URL", dsn)
    monkeypatch.setenv("TAVI_C6_BANK_ACCOUNT_ID", account_id)
    monkeypatch.setattr("sys.argv", ["pilot", "bind-destination"])
    main()
    assert account_id not in capsys.readouterr().out
    with transaction(dsn) as conn:
        row = conn.execute(
            """
            SELECT active_bank_account_id, bank_account_active, masked_destination
            FROM shops WHERE id = %s
            """,
            (PILOT_SHOP,),
        ).fetchone()
    assert row == {
        "active_bank_account_id": account_id,
        "bank_account_active": True,
        "masked_destination": "Destino CoDi ****0001",
    }


def test_bind_destination_rejects_implicit_id_and_nonlocal_database(dsn: str) -> None:
    with pytest.raises(ValidationError, match="bankAccountId"):
        bind_pilot_destination(dsn, bank_account_id="default")
    with pytest.raises(ValidationError, match="host local"):
        bind_pilot_destination(
            "host=127.0.0.1 hostaddr=192.0.2.1 dbname=outside",
            bank_account_id="01" + "0" * 24,
        )
    with transaction(dsn) as conn:
        row = conn.execute(
            "SELECT bank_account_active FROM shops WHERE id = %s", (PILOT_SHOP,)
        ).fetchone()
    assert row == {"bank_account_active": False}
