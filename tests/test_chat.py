"""Customer web chat (the WhatsApp-style page) and the console's start-by-AWB route."""

from __future__ import annotations

from datetime import date

import httpx

from ndr_rescue_agent import templates as T
from ndr_rescue_agent.config import Settings
from ndr_rescue_agent.main import create_app
from ndr_rescue_agent.orchestrator import Orchestrator
from ndr_rescue_agent.store import Store

from fakes import BASE, FakeTms, make_ndr

MON = date(2026, 12, 21)
TOKEN = "console-token-0123456789abcdef"
TMS_KEY = "tms_serverkey123"


def build(tms_key: str | None = TMS_KEY):
    tms = FakeTms(MON)
    store = Store(":memory:")
    orch = Orchestrator(store, tms.factory(), default_api_key=tms_key, today_fn=lambda: MON)
    settings = Settings(_env_file=None, tms_base_url=BASE, console_token=TOKEN, tms_api_key=tms_key)
    app = create_app(settings=settings, orchestrator=orch)
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
    return client, tms, store, orch


async def test_chat_page_is_public_and_static_assets_are_served():
    client, _, _, _ = build()
    r = await client.get("/chat/")
    assert r.status_code == 200 and "Dellivery support chat" in r.text
    assert "script-src 'self'" in r.headers["content-security-policy"]
    assert (await client.get("/chat/chat.js")).status_code == 200


async def test_full_customer_flow_through_the_chat_api_writes_back_and_shows_in_history():
    client, tms, store, orch = build()
    ndr = make_ndr(1, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    url = f"/api/chat/{conv}/messages"

    first = (await client.get(url)).json()["messages"]
    assert [m["from"] for m in first] == ["agent"]                     # the opening message is already waiting

    r = await client.post(url, json={"text": "kal subah"})
    assert r.status_code == 200 and r.json()["messages"]
    assert tms.write_calls == []
    await client.post(url, json={"text": "haan"})
    assert tms.ship(ndr["awb"])["next_attempt"] == {"date": "2026-12-22", "slot": "morning"}

    msgs = (await client.get(url)).json()["messages"]
    assert [m["from"] for m in msgs] == ["agent", "customer", "agent", "customer", "agent"]
    assert msgs[-1]["text"] == T.render("hinglish", "done_reattempt", date="Tue 22 Dec", slot="subah")
    later = (await client.get(f"{url}?after={msgs[-2]['id']}")).json()["messages"]
    assert [m["id"] for m in later] == [msgs[-1]["id"]]                  # incremental polling


async def test_chat_exposes_only_text_direction_and_time():
    client, _, _, orch = build()
    conv, _ = await orch.start_conversation(make_ndr(2, "CUSTOMER_NOT_REACHABLE"))
    body = (await client.get(f"/api/chat/{conv}/messages")).json()
    assert set(body["messages"][0]) == {"id", "from", "text", "at"}
    assert "state" not in str(body) and "awb" not in str(body).lower() and TMS_KEY not in str(body)


async def test_ops_messages_appear_as_agent_and_stop_works_from_the_chat():
    client, _, store, orch = build()
    conv, _ = await orch.start_conversation(make_ndr(3, "CUSTOMER_NOT_REACHABLE"))
    await orch.takeover(conv)
    await orch.ops_message(conv, "Hi, this is Dellivery ops. How can we help?")
    msgs = (await client.get(f"/api/chat/{conv}/messages")).json()["messages"]
    assert [m["from"] for m in msgs] == ["agent", "agent"]
    r = await client.post(f"/api/chat/{conv}/messages", json={"text": "STOP"})
    assert r.status_code == 200 and len(r.json()["messages"]) == 1
    assert store.get_shipment("DLVT00003")["opted_out"] == 1


async def test_chat_rejects_bad_ids_unknown_conversations_and_bad_bodies():
    client, _, _, orch = build()
    conv, _ = await orch.start_conversation(make_ndr(4, "CUSTOMER_NOT_REACHABLE"))
    assert (await client.get("/api/chat/conv_0000000000000000/messages")).status_code == 404
    assert (await client.post("/api/chat/conv_0000000000000000/messages", json={"text": "hi"})).status_code == 404
    assert (await client.get("/api/chat/not-an-id/messages")).status_code == 422
    assert (await client.post(f"/api/chat/{conv}/messages", json={"text": ""})).status_code == 422
    assert (await client.post(f"/api/chat/{conv}/messages", json={"text": "x" * 1001})).status_code == 422
    assert (await client.post(f"/api/chat/{conv}/messages", json={"text": "x" * 1001})).json() == {"error": "Invalid request"}


async def test_console_start_by_awb_opens_a_conversation_with_the_server_key():
    client, tms, store, _ = build()
    ndr = make_ndr(5, "ADDRESS_ISSUE", remark="Pincode mismatch")
    tms.ndrs = [ndr]
    auth = {"Authorization": f"Bearer {TOKEN}"}
    r = await client.post("/api/console/conversations", json={"awb": ndr["awb"]}, headers=auth)
    assert r.status_code == 200
    conv = r.json()["conversation_id"]
    assert (await client.post("/api/console/conversations", json={"awb": ndr["awb"]}, headers=auth)).json() == {"conversation_id": conv}
    assert len(store.get_messages(conv)) == 1                              # idempotent: no second opening
    assert (await client.post("/api/console/conversations", json={"awb": "NOPE123"}, headers=auth)).status_code == 404
    assert (await client.post("/api/console/conversations", json={"awb": "bad awb!"}, headers=auth)).status_code == 422
    assert (await client.post("/api/console/conversations", json={"awb": ndr["awb"]})).status_code == 401


async def test_console_start_by_awb_needs_a_configured_tms_key():
    client, _, _, _ = build(tms_key=None)
    r = await client.post("/api/console/conversations", json={"awb": "DLVT00001"}, headers={"Authorization": f"Bearer {TOKEN}"})
    assert r.status_code == 503
