"""TMS client (M2): rate limiting, retries with backoff, pagination, idempotent verified write-backs."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import re
from dataclasses import dataclass
from typing import Any, AsyncIterator, Awaitable, Callable
from urllib.parse import quote, urlparse

import httpx

from ..store import Store
from .limits import CircuitOpenError, KeyState, Sleep, get_key_state

log = logging.getLogger(__name__)

MAX_ATTEMPTS = 5
REQUEST_TIMEOUT = 10.0
MAX_PAGES = 1000
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_PINCODE = re.compile(r"^\d{1,10}$")
_LOCAL_HOSTS = {"127.0.0.1", "localhost"}

# action -> (path suffix, body builder)
_ACTIONS: dict[str, tuple[str, Callable[[dict], dict]]] = {
    "reattempt": ("reattempt", lambda p: {k: p[k] for k in ("date", "slot", "note") if p.get(k) is not None}),
    "address": ("address", lambda p: {k: p[k] for k in ("line1", "landmark", "city", "pincode") if p.get(k) is not None}),
    "payment_mode": ("payment-mode", lambda p: {"mode": p.get("mode", "prepaid")}),
    "rto": ("rto", lambda p: {"reason": p.get("reason", "customer request")}),
    "opt_out": ("opt-out", lambda p: {}),
}


class TmsError(Exception):
    """Base class. Messages never contain request bodies (they may hold addresses)."""


class TmsRejected(TmsError):
    """A non-retryable 4xx. The business rule was violated; retrying cannot help."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(f"{status} {code}")
        self.status, self.code, self.message = status, code, message


class TmsUnavailable(TmsError):
    """Retries exhausted on 5xx, 429, timeouts or unreadable responses."""


@dataclass
class WriteResult:
    """status: done | reconciled | pending | failed.

    done/reconciled: applied in the TMS. pending: outcome unknown (breaker open or verify read failed);
    safe to re-drive with the same key. failed: rejected, or verified as not applied.
    """

    status: str
    key: str
    response: dict | None = None
    code: str | None = None
    attempts: int = 0
    from_cache: bool = False

    @property
    def applied(self) -> bool:
        return self.status in {"done", "reconciled"}


