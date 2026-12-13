from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress

from tavi.reconciliation.worker import ReconciliationWorker

_log = logging.getLogger(__name__)


async def run_inbox(
    worker: ReconciliationWorker,
    stopping: asyncio.Event,
    *,
    fallback_poll_interval_seconds: float = 10.0,
) -> None:
    last_fallback_poll = time.monotonic()
    while not stopping.is_set():
        try:
            if await asyncio.to_thread(worker.process_pending_inbox, batch_size=1):
                continue
        except Exception as exc:
            _log.warning("Pey reconciliation iteration failed (%s)", type(exc).__name__)
        now = time.monotonic()
        if fallback_poll_interval_seconds > 0 and (
            now - last_fallback_poll >= fallback_poll_interval_seconds
        ):
            last_fallback_poll = now
            try:
                await asyncio.to_thread(worker.reconcile_open_attempts)
            except Exception as exc:
                _log.warning("Pey fallback poll iteration failed (%s)", type(exc).__name__)
        with suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=1)
