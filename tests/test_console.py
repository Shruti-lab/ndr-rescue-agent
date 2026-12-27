"""Ops console (M5): auth, list filters, conversation view, takeover/hand-back, ops messages, metrics."""

from __future__ import annotations

from datetime import date

import httpx

from ndr_rescue_agent.config import Settings
from ndr_rescue_agent.main import create_app
from ndr_rescue_agent.orchestrator import Orchestrator
from ndr_rescue_agent.store import Store

from fakes import BASE, FakeTms, make_ndr

MON = date(2026, 12, 21)
TOKEN = "console-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def build(token: str | None = TOKEN):
    tms = FakeTms(MON)
    store = Store(":memory:")
    orch = Orchestrator(store, tms.factory(), default_api_key="tms_testkey", today_fn=lambda: MON)
    settings = Settings(_env_file=None, tms_base_url=BASE, console_token=token)
    app = create_app(settings=settings, orchestrator=orch)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=AUTH)
    return client, tms, store, orch


async def test_every_api_route_requires_the_token():
    client, _, _, orch = build()
    conv, _ = await orch.start_conversation(make_ndr(1, "CUSTOMER_NOT_REACHABLE"))
    paths = [("GET", "/api/console/conversations"), ("GET", "/api/console/metrics"), ("GET", "/api/console/filters"),
             ("GET", f"/api/console/conversations/{conv}"), ("POST", f"/api/console/conversations/{conv}/takeover"),
             ("POST", f"/api/console/conversations/{conv}/messages")]
    for method, path in paths:
        for headers in ({}, {"Authorization": "Bearer wrong-token-000000000000000000"}, {"Authorization": "Basic abc"}):
            r = await client.request(method, path, headers={"Authorization": ""} if not headers else headers, json={"text": "hi"})
            assert r.status_code == 401 and r.json() == {"detail": "Unauthorized"}, (method, path)


async def test_console_is_not_mounted_without_a_token():
    client, _, _, _ = build(token=None)
    assert (await client.get("/api/console/metrics")).status_code == 404
    assert (await client.get("/console/")).status_code == 404


async def test_static_ui_is_served_with_a_strict_csp():
    client, _, _, _ = build()
    r = await client.get("/console/", headers={})
    assert r.status_code == 200 and "Ops console" in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "'unsafe-inline'" not in csp
    assert r.headers["x-content-type-options"] == "nosniff"
    assert (await client.get("/console/console.js", headers={})).status_code == 200


async def test_list_filters_and_never_expose_a_phone_number():
    client, _, store, orch = build()
    a, _ = await orch.start_conversation(make_ndr(1, "CUSTOMER_NOT_REACHABLE", brand="Wakefit"))
    b, _ = await orch.start_conversation(make_ndr(2, "ADDRESS_ISSUE", remark="Pincode mismatch", brand="Bombay Shirt"))
    await orch.handle_message(b, "Flat 5, MG Road, pincode 000000")
    rows = (await client.get("/api/console/conversations")).json()["data"]
    assert {r["awb"] for r in rows} == {"DLVT00001", "DLVT00002"}
    assert "phone" not in str(rows).lower()

    async def q(qs: str) -> set[str]:
        return {r["awb"] for r in (await client.get(f"/api/console/conversations?{qs}")).json()["data"]}

    assert await q("brand=Wakefit") == {"DLVT00001"}
    assert await q("reason_code=ADDRESS_ISSUE") == {"DLVT00002"}
    assert await q("state=OPENED") == {"DLVT00001"}
    assert await q("awb=DLVT0000") == {"DLVT00001", "DLVT00002"}
    assert await q("awb=%25") == set()                       # LIKE wildcards are not interpreted
    assert await q("brand=Nope") == set()
    assert (await client.get("/api/console/filters")).json() == {"brands": ["Bombay Shirt", "Wakefit"]}
    assert (await client.get("/api/console/conversations?limit=9999")).status_code == 422


