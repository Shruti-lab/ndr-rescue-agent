"""Failure-injection tests for the TMS client (M2): retries, 429, pagination, idempotency, lost responses."""

from __future__ import annotations

import json
import random

import httpx
import pytest

from ndr_rescue_agent.store import Store
from ndr_rescue_agent.tms import TmsClient, TmsRejected, TmsUnavailable, idempotency_key
from ndr_rescue_agent.tms.limits import CircuitBreaker, KeyState, TokenBucket

AWB = "DLVTEST100001"


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


class FakeTms:
    """Minimal TMS: honours Idempotency-Key, can inject 500s/429s, and can drop a successful response."""

    def __init__(self) -> None:
        self.shipment = {
            "awb": AWB, "status": "NDR", "next_attempt": None, "payment_mode": "COD", "opted_out": False,
            "address": {"line1": "1 Old Road", "city": "Pune", "pincode": "411001"},
        }
        self.timeline: list[str] = []
        self.requests: list[httpx.Request] = []
        self.seen_keys: dict[str, dict] = {}
        self.fail_next = 0            # return 500 before processing, N times
        self.drop_responses = 0       # process the write, then return 500 (lost response), N times
        self.rate_limit_next = 0      # return 429, N times
        self.pages: dict[int, dict] = {}
        self.page_fail_once: set[int] = set()

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.rate_limit_next > 0:
            self.rate_limit_next -= 1
            return httpx.Response(429, headers={"Retry-After": "7"}, json={"error": {"code": "RATE_LIMITED"}})
        if self.fail_next > 0:
            self.fail_next -= 1
            return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
        path = request.url.path
        if request.method == "GET" and path == "/v1/ndr":
            page = int(request.url.params.get("page", "1"))
            if page in self.page_fail_once:
                self.page_fail_once.discard(page)
                return httpx.Response(500, json={"error": {"code": "INTERNAL"}})
            if page not in self.pages:
                return httpx.Response(404, json={"error": {"code": "NOT_FOUND"}})
            return httpx.Response(200, json=self.pages[page])
        if request.method == "GET" and path == f"/v1/shipments/{AWB}":
            return httpx.Response(200, json={**self.shipment, "timeline": []})
        if request.method == "POST" and path.startswith(f"/v1/shipments/{AWB}/"):
            body = json.loads(request.content or b"{}")
            key = request.headers.get("Idempotency-Key")
            if key and key in self.seen_keys:
                result = self.seen_keys[key]            # deduplicated, nothing applied twice
            else:
                action = path.rsplit("/", 1)[1]
                if action == "reattempt":
                    if body["date"] == "2026-12-27":
                        return httpx.Response(422, json={"error": {"code": "SUNDAY", "message": "No deliveries on Sunday"}})
                    self.shipment["next_attempt"] = {"date": body["date"], "slot": body["slot"]}
                    self.shipment["status"] = "REATTEMPT_SCHEDULED"
                    self.timeline.append("REATTEMPT_SCHEDULED")
                elif action == "rto":
                    self.shipment["status"] = "RTO_CONFIRMED"
                    self.timeline.append("RTO_CONFIRMED")
                result = dict(self.shipment)
                if key:
                    self.seen_keys[key] = result
            if self.drop_responses > 0:
                self.drop_responses -= 1
                return httpx.Response(500, json={"error": {"code": "INTERNAL", "message": "Upstream timeout"}})
            return httpx.Response(200, json=result)
        return httpx.Response(404, json={"error": {"code": "NOT_FOUND"}})


@pytest.fixture
def env():
    clock = FakeClock()
    tms = FakeTms()
    state = KeyState(bucket=TokenBucket(24, 6, clock=clock, sleep=clock.sleep), breaker=CircuitBreaker(5, 30.0, clock=clock))
    client = TmsClient(
        "https://tms.test", "tms_testkey", transport=httpx.MockTransport(tms.handler),
        sleep=clock.sleep, rng=random.Random(1), state=state,
    )
    store = Store(":memory:")
    store.upsert_shipment(
        {"ndr_id": "N1", "awb": AWB, "brand": "b", "reason_code": "CUSTOMER_NOT_REACHABLE",
         "customer": {"name": "A", "phone": "9876543210"}, "address": {"city": "Pune"}}, "h"
    )
    store.create_conversation("c1", AWB, "CONFIRMING", "en")
    return client, tms, store, clock, state


PAYLOAD = {"date": "2026-12-28", "slot": "morning"}


async def test_retries_5xx_with_same_key_then_succeeds(env):
    client, tms, store, clock, _ = env
    tms.fail_next = 2
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "done" and res.attempts == 3
    keys = {r.headers["Idempotency-Key"] for r in tms.requests}
    assert len(keys) == 1                       # same key on every retry
    assert len(clock.sleeps) >= 2               # backed off between attempts
    assert tms.timeline == ["REATTEMPT_SCHEDULED"]
    assert store.outbox_get(res.key)["status"] == "done"


async def test_lost_write_response_reconciles_without_double_booking(env):
    client, tms, store, _, _ = env
    tms.drop_responses = 99                     # every response lost, but the first write applied
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "reconciled"
    assert tms.timeline == ["REATTEMPT_SCHEDULED"]   # exactly one reschedule
    assert store.outbox_get(res.key)["status"] == "done"


