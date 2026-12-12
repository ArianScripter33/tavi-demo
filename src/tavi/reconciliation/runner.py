from __future__ import annotations

import asyncio
import logging
from contextlib import suppress

from tavi.reconciliation.worker import ReconciliationWorker

_log = logging.getLogger(__name__)


async def run_inbox(worker: ReconciliationWorker, stopping: asyncio.Event) -> None:
    while not stopping.is_set():
        try:
            if await asyncio.to_thread(worker.process_pending_inbox, batch_size=1):
                continue
        except Exception as exc:
            _log.warning("Pey reconciliation iteration failed (%s)", type(exc).__name__)
        with suppress(TimeoutError):
            await asyncio.wait_for(stopping.wait(), timeout=1)
