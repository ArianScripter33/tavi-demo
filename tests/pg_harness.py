from __future__ import annotations

import os
import shutil
import socket
import subprocess
from dataclasses import dataclass
from pathlib import Path

from tavi.db.connection import close_pool, open_connection
from tavi.db.migrations import apply_migrations

HOMEBREW_PG17_BIN = Path("/opt/homebrew/opt/postgresql@17/bin")
REPO_ROOT = Path(__file__).resolve().parents[1]


def _resolve_pg_binary(name: str) -> str:
    candidate = HOMEBREW_PG17_BIN / name
    if candidate.is_file():
        return str(candidate)
    found = shutil.which(name)
    if found:
        return found
    raise RuntimeError(f"PostgreSQL 17 binary not found: {name}")


def _free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class EphemeralPostgres:
    data_dir: Path
    port: int
    dsn: str

    def stop_and_cleanup(self) -> None:
        close_pool(self.dsn)
        pg_ctl = _resolve_pg_binary("pg_ctl")
        subprocess.run(  # noqa: S603
            [pg_ctl, "-D", str(self.data_dir), "-m", "immediate", "stop"],
            check=False,
            capture_output=True,
            text=True,
        )
        shutil.rmtree(self.data_dir, ignore_errors=True)

    def reset_tables(self) -> None:
        conn = open_connection(self.dsn)
        try:
            with conn.transaction():
                rows = conn.execute(
                    """
                    SELECT tablename FROM pg_tables
                    WHERE schemaname = 'public' AND tablename <> 'schema_migrations'
                    """
                ).fetchall()
                names = [str(r["tablename"]) for r in rows]
                if names:
                    quoted = ", ".join(f'"{name}"' for name in names)
                    conn.execute(f"TRUNCATE TABLE {quoted} RESTART IDENTITY CASCADE")
        finally:
            conn.close()


def start_ephemeral_postgres() -> EphemeralPostgres:
    initdb = _resolve_pg_binary("initdb")
    pg_ctl = _resolve_pg_binary("pg_ctl")
    createdb = _resolve_pg_binary("createdb")

    work_dir = REPO_ROOT / "work"
    work_dir.mkdir(parents=True, exist_ok=True)
    data_dir = work_dir / f"pg_test_{os.getpid()}"
    if data_dir.exists():
        shutil.rmtree(data_dir)

    port = _free_loopback_port()
    subprocess.run(  # noqa: S603
        [
            initdb,
            "-D",
            str(data_dir),
            "-A",
            "trust",
            "-U",
            "postgres",
            "--encoding=UTF8",
            "--no-locale",
        ],
        check=True,
        capture_output=True,
        text=True,
    )

    log_file = data_dir / "postgres.log"
    pg_opts = f"-h 127.0.0.1 -p {port} -c unix_socket_directories="
    subprocess.run(  # noqa: S603
        [pg_ctl, "-D", str(data_dir), "-l", str(log_file), "-o", pg_opts, "start"],
        check=True,
        capture_output=True,
        text=True,
    )

    subprocess.run(  # noqa: S603
        [createdb, "-h", "127.0.0.1", "-p", str(port), "-U", "postgres", "tavi_test"],
        check=True,
        capture_output=True,
        text=True,
    )

    dsn = f"postgresql://postgres@127.0.0.1:{port}/tavi_test"
    apply_migrations(dsn)
    return EphemeralPostgres(data_dir=data_dir, port=port, dsn=dsn)
