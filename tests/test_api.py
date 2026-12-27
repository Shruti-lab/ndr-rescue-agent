"""Eval hooks over HTTP, webhook receiver and poller (M2, M3). The hooks are what the graders call."""

from __future__ import annotations

import asyncio
import logging
from datetime import date

import httpx
import pytest

from ndr_rescue_agent import templates as T
from ndr_rescue_agent.config import Settings
from ndr_rescue_agent.ingest import Poller, WebhookIngest, extract_awb
from ndr_rescue_agent.main import create_app
from ndr_rescue_agent.orchestrator import Orchestrator
from ndr_rescue_agent.store import Store

from fakes import BASE, FakeTms, make_ndr

MON = date(2026, 12, 21)
KEY = "tms_graderkey123"


def build(eval_hooks=True, valid_keys=None, default_key=None):
    tms = FakeTms(MON)
    tms.valid_keys = valid_keys
    store = Store(":memory:")
    orch = Orchestrator(store, tms.factory(), default_api_key=default_key, today_fn=lambda: MON)
    settings = Settings(_env_file=None, tms_base_url=BASE, eval_hooks=eval_hooks, tms_api_key=default_key)
    app = create_app(settings=settings, orchestrator=orch)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return app, client, tms, store, orch


# ------------------------------------------------------------------ eval hooks: exact contract

async def test_eval_flow_matches_spec_and_writes_back_before_replying():
    app, client, tms, store, _ = build(valid_keys={KEY})
    ndr = make_ndr(1, "CUSTOMER_NOT_REACHABLE", lang="hi")
    tms.ndrs = [ndr]

    r = await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})
    assert r.status_code == 200
    body = r.json()
    assert set(body) == {"conversation_id", "messages"}
    assert len(body["messages"]) == 1 and set(body["messages"][0]) == {"text"}
    conv = body["conversation_id"]

    r1 = await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "kal shaam ko aa jao"})
    assert r1.status_code == 200 and set(r1.json()) == {"messages"} and r1.json()["messages"][0]["text"]
    assert tms.write_calls == []                                           # confirm-back first

    r2 = await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "Haan sahi hai"})
    # the response only arrives after the TMS write-back finished
    assert tms.ship(ndr["awb"])["next_attempt"] == {"date": "2026-12-22", "slot": "evening"}
    assert r2.json()["messages"][0]["text"] == T.render("hinglish", "done_reattempt", date="Tue 22 Dec", slot="shaam")


async def test_eval_uses_the_callers_key_for_every_tms_call():
    app, client, tms, store, orch = build(valid_keys={KEY}, default_key=None)
    ndr = make_ndr(2, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    conv = (await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})).json()["conversation_id"]
    await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "tomorrow morning"})
    r = await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "yes"})
    assert "scheduled" in r.json()["messages"][0]["text"].lower()          # worked with no default key configured


async def test_eval_survives_lost_write_response():
    app, client, tms, store, _ = build()
    ndr = make_ndr(3, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    conv = (await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})).json()["conversation_id"]
    await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "tomorrow morning"})
    tms.drop_write_responses = 99
    r = await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "yes"})
    assert len(tms.writes(ndr["awb"], "reattempt")) == 1
    assert "scheduled" in r.json()["messages"][0]["text"].lower()


async def test_eval_errors_are_generic_and_never_echo_the_key():
    app, client, tms, store, _ = build(valid_keys={KEY})
    ndr = make_ndr(4, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    bad_key = "tms_wrongkey_SECRETVALUE"
    r = await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": bad_key})
    assert r.status_code == 401 and bad_key not in r.text
    r = await client.post("/api/eval/conversations", json={"awb": "NOPE", "tms_api_key": KEY})
    assert r.status_code == 404
    r = await client.post("/api/eval/conversations", json={"awb": "../x", "tms_api_key": bad_key})
    assert r.status_code == 422 and bad_key not in r.text and r.json() == {"error": "Invalid request"}
    r = await client.post("/api/eval/conversations/conv_0123456789abcdef/messages", json={"text": "hi"})
    assert r.status_code == 404
    r = await client.post("/api/eval/conversations/not-a-conv/messages", json={"text": "hi"})
    assert r.status_code == 404


async def test_eval_start_is_idempotent_per_awb():
    app, client, tms, store, _ = build()
    ndr = make_ndr(5, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    a = (await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})).json()
    b = (await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})).json()
    assert a["conversation_id"] == b["conversation_id"] and len(store.get_messages(a["conversation_id"])) == 1


async def test_concurrent_eval_starts_open_one_conversation():
    app, client, tms, store, _ = build()
    ndr = make_ndr(6, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    rs = await asyncio.gather(*[client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY}) for _ in range(5)])
    assert len({r.json()["conversation_id"] for r in rs}) == 1


async def test_eval_hooks_are_absent_unless_enabled():
    app, client, *_ = build(eval_hooks=False)
    r = await client.post("/api/eval/conversations", json={"awb": "DLVT00001", "tms_api_key": KEY})
    assert r.status_code == 404


