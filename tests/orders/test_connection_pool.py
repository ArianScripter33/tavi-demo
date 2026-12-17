from __future__ import annotations

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from tavi.db import connection as db_conn
from tavi.db.connection import (
    PoolConfig,
    close_pool,
    get_pool,
    open_connection,
    open_pool,
    pooled_connection,
    transaction,
)
from tavi.db.migrations import apply_migrations
from tavi.domain.errors import ValidationError
from tavi.identity.service import IdentityService
from tavi.runtime.demo_seed import seed_synthetic_demo
from tavi.runtime.server import create_runtime_app
from tavi.runtime.settings import RuntimeSettings
from tests.pg_harness import EphemeralPostgres, start_ephemeral_postgres

pytestmark = pytest.mark.orders


@pytest.fixture(scope="module")
def pg() -> Iterator[EphemeralPostgres]:
    instance = start_ephemeral_postgres()
    try:
        yield instance
    finally:
        instance.stop_and_cleanup()


@pytest.fixture(autouse=True)
def clean_tables(pg: EphemeralPostgres) -> Iterator[None]:
    close_pool(pg.dsn)
    pg.reset_tables()
    yield
    close_pool(pg.dsn)


def _count_other_backends(dsn: str) -> int:
    conn = open_connection(dsn)
    try:
        row = conn.execute(
            """
            SELECT COUNT(*) AS cnt
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
            """
        ).fetchone()
        assert row is not None
        return int(row["cnt"])
    finally:
        conn.close()


def _sessions_total(dsn: str) -> int:
    conn = open_connection(dsn)
    try:
        row = conn.execute(
            "SELECT sessions FROM pg_stat_database WHERE datname = current_database()"
        ).fetchone()
        assert row is not None
        return int(row["sessions"])
    finally:
        conn.close()


def test_repeated_transactions_and_auth_reuse_backend_pid(pg: EphemeralPostgres) -> None:
    seed = seed_synthetic_demo(pg.dsn)
    close_pool(pg.dsn)

    open_pool(pg.dsn, config=PoolConfig(min_size=1, max_size=1))
    identity = IdentityService(pg.dsn)

    tx_pids: list[int] = []
    for _ in range(6):
        with transaction(pg.dsn) as conn:
            row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
            assert row is not None
            tx_pids.append(int(row["pid"]))

    read_pids: list[int] = []
    for _ in range(6):
        with pooled_connection(pg.dsn) as conn:
            row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
            assert row is not None
            read_pids.append(int(row["pid"]))

    # All sequential checkouts against a 1-connection pool must reuse the exact same backend PID.
    assert len(set(tx_pids)) == 1
    assert set(tx_pids) == set(read_pids)

    # Repeated authentication calls must reuse the warm pooled connection without new PG sessions.
    sessions_before = _sessions_total(pg.dsn)
    for _ in range(10):
        actor = identity.authenticate_client_token(seed["owner_mcp_token"])
        assert actor.shop_id == "obrador-A"
        web_actor, _ = identity.authenticate_web_session(seed["owner_web_session_cookie"])
        assert web_actor.shop_id == "obrador-A"
    sessions_after = _sessions_total(pg.dsn)

    # Subtract 1 for the _sessions_total probe connection itself.
    assert sessions_after - sessions_before <= 1

    # Backend PID is still the exact same pooled backend after 20 auth calls.
    with pooled_connection(pg.dsn) as conn:
        row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
        assert row is not None
        assert int(row["pid"]) == tx_pids[0]


