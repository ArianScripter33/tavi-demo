from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import psycopg
from psycopg.rows import dict_row


def open_connection(dsn: str) -> psycopg.Connection[dict[str, Any]]:
    return psycopg.connect(dsn, row_factory=dict_row, autocommit=False)


@contextmanager
def transaction(dsn: str) -> Iterator[psycopg.Connection[dict[str, Any]]]:
    conn = open_connection(dsn)
    try:
        with conn.transaction():
            yield conn
    finally:
        conn.close()
