from __future__ import annotations

from pathlib import Path

from tavi.db.connection import open_connection


def default_migrations_dir() -> Path:
    package_candidate = Path(__file__).resolve().parents[3] / "db"
    if package_candidate.is_dir():
        return package_candidate
    for fallback in (Path.cwd() / "db", Path("/app/db")):
        if fallback.is_dir():
            return fallback
    return package_candidate


def apply_migrations(dsn: str, migrations_dir: Path | None = None) -> list[str]:
    directory = migrations_dir or default_migrations_dir()
    applied: list[str] = []
    conn = open_connection(dsn)
    try:
        with conn.transaction():
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_migrations (
                    filename TEXT PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
                )
                """
            )
            existing = {
                str(row["filename"])
                for row in conn.execute("SELECT filename FROM schema_migrations").fetchall()
            }
            for sql_path in sorted(directory.glob("*.sql")):
                if sql_path.name in existing:
                    continue
                conn.execute(sql_path.read_text(encoding="utf-8"))
                conn.execute(
                    "INSERT INTO schema_migrations (filename) VALUES (%s)",
                    (sql_path.name,),
                )
                applied.append(sql_path.name)
    finally:
        conn.close()
    return applied