async def test_conversation_view_has_messages_timeline_and_pending_writes():
    client, tms, store, orch = build()
    ndr = make_ndr(3, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    await orch.handle_message(conv, "kal subah")
    tms.fail_next = 10_000
    await orch.handle_message(conv, "haan")
    d = (await client.get(f"/api/console/conversations/{conv}")).json()
    assert d["conversation"]["state"] == "WRITING" and d["conversation"]["needs_attention"] == 1
    assert [m["sender"] for m in d["messages"]][:2] == ["bot", "customer"]
    assert "TMS_WRITE_PENDING" in [e["event"] for e in d["timeline"]]
    assert [w["action"] for w in d["pending_writes"]] == ["reattempt"]
    assert d["shipment"]["customer_first_name"] == "Kavya" and "phone" not in str(d).lower()
    after = (await client.get(f"/api/console/conversations/{conv}?after_message={d['messages'][-1]['id']}")).json()
    assert after["messages"] == []


async def test_bad_or_unknown_ids_are_rejected():
    client, _, _, _ = build()
    assert (await client.get("/api/console/conversations/conv_0000000000000000")).status_code == 404
    assert (await client.get("/api/console/conversations/not-an-id")).status_code == 422
    assert (await client.post("/api/console/conversations/conv_0000000000000000/takeover")).status_code == 404


async def test_takeover_silences_the_bot_ops_can_reply_and_release_resumes():
    client, tms, store, orch = build()
    ndr = make_ndr(4, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    url = f"/api/console/conversations/{conv}"

    assert (await client.post(f"{url}/messages", json={"text": "hello"})).status_code == 409    # not taken over yet
    assert (await client.post(f"{url}/takeover")).json() == {"ok": True, "changed": True}
    assert (await client.post(f"{url}/takeover")).json() == {"ok": True, "changed": False}      # idempotent

    assert await orch.handle_message(conv, "kal subah") == []                                  # bot silent
    assert tms.write_calls == []
    assert (await client.post(f"{url}/messages", json={"text": "We can deliver tomorrow morning."})).status_code == 200
    msgs = (await client.get(url)).json()["messages"]
    assert [m["sender"] for m in msgs] == ["bot", "customer", "ops"]

    assert (await client.post(f"{url}/release")).json()["changed"] is True
    assert (await client.post(f"{url}/release")).json()["changed"] is False
    replies = await orch.handle_message(conv, "kal subah")
    assert replies                                                                              # bot is back
    events = [e["event"] for e in store.get_timeline(ndr["awb"])]
    assert "HUMAN_TAKEOVER" in events and "OPS_MESSAGE_SENT" in events and "HUMAN_RELEASED" in events


async def test_ops_messages_cannot_promise_refunds_and_are_validated():
    client, _, store, orch = build()
    ndr = make_ndr(5, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    url = f"/api/console/conversations/{conv}"
    await client.post(f"{url}/takeover")
    for text in ["We will give you a full refund", "10% off if you accept today", "छूट मिलेगी"]:
        r = await client.post(f"{url}/messages", json={"text": text})
        assert r.status_code == 422, text
    assert [m["sender"] for m in store.get_messages(conv)] == ["bot"]
    assert "OPS_MESSAGE_BLOCKED" in [e["event"] for e in store.get_timeline(ndr["awb"])]
    assert (await client.post(f"{url}/messages", json={"text": ""})).status_code == 422
    assert (await client.post(f"{url}/messages", json={"text": "x" * 1001})).status_code == 422


async def test_ops_cannot_message_an_opted_out_customer():
    client, _, store, orch = build()
    ndr = make_ndr(6, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    await orch.handle_message(conv, "STOP")
    url = f"/api/console/conversations/{conv}"
    await client.post(f"{url}/takeover")
    r = await client.post(f"{url}/messages", json={"text": "Please reply"})
    assert r.status_code == 409 and "opted out" in r.json()["detail"]
    assert all(m["sender"] != "ops" for m in store.get_messages(conv))


async def test_release_of_a_handed_off_conversation_resumes_collecting_and_clears_the_flag():
    client, _, store, orch = build()
    ndr = make_ndr(7, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    await orch.send_reminder(conv)
    await orch.handoff_unresponsive(conv)
    url = f"/api/console/conversations/{conv}"
    assert store.get_conversation(conv)["needs_attention"] == 1
    await client.post(f"{url}/takeover")
    await client.post(f"{url}/release")
    c = store.get_conversation(conv)
    assert c["state"] == "COLLECTING" and c["mode"] == "bot" and c["needs_attention"] == 0


async def test_clear_attention_and_attention_filter():
    client, _, store, orch = build()
    conv, _ = await orch.start_conversation(make_ndr(8, "CUSTOMER_NOT_REACHABLE"))
    store.update_conversation(conv, needs_attention=1)
    flagged = (await client.get("/api/console/conversations?needs_attention=true")).json()["data"]
    assert [r["id"] for r in flagged] == [conv]
    assert (await client.post(f"/api/console/conversations/{conv}/clear-attention")).status_code == 200
    assert (await client.get("/api/console/conversations?needs_attention=true")).json()["data"] == []


async def test_metrics_endpoint_reports_contacted_resolved_and_rescued():
    client, _, _, orch = build()
    a, _ = await orch.start_conversation(make_ndr(9, "CUSTOMER_NOT_REACHABLE"))
    await orch.start_conversation(make_ndr(10, "CUSTOMER_NOT_REACHABLE"))
    await orch.handle_message(a, "kal subah")
    await orch.handle_message(a, "haan")
    m = (await client.get("/api/console/metrics")).json()
    assert (m["contacted"], m["resolved"], m["rescued"], m["rescued_pct"]) == (2, 1, 1, 50.0)
    assert m["median_minutes_to_resolve"] is not None
    assert (await client.get("/api/console/metrics?brand=Nobody")).json()["contacted"] == 0
