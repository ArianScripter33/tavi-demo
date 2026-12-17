from __future__ import annotations

import atexit
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any, cast

import psycopg
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from tavi.domain.errors import ValidationError

DictConnection = psycopg.Connection[dict[str, Any]]
DictConnectionPool = ConnectionPool[DictConnection]


@dataclass(frozen=True)
class PoolConfig:
    """Bounded single-instance PostgreSQL connection pool configuration."""

    min_size: int = 2
    max_size: int = 10
    timeout: float = 30.0
    max_idle: float = 300.0
    max_lifetime: float = 1800.0

    def __post_init__(self) -> None:
        if self.min_size < 0:
            raise ValidationError("db_pool_min_size must be >= 0")
        if self.max_size < 1:
            raise ValidationError("db_pool_max_size must be >= 1")
        if self.min_size > self.max_size:
            raise ValidationError("db_pool_min_size must be <= db_pool_max_size")
        if self.timeout <= 0:
            raise ValidationError("db_pool_timeout must be > 0")
        if self.max_idle <= 0:
            raise ValidationError("db_pool_max_idle must be > 0")
        if self.max_lifetime <= 0:
            raise ValidationError("db_pool_max_lifetime must be > 0")


DEFAULT_POOL_CONFIG = PoolConfig()

_POOL_LOCK = threading.RLock()
_POOLS: dict[str, tuple[DictConnectionPool, PoolConfig]] = {}


def _build_pool(dsn: str, config: PoolConfig) -> DictConnectionPool:
    return ConnectionPool(
        conninfo=dsn,
        connection_class=cast(type[DictConnection], psycopg.Connection),
        kwargs={"row_factory": dict_row, "autocommit": False},
        min_size=config.min_size,
        max_size=config.max_size,
        timeout=config.timeout,
        max_idle=config.max_idle,
        max_lifetime=config.max_lifetime,
        open=False,
    )


def open_connection(dsn: str) -> DictConnection:
    """Open a dedicated non-pooled connection (for migrations and test harness only)."""
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=False)


def open_pool(dsn: str, *, config: PoolConfig | None = None) -> DictConnectionPool:
    """Open and warm the shared connection pool for a DSN."""
    effective = config or DEFAULT_POOL_CONFIG
    stale_pool: DictConnectionPool | None = None
    with _POOL_LOCK:
        existing = _POOLS.get(dsn)
        if existing is not None:
            existing_pool, existing_config = existing
            if not existing_pool.closed and existing_config == effective:
                return existing_pool
            _POOLS.pop(dsn, None)
            if not existing_pool.closed:
                stale_pool = existing_pool
        pool = _build_pool(dsn, effective)
        try:
            pool.open(wait=True, timeout=effective.timeout)
        except Exception:
            pool.close()
            raise
        _POOLS[dsn] = (pool, effective)
    if stale_pool is not None:
        stale_pool.close()
    return pool


def get_pool(dsn: str, *, config: PoolConfig | None = None) -> DictConnectionPool:
    """Return the active shared pool for a DSN, lazily opening one if needed."""
    with _POOL_LOCK:
        existing = _POOLS.get(dsn)
        if existing is not None and not existing[0].closed:
            return existing[0]
    return open_pool(dsn, config=config)


def close_pool(dsn: str) -> None:
    """Close and deregister the shared pool for a DSN."""
    with _POOL_LOCK:
        entry = _POOLS.pop(dsn, None)
    if entry is not None and not entry[0].closed:
        entry[0].close()


def close_all_pools() -> None:
    """Close and deregister all shared pools in the current process."""
    with _POOL_LOCK:
        entries = list(_POOLS.values())
        _POOLS.clear()
    for pool, _ in entries:
        if not pool.closed:
            pool.close()


atexit.register(close_all_pools)


@contextmanager
def pooled_connection(dsn: str) -> Iterator[DictConnection]:
    """Check out a pooled connection and return it cleanly on exit."""
    pool = get_pool(dsn)
    with pool.connection() as conn:
        yield conn


@contextmanager
def transaction(dsn: str) -> Iterator[DictConnection]:
    """Run a database transaction on a pooled connection."""
    with pooled_connection(dsn) as conn, conn.transaction():
        yield conn