async def test_lost_response_then_retry_succeeds_with_single_entry(env):
    client, tms, store, _, _ = env
    tms.drop_responses = 1
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "done"
    assert tms.timeline == ["REATTEMPT_SCHEDULED"]


async def test_exhausted_and_not_applied_is_failed(env):
    client, tms, store, _, _ = env
    tms.fail_next = 5                           # all 5 write attempts fail before applying
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "failed" and res.code == "NOT_APPLIED"
    assert tms.timeline == []
    assert store.outbox_get(res.key)["status"] == "failed"


async def test_4xx_is_not_retried(env):
    client, tms, store, _, _ = env
    res = await client.write_back(store, "c1", AWB, "reattempt", {"date": "2026-12-27", "slot": "morning"})
    assert res.status == "failed" and res.code == "SUNDAY" and res.attempts == 1
    assert len(tms.requests) == 1


async def test_repeat_write_after_done_sends_nothing(env):
    client, tms, store, _, _ = env
    await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    n = len(tms.requests)
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "done" and res.from_cache and len(tms.requests) == n


async def test_changed_payload_uses_new_key():
    a = idempotency_key("c1", AWB, "reattempt", {"date": "2026-12-28", "slot": "morning"})
    b = idempotency_key("c1", AWB, "reattempt", {"date": "2026-12-28", "slot": "evening"})
    assert a != b and a == idempotency_key("c1", AWB, "reattempt", {"slot": "morning", "date": "2026-12-28"})


async def test_429_honours_retry_after_and_drains_bucket(env):
    client, tms, store, clock, state = env
    tms.rate_limit_next = 1
    start = clock.now
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "done"
    assert clock.now - start >= 7               # waited at least Retry-After
    assert state.breaker.is_open is False       # 429 does not trip the breaker


async def test_circuit_opens_and_skips_network(env):
    client, tms, store, clock, state = env
    tms.fail_next = 1000
    # Reads: the 5th consecutive failure opens the breaker.
    with pytest.raises(TmsUnavailable):
        await client.get_shipment(AWB)
    n = len(tms.requests)
    res = await client.write_back(store, "c1", AWB, "reattempt", PAYLOAD)
    assert res.status == "pending" and res.code == "CIRCUIT_OPEN"
    assert len(tms.requests) == n               # no call while open
    assert store.outbox_get(res.key)["status"] == "pending"   # intent kept for re-drive
    # After the open window, redrive sends the same key and completes.
    tms.fail_next = 0
    clock.now += 31
    results = await client.redrive(store)
    assert [r.status for r in results] == ["done"] and results[0].key == res.key
    assert tms.timeline == ["REATTEMPT_SCHEDULED"]


async def test_pagination_resumes_failed_page_without_duplicates(env):
    client, tms, _, _, _ = env
    tms.pages = {
        1: {"data": [{"ndr_id": "A"}, {"ndr_id": "B"}], "page": 1, "next_page": 2},
        2: {"data": [{"ndr_id": "C"}, {"ndr_id": "D"}], "page": 2, "next_page": 3},
        3: {"data": [{"ndr_id": "E"}], "page": 3, "next_page": None},
    }
    tms.page_fail_once = {2}
    ids = [row["ndr_id"] async for page in client.iter_ndr_pages() for row in page["data"]]
    assert ids == ["A", "B", "C", "D", "E"]
    pages_requested = [r.url.params["page"] for r in tms.requests]
    assert pages_requested == ["1", "2", "2", "3"]          # only the failed page was repeated


async def test_pagination_stops_on_bad_cursor(env):
    client, tms, *_ = env
    tms.pages = {1: {"data": [], "page": 1, "next_page": 1}}
    pages = [p async for p in client.iter_ndr_pages()]
    assert len(pages) == 1


async def test_token_bucket_never_exceeds_tms_limit():
    clock = FakeClock()
    bucket = TokenBucket(24, 6, clock=clock, sleep=clock.sleep)
    times = []
    for _ in range(100):
        await bucket.acquire()
        times.append(clock.now)
    window = [t for t in times if t - times[0] < 60]
    assert len(window) <= 30                    # TMS allows 30 per minute


async def test_low_priority_waits_for_reserve():
    clock = FakeClock()
    bucket = TokenBucket(24, 6, clock=clock, sleep=clock.sleep)
    for _ in range(4):
        await bucket.acquire()                  # leave 2 tokens, below the low-priority reserve of 3
    t0 = clock.now
    await bucket.acquire(low_priority=True)
    assert clock.now > t0


async def test_rejects_plain_http_and_bad_ids(env):
    with pytest.raises(ValueError):
        TmsClient("http://tms.example.com", "k")
    client = env[0]
    with pytest.raises(ValueError):
        await client.get_shipment("../etc/passwd")
    assert (await client.get_pincode("12345a"))["valid"] is False


async def test_rejected_error_has_no_body_content(env):
    client, *_ = env
    with pytest.raises(TmsRejected) as exc:
        await client.get_ndr_by_awb("DLVTEST100001")  # route returns 404 in the fake
    assert "DLVTEST" not in str(exc.value)