def idempotency_key(conversation_id: str, awb: str, action: str, payload: dict) -> str:
    """Deterministic key: same intent gives the same key, a changed payload gives a new one."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(f"{conversation_id}|{awb}|{action}|{canonical}".encode()).hexdigest()[:32]


def matches_intent(action: str, payload: dict, shipment: dict) -> bool:
    """True if a shipment read-back shows the intended write already applied."""
    if action == "reattempt":
        nxt = shipment.get("next_attempt") or {}
        return nxt.get("date") == payload.get("date") and nxt.get("slot") == payload.get("slot")
    if action == "address":
        addr = shipment.get("address") or {}
        return (
            addr.get("line1") == payload.get("line1")
            and addr.get("pincode") == payload.get("pincode")
            and (addr.get("landmark") or None) == (payload.get("landmark") or None)
        )
    if action == "payment_mode":
        return str(shipment.get("payment_mode", "")).startswith("PREPAID")
    if action == "rto":
        return shipment.get("status") == "RTO_CONFIRMED"
    if action == "opt_out":
        return bool(shipment.get("opted_out"))
    return False


def _check_base_url(url: str) -> str:
    parsed = urlparse(url)
    if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in _LOCAL_HOSTS):
        raise ValueError("TMS base URL must use https")
    return url.rstrip("/")


class TmsClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        rate_per_min: int = 24,
        burst: int | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Sleep = asyncio.sleep,
        rng: random.Random | None = None,
        max_attempts: int = MAX_ATTEMPTS,
        state: KeyState | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("TMS API key required")
        self._base = _check_base_url(base_url)
        self._key = api_key
        self._state = state or get_key_state(api_key, rate_per_min, burst)
        self._sleep = sleep
        self._rng = rng or random.Random()
        self._max_attempts = max_attempts
        self._http = httpx.AsyncClient(transport=transport, timeout=REQUEST_TIMEOUT)

    async def __aenter__(self) -> "TmsClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._http.aclose()

    # ---------------------------------------------------------------- core

    def _backoff(self, attempt: int) -> float:
        """Exponential backoff with full jitter, capped at 30s."""
        return self._rng.uniform(0, min(30.0, 0.5 * (2 ** attempt)))

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict | None = None,
        body: dict | None = None,
        idem_key: str | None = None,
        low_priority: bool = False,
        stats: dict | None = None,
        use_breaker: bool = True,
    ) -> dict:
        headers = {"Authorization": f"Bearer {self._key}"}
        if idem_key:
            headers["Idempotency-Key"] = idem_key
        url = f"{self._base}{path}"
        breaker, bucket = self._state.breaker, self._state.bucket

        for attempt in range(self._max_attempts):
            if use_breaker:
                breaker.check()
            await bucket.acquire(low_priority)
            if stats is not None:
                stats["attempts"] = stats.get("attempts", 0) + 1
            try:
                resp = await self._http.request(method, url, params=params, json=body, headers=headers)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                log.warning("tms transport error", extra={"path": path, "error": type(exc).__name__, "attempt": attempt + 1})
            else:
                if resp.status_code == 429:
                    bucket.penalize(_retry_after(resp))
                    log.warning("tms rate limited", extra={"path": path, "attempt": attempt + 1})
                    continue  # server is healthy, just busy: not a breaker failure, no extra backoff
                if resp.status_code >= 500:
                    log.warning("tms server error", extra={"path": path, "status": resp.status_code, "attempt": attempt + 1})
                elif resp.status_code >= 400:
                    breaker.record_success()
                    code, message = _error_fields(resp)
                    raise TmsRejected(resp.status_code, code, message)
                else:
                    try:
                        data = resp.json()
                    except ValueError:
                        log.warning("tms unreadable body", extra={"path": path, "attempt": attempt + 1})
                    else:
                        breaker.record_success()
                        return data
            breaker.record_failure()
            if attempt < self._max_attempts - 1:
                await self._sleep(self._backoff(attempt))
        raise TmsUnavailable(f"{method} {path.split('?')[0]} failed after {self._max_attempts} attempts")

    # --------------------------------------------------------------- reads

    async def get_ndr_page(self, page: int = 1, per_page: int = 50, status: str = "open", *, low_priority: bool = False) -> dict:
        return await self._request(
            "GET", "/v1/ndr", params={"status": status, "page": page, "per_page": per_page}, low_priority=low_priority
        )

    async def iter_ndr_pages(
        self, status: str = "open", per_page: int = 50, start_page: int = 1, low_priority: bool = True
    ) -> AsyncIterator[dict]:
        """Yield page payloads until next_page is null. A failed page is retried on its own, and the
        caller can resume from the last good page via start_page. Consumers upsert on ndr_id, so a
        re-read page or shifted window cannot create duplicates."""
        page, seen = start_page, 0
        while page is not None and seen < MAX_PAGES:
            payload = await self.get_ndr_page(page, per_page, status, low_priority=low_priority)
            yield payload
            seen += 1
            nxt = payload.get("next_page")
            if nxt is not None and nxt <= page:
                break  # defensive: never loop on a bad cursor
            page = nxt

    async def get_ndr_by_awb(self, awb: str) -> dict | None:
        _require_id(awb)
        payload = await self._request("GET", "/v1/ndr", params={"awb": awb})
        for row in payload.get("data", []):
            if row.get("awb") == awb:
                return row
        return None

    async def get_shipment(self, awb: str, *, use_breaker: bool = True) -> dict:
        _require_id(awb)
        return await self._request("GET", f"/v1/shipments/{quote(awb)}", use_breaker=use_breaker)

    async def get_pincode(self, pincode: str) -> dict:
        """Returns {"pincode","valid","serviceable"}. valid=False and serviceable=False need different replies."""
        if not _PINCODE.match(pincode or ""):
            return {"pincode": pincode, "valid": False, "serviceable": False}
        return await self._request("GET", f"/v1/pincodes/{pincode}")

    # -------------------------------------------------------------- writes

    async def _send_write(self, awb: str, action: str, payload: dict, key: str, stats: dict) -> dict:
        _require_id(awb)
        suffix, build = _ACTIONS[action]
        return await self._request("POST", f"/v1/shipments/{quote(awb)}/{suffix}", body=build(payload), idem_key=key, stats=stats)

    async def write_back(self, store: Store, conversation_id: str, awb: str, action: str, payload: dict) -> WriteResult:
        """Idempotent write: record intent, send with a stable key, reconcile if the response is lost.

        1. The outbox row is written before any network call, so a crash cannot lose the intent.
        2. Every retry reuses the same Idempotency-Key.
        3. If retries are exhausted, read the shipment back: if the intent is already applied, the write
           succeeded and only the response was lost.
        """
        if action not in _ACTIONS:
            raise ValueError(f"unknown action: {action}")
        key = idempotency_key(conversation_id, awb, action, payload)

        existing = store.outbox_get(key)
        if existing and existing["status"] == "done":
            return WriteResult("done", key, from_cache=True)
        if existing is None:
            store.outbox_insert(key, awb, action, payload, conversation_id)
        elif existing["status"] == "failed":
            store.outbox_update(key, status="pending")  # customer re-confirmed the same intent

        stats: dict[str, int] = {}
        try:
            response = await self._send_write(awb, action, payload, key, stats)
        except TmsRejected as exc:
            store.outbox_update(key, status="failed", add_attempts=stats.get("attempts", 0), last_error=f"{exc.status} {exc.code}")
            return WriteResult("failed", key, code=exc.code, attempts=stats.get("attempts", 0))
        except CircuitOpenError:
            store.outbox_update(key, add_attempts=stats.get("attempts", 0), last_error="circuit open")
            return WriteResult("pending", key, code="CIRCUIT_OPEN", attempts=stats.get("attempts", 0))
        except TmsUnavailable:
            store.outbox_update(key, add_attempts=stats.get("attempts", 0), last_error="retries exhausted")
            return await self._reconcile(store, awb, action, payload, key, stats.get("attempts", 0))

        store.outbox_update(key, status="done", add_attempts=stats.get("attempts", 0))
        return WriteResult("done", key, response=response, attempts=stats.get("attempts", 0))

    async def _reconcile(self, store: Store, awb: str, action: str, payload: dict, key: str, attempts: int) -> WriteResult:
        try:
            # The breaker may have just been opened by this very write's failures. Verification is a single
            # rate-limited read and must still run, otherwise a lost response could never be reconciled.
            shipment = await self.get_shipment(awb, use_breaker=False)
        except (TmsError, CircuitOpenError):
            return WriteResult("pending", key, code="UNVERIFIED", attempts=attempts)
        if matches_intent(action, payload, shipment):
            store.outbox_update(key, status="done", last_error="reconciled")
            log.info("write reconciled", extra={"awb": awb, "action": action})
            return WriteResult("reconciled", key, response=shipment, attempts=attempts)
        store.outbox_update(key, status="failed", last_error="not applied")
        return WriteResult("failed", key, code="NOT_APPLIED", attempts=attempts)

    async def redrive(self, store: Store) -> list[WriteResult]:
        """Re-send every pending outbox row with its original key (after a restart or breaker recovery)."""
        results = []
        for row in store.outbox_pending():
            results.append(await self.write_back(store, row["conversation_id"] or "", row["awb"], row["action"], row["payload"]))
        return results


def _require_id(value: str) -> None:
    if not _SAFE_ID.match(value or ""):
        raise ValueError("invalid identifier")


def _retry_after(resp: httpx.Response) -> float:
    try:
        return min(60.0, max(0.0, float(resp.headers.get("Retry-After", "2"))))
    except ValueError:
        return 2.0


def _error_fields(resp: httpx.Response) -> tuple[str, str]:
    try:
        err = resp.json().get("error", {})
        return str(err.get("code", "ERROR")), str(err.get("message", ""))[:200]
    except (ValueError, AttributeError):
        return "ERROR", ""
