from __future__ import annotations

import asyncio
import logging

from tavi.whatsapp.service import WhatsAppChannelService

_log = logging.getLogger(__name__)

DEFAULT_WHATSAPP_WORKER_CONCURRENCY = 4
MAX_WHATSAPP_WORKER_CONCURRENCY = 8


async def _wait_for_wakeup_or_stop(
    stopping: asyncio.Event,
    wakeup: asyncio.Event | None,
    timeout: float,
) -> None:
    wait_tasks: list[asyncio.Task[bool]] = [asyncio.create_task(stopping.wait())]
    if wakeup is not None:
        wait_tasks.append(asyncio.create_task(wakeup.wait()))
    try:
        _done, pending = await asyncio.wait(
            wait_tasks,
            timeout=timeout,
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
    except asyncio.CancelledError:
        for task in wait_tasks:
            task.cancel()
        await asyncio.gather(*wait_tasks, return_exceptions=True)
        raise


async def _worker_loop(
    service: WhatsAppChannelService,
    stopping: asyncio.Event,
    *,
    wakeup: asyncio.Event | None,
    poll_interval_seconds: float,
    lease_seconds: int,
) -> None:
    while not stopping.is_set():
        if wakeup is not None:
            wakeup.clear()
        try:
            did_work = await asyncio.to_thread(
                service.process_one_inbox_job,
                lease_seconds=lease_seconds,
            )
            if did_work:
                if wakeup is not None:
                    wakeup.set()
                continue
        except Exception as exc:
            _log.warning("WhatsApp inbox worker iteration failed (%s)", type(exc).__name__)
        if stopping.is_set():
            break
        await _wait_for_wakeup_or_stop(stopping, wakeup, poll_interval_seconds)


async def run_whatsapp_inbox(
    service: WhatsAppChannelService,
    stopping: asyncio.Event,
    *,
    wakeup: asyncio.Event | None = None,
    max_concurrency: int = DEFAULT_WHATSAPP_WORKER_CONCURRENCY,
    poll_interval_seconds: float = 0.5,
    lease_seconds: int = 120,
) -> None:
    """Run a bounded pool of async worker loops draining whatsapp_webhook_inbox."""
    bounded = max(1, min(MAX_WHATSAPP_WORKER_CONCURRENCY, max_concurrency))
    async with asyncio.TaskGroup() as group:
        for _ in range(bounded):
            group.create_task(
                _worker_loop(
                    service,
                    stopping,
                    wakeup=wakeup,
                    poll_interval_seconds=poll_interval_seconds,
                    lease_seconds=lease_seconds,
                )
            )