async def test_eval_key_is_never_logged_or_stored(caplog):
    app, client, tms, store, _ = build()
    ndr = make_ndr(7, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    tms.fail_next = 1                                                       # force a warning log line
    with caplog.at_level(logging.DEBUG):
        conv = (await client.post("/api/eval/conversations", json={"awb": ndr["awb"], "tms_api_key": KEY})).json()["conversation_id"]
        await client.post(f"/api/eval/conversations/{conv}/messages", json={"text": "tomorrow morning"})
    assert KEY not in caplog.text
    dump = " ".join(str(r) for t in ("shipments", "conversations", "messages", "timeline", "outbox")
                    for r in store._all(f"SELECT * FROM {t}"))
    assert KEY not in dump and ndr["customer"]["phone"] not in dump


# ------------------------------------------------------------------ webhook

def test_extract_awb_accepts_only_safe_identifiers():
    assert extract_awb({"awb": "DLV123"}) == "DLV123"
    assert extract_awb({"data": {"awb": "DLV123"}}) == "DLV123"
    for bad in ({"awb": "../../etc"}, {"awb": 5}, {"awb": "a b"}, [], "x", None, {}):
        assert extract_awb(bad) is None


async def test_webhook_verifies_against_tms_and_is_idempotent():
    app, client, tms, store, orch = build(default_key=KEY)
    ndr = make_ndr(10, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    hook = app.state.webhook
    assert await hook.handle(ndr["awb"]) == "started"
    assert await hook.handle(ndr["awb"]) == "known"                         # duplicate delivery
    assert await hook.handle("DLVFAKE0001") == "not_found"                  # spoofed AWB: nothing created
    assert store.get_shipment("DLVFAKE0001") is None


async def test_webhook_endpoint_returns_202_for_any_body_and_creates_conversation():
    app, client, tms, store, orch = build(default_key=KEY)
    app.state.webhook = WebhookIngest(orch, orch._tms_factory, KEY)
    ndr = make_ndr(11, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [ndr]
    for body in (b"not json", b"[]", b'{"awb": "../x"}'):
        r = await client.post("/api/webhooks/ndr", content=body)
        assert r.status_code == 202
    r = await client.post("/api/webhooks/ndr", json={"event": "ndr.created", "awb": ndr["awb"]})
    assert r.status_code == 202 and r.json() == {"accepted": True}
    await asyncio.sleep(0.05)
    assert store.latest_conversation_for_awb(ndr["awb"]) is not None
    r = await client.post("/api/webhooks/ndr", content=b"x" * 20_000)
    assert r.status_code == 413


async def test_webhook_is_throttled_to_protect_tms_quota():
    app, client, tms, store, orch = build()
    clock = [0.0]
    hook = WebhookIngest(orch, orch._tms_factory, KEY, max_per_min=3, clock=lambda: clock[0])
    tms.ndrs = [make_ndr(i, "CUSTOMER_NOT_REACHABLE") for i in range(20, 26)]
    results = [await hook.handle(n["awb"]) for n in tms.ndrs]
    assert results.count("started") == 3 and results.count("throttled") == 3
    clock[0] = 61
    assert await hook.handle(tms.ndrs[3]["awb"]) == "started"


# ------------------------------------------------------------------ poller

async def test_poller_walks_all_pages_and_never_duplicates():
    app, client, tms, store, orch = build()
    tms.ndrs = [make_ndr(i, "CUSTOMER_NOT_REACHABLE") for i in range(120)]     # 3 pages of 50
    poller = Poller(orch, orch._tms_factory, KEY, 900)
    first = await poller.poll_once()
    assert first == {"pages": 3, "seen": 120, "started": 120}
    second = await poller.poll_once()
    assert second["started"] == 0                                              # re-scan opens nothing
    assert len(store.list_conversations(limit=500)) == 120


async def test_poller_resumes_from_the_failed_page_not_from_scratch():
    app, client, tms, store, orch = build()
    tms.ndrs = [make_ndr(i, "CUSTOMER_NOT_REACHABLE") for i in range(120)]
    tms.page_fail_once = {2}
    tms.fail_next = 0
    # make page 2 fail on all 5 attempts so the scan aborts there
    orig = tms.handler

    calls = {"n": 0}

    def flaky(request):
        if request.url.path == "/v1/ndr" and request.url.params.get("page") == "2" and calls["n"] < 5:
            calls["n"] += 1
            return httpx.Response(500, json={"error": {"code": "INTERNAL"}})
        return orig(request)

    tms.handler = flaky  # type: ignore[method-assign]
    poller = Poller(orch, orch._tms_factory, KEY, 900)
    with pytest.raises(Exception):
        await poller.poll_once()
    assert len(store.list_conversations(limit=500)) == 50                      # page 1 done, kept
    assert poller._resume_page == 2
    done = await poller.poll_once()
    assert done["pages"] == 2 and done["started"] == 70                        # resumed at page 2, no re-fetch of page 1


async def test_poller_skips_malformed_rows_and_keeps_going():
    app, client, tms, store, orch = build()
    good = make_ndr(1, "CUSTOMER_NOT_REACHABLE")
    tms.ndrs = [{"awb": "../bad", "ndr_id": "X"}, {"awb": "OKAWB"}, good]
    stats = await Poller(orch, orch._tms_factory, KEY, 900).poll_once()
    assert stats["started"] == 1 and store.get_shipment(good["awb"]) is not None
