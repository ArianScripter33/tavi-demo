from __future__ import annotations

from tavi.db.connection import pooled_connection
from tavi.db.migrations import apply_migrations
from tavi.runtime.demo_seed import seed_synthetic_demo


def ensure_synthetic_demo_seeded(dsn: str) -> bool:
    """Idempotently seed the synthetic bakery demo once per fresh database.

    Returns True when initial demo data was created, or False when obrador-A
    already exists (safe across container restarts and rolling deploys).
    """
    apply_migrations(dsn)
    with pooled_connection(dsn) as conn:
        existing = conn.execute(
            "SELECT 1 FROM shops WHERE id = %s",
            ("obrador-A",),
        ).fetchone()
    if existing is not None:
        return False
    seed_synthetic_demo(dsn)
    return True
