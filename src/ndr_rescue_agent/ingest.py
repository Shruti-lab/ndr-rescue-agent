"""NDR ingestion (M2/M3): the paginated poller is the source of truth; the webhook is only a trigger.

Karan: "the webhook drops events sometimes, so poll anyway". The webhook cannot be authenticated (the TMS
only takes a URL), so its payload is never trusted: it yields at most an AWB, and the NDR itself is
always read back from the TMS. Both paths converge on `Orchestrator.start_conversation`, which is
idempotent per AWB (upsert on ndr_id plus one conversation per AWB), so duplicates are harmless.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections import deque
from typing import Callable

from .orchestrator import Orchestrator, TmsFactory
from .tms import CircuitOpenError, TmsError

log = logging.getLogger(__name__)

_SAFE_AWB = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def extract_awb(payload: object) -> str | None:
    """Pull an AWB out of a webhook body of unknown shape. Returns None unless it is a safe identifier."""
    if not isinstance(payload, dict):
        return None
    candidates = [payload.get("awb")]
    for nested in ("data", "ndr", "payload"):
        inner = payload.get(nested)
        if isinstance(inner, dict):
            candidates.append(inner.get("awb"))
    for c in candidates:
        if isinstance(c, str) and _SAFE_AWB.match(c):
            return c
    return None


class Poller:
    """Walks the open-NDR feed page by page and opens a conversation for each NDR not yet seen."""

    def __init__(self, orch: Orchestrator, tms_factory: TmsFactory, api_key: str, interval_s: float) -> None:
        self._orch = orch
        self._factory = tms_factory
        self._key = api_key
        self._interval = interval_s
        self._resume_page = 1          # last good page: a failed scan resumes here instead of restarting

    async def poll_once(self) -> dict[str, int]:
        stats = {"pages": 0, "seen": 0, "started": 0}
        async with self._factory(self._key) as tms:
            async for page in tms.iter_ndr_pages(status="open", per_page=50, start_page=self._resume_page, low_priority=True):
                for ndr in page.get("data", []):
                    stats["seen"] += 1
                    if await self._start_if_new(ndr):
                        stats["started"] += 1
                stats["pages"] += 1
                self._resume_page = page.get("next_page") or 1     # advance only after the page is processed
        return stats

    async def _start_if_new(self, ndr: dict) -> bool:
        awb = ndr.get("awb")
        if not isinstance(awb, str) or not _SAFE_AWB.match(awb) or not ndr.get("ndr_id"):
            log.warning("skipping malformed ndr")
            return False
        store = self._orch.store
        if store.get_shipment(awb) and store.latest_conversation_for_awb(awb):
            return False                                           # already conversing: no work, no TMS call
        await self._orch.start_conversation(ndr, api_key=self._key)
        return True

    async def run_forever(self) -> None:
        while True:
            try:
                stats = await self.poll_once()
                log.info("poll complete", extra=stats)
            except asyncio.CancelledError:
                raise
            except (TmsError, CircuitOpenError) as exc:
                log.warning("poll failed, will resume", extra={"error": type(exc).__name__, "resume_page": self._resume_page})
            except Exception as exc:  # the loop must survive anything
                log.error("poll crashed", extra={"error": type(exc).__name__})
            await asyncio.sleep(self._interval)


class WebhookIngest:
    """Turns a webhook hint into a real conversation, with a cap so a spammer cannot burn TMS quota."""

    def __init__(
        self, orch: Orchestrator, tms_factory: TmsFactory, api_key: str | None,
        max_per_min: int = 30, clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._orch = orch
        self._factory = tms_factory
        self._key = api_key
        self._max = max_per_min
        self._clock = clock
        self._hits: deque[float] = deque()

    def _allow(self) -> bool:
        now = self._clock()
        while self._hits and now - self._hits[0] > 60:
            self._hits.popleft()
        if len(self._hits) >= self._max:
            return False
        self._hits.append(now)
        return True

    async def handle(self, awb: str) -> str:
        """Returns what happened: known | throttled | no_key | not_found | unavailable | started."""
        store = self._orch.store
        if store.get_shipment(awb) and store.latest_conversation_for_awb(awb):
            return "known"                                         # duplicate delivery: free
        if not self._key:
            return "no_key"
        if not self._allow():
            return "throttled"                                     # the poller will pick it up
        try:
            async with self._factory(self._key) as tms:
                ndr = await tms.get_ndr_by_awb(awb)
        except (TmsError, CircuitOpenError):
            return "unavailable"
        if ndr is None:
            return "not_found"                                     # the payload was not a real NDR
        await self._orch.start_conversation(ndr, api_key=self._key)
        return "started"