def test_pool_bounds_concurrent_backends_by_max_size(pg: EphemeralPostgres) -> None:
    max_size = 4
    open_pool(pg.dsn, config=PoolConfig(min_size=1, max_size=max_size))

    def _run_query(idx: int) -> int:
        if idx % 2 == 0:
            with transaction(pg.dsn) as conn:
                row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
                assert row is not None
                return int(row["pid"])
        with pooled_connection(pg.dsn) as conn:
            row = conn.execute("SELECT pg_backend_pid() AS pid").fetchone()
            assert row is not None
            return int(row["pid"])

    with ThreadPoolExecutor(max_workers=20) as executor:
        observed_pids = list(executor.map(_run_query, range(40)))

    assert len(observed_pids) == 40
    assert 1 <= len(set(observed_pids)) <= max_size


def test_fastapi_lifespan_opens_and_closes_pool_cleanly_repeatedly(pg: EphemeralPostgres) -> None:
    seed = seed_synthetic_demo(pg.dsn)
    close_pool(pg.dsn)

    settings = RuntimeSettings(
        database_url=pg.dsn,
        db_pool_min_size=2,
        db_pool_max_size=4,
        enable_demo_login=True,
    )
    for _ in range(3):
        app = create_runtime_app(settings)
        with TestClient(app) as client:
            pool = get_pool(pg.dsn)
            assert not pool.closed
            assert pool.min_size == 2
            assert pool.max_size == 4

            client.cookies.set("tavi_session", seed["owner_web_session_cookie"])
            r_panel = client.get("/panel")
            assert r_panel.status_code == 200

            r_api = client.get(
                "/v1/orders",
                headers={"Authorization": f"Bearer {seed['owner_mcp_token']}"},
            )
            assert r_api.status_code == 200

        # After lifespan exits, pool is closed and no pooled backends remain open.
        assert pg.dsn not in db_conn._POOLS
        assert _count_other_backends(pg.dsn) == 0


def test_apply_migrations_uses_dedicated_connection_outside_pool(pg: EphemeralPostgres) -> None:
    close_pool(pg.dsn)
    assert pg.dsn not in db_conn._POOLS
    applied = apply_migrations(pg.dsn)
    assert applied == []
    assert pg.dsn not in db_conn._POOLS
    assert _count_other_backends(pg.dsn) == 0


def test_runtime_settings_pool_config_parsing_and_validation() -> None:
    base_env = {"TAVI_DATABASE_URL": "postgresql://postgres@127.0.0.1:5432/tavi_test"}
    defaults = RuntimeSettings.from_env(base_env)
    assert defaults.to_pool_config() == PoolConfig(
        min_size=2,
        max_size=10,
        timeout=30.0,
        max_idle=300.0,
        max_lifetime=1800.0,
    )

    custom = RuntimeSettings.from_env(
        {
            **base_env,
            "TAVI_DB_POOL_MIN_SIZE": "3",
            "TAVI_DB_POOL_MAX_SIZE": "12",
            "TAVI_DB_POOL_TIMEOUT": "15.5",
            "TAVI_DB_POOL_MAX_IDLE": "120",
            "TAVI_DB_POOL_MAX_LIFETIME": "900",
        }
    )
    assert custom.to_pool_config() == PoolConfig(
        min_size=3,
        max_size=12,
        timeout=15.5,
        max_idle=120.0,
        max_lifetime=900.0,
    )

    with pytest.raises(ValidationError, match="TAVI_DB_POOL_MIN_SIZE"):
        RuntimeSettings.from_env({**base_env, "TAVI_DB_POOL_MIN_SIZE": "not-an-int"})

    with pytest.raises(ValidationError, match="TAVI_DB_POOL_TIMEOUT"):
        RuntimeSettings.from_env({**base_env, "TAVI_DB_POOL_TIMEOUT": "abc"})

    with pytest.raises(ValidationError, match="db_pool_min_size"):
        RuntimeSettings.from_env(
            {**base_env, "TAVI_DB_POOL_MIN_SIZE": "8", "TAVI_DB_POOL_MAX_SIZE": "4"}
        )

    with pytest.raises(ValidationError, match="db_pool_max_size"):
        RuntimeSettings.from_env({**base_env, "TAVI_DB_POOL_MAX_SIZE": "0"})
