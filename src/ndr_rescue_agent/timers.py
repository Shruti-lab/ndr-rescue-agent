"""Background timers (M3): the single reminder, the unresponsive handoff, outbox re-drive and retention purge.

One loop, one tick every `interval_s`. The tick is a plain coroutine so tests call it directly with a fake
clock. Every per-conversation step is isolated: one bad row never stops the others or the loop.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Callable

from .orchestrator import Orchestrator

log = logging.getLogger(__name__)

PURGE_EVERY = timedelta(hours=24)


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="milliseconds")   # same format as store.utcnow()


class TimerLoop:
    def __init__(
        self,
        orch: Orchestrator,
        *,
        reminder_after_min: int,
        handoff_after_min: int,
        interval_s: float = 30.0,
        clock: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
    ) -> None:
        self._orch = orch
        self._reminder = timedelta(minutes=reminder_after_min)
        self._handoff = timedelta(minutes=handoff_after_min)
        self._interval = interval_s
        self._clock = clock
        self._last_purge: datetime | None = None

    async def tick(self) -> dict[str, int]:
        now = self._clock()
        store = self._orch.store
        stats = {"reminders": 0, "handoffs": 0, "redriven": 0, "purged": 0}

        due = store.conversations_due(_iso(now), reminder_before=_iso(now - self._reminder), handoff_before=_iso(now - self._handoff))
        for row in due["reminder"]:
            if await self._safely(self._orch.send_reminder, row["id"]):
                stats["reminders"] += 1
        for row in due["handoff"]:
            if await self._safely(self._orch.handoff_unresponsive, row["id"]):
                stats["handoffs"] += 1

        try:
            stats["redriven"] = (await self._orch.redrive_outbox())["redriven"]
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("outbox redrive crashed", extra={"error": type(exc).__name__})

        if self._last_purge is None or now - self._last_purge >= PURGE_EVERY:
            try:
                stats["purged"] = sum(store.purge().values())
                self._last_purge = now
            except Exception as exc:
                log.error("purge failed", extra={"error": type(exc).__name__})
        return stats

    @staticmethod
    async def _safely(fn: Callable, conv_id: str) -> bool:
        try:
            return bool(await fn(conv_id))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.error("timer step failed", extra={"step": fn.__name__, "error": type(exc).__name__})
            return False

    async def run_forever(self) -> None:
        while True:
            try:
                stats = await self.tick()
                if any(stats.values()):
                    log.info("timers tick", extra=stats)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # the loop must survive anything
                log.error("timers tick crashed", extra={"error": type(exc).__name__})
            await asyncio.sleep(self._interval)
