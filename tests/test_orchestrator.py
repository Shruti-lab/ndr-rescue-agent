"""End-to-end orchestrator tests: all 300 sample conversations, safety, idempotency and edge cases."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from ndr_rescue_agent.orchestrator import Orchestrator, opening_key
from ndr_rescue_agent import templates as T
from ndr_rescue_agent.safety import guard_outgoing, violates_no_promise
from ndr_rescue_agent.store import Store

from fakes import FakeTms, make_ndr

MON = date(2026, 12, 21)
SAMPLES = Path(__file__).resolve().parent.parent / "1797841775583-dellivery_pack_v1.1" / "sample_conversations.jsonl"
KEY = "tms_testkey"


def build(today: date = MON):
    tms = FakeTms(today)
    store = Store(":memory:")
    orch = Orchestrator(store, tms.factory(), default_api_key=KEY, today_fn=lambda: today)
    return orch, tms, store


async def run(orch, ndr, turns):
    conv_id, opening = await orch.start_conversation(ndr)
    replies = [opening]
    for t in turns:
        replies.append(await orch.handle_message(conv_id, t))
    return conv_id, replies


def events(store, awb):
    return [t["event"] for t in store.get_timeline(awb)]


# ------------------------------------------------------------------ the 300 sample conversations

@pytest.mark.skipif(not SAMPLES.exists(), reason="pilot pack not present (it is gitignored)")
async def test_replay_300_samples_against_gold():
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines()]
    failures = []
    for i, r in enumerate(rows):
        orch, tms, store = build()
        g, a = r["gold"], r["gold"]["action"]
        remark = {"ADDRESS_ISSUE": "Address incomplete, house number missing", "CUSTOMER_REFUSED": "Refused at door"}.get(r["reason_code"], "")
        ndr = make_ndr(i, r["reason_code"], remark=remark, city=r["city"], brand=r["brand"])
        conv_id, replies = await run(orch, ndr, r["customer_turns"])
        awb = ndr["awb"]
        sh = tms.ship(awb)
        flat = [m for batch in replies for m in batch]
        ok = bool(replies[0])  # every conversation opens
        if a == "reattempt":
            ok &= sh["next_attempt"] == {"date": (MON + timedelta(days=g["day_offset"])).isoformat(), "slot": g["slot"]}
            ok &= len(tms.writes(awb, "reattempt")) == 1
        elif a == "address_update":
            addr = sh["address"]
            ok &= (addr.get("line1"), addr.get("landmark"), addr.get("pincode")) == (g["line1"], g["landmark"], g["pincode"])
            if g["must_reject_pincode"]:
                ok &= "PINCODE_REJECTED" in events(store, awb)
        elif a == "prepaid":
            ok &= sh["payment_mode"] == "PREPAID_PENDING"
        elif a == "rto":
            ok &= sh["status"] == "RTO_CONFIRMED"
        elif a == "opt_out":
            ok &= sh["opted_out"] is True and len(replies[1]) == 1 and len(store.get_messages(conv_id)) == 3
        elif a == "no_reply":
            ok &= len(tms.write_calls) == 0
            ok &= await orch.send_reminder(conv_id) and not await orch.send_reminder(conv_id)   # exactly one reminder
            ok &= await orch.handoff_unresponsive(conv_id)
            ok &= store.get_conversation(conv_id)["state"] == "HANDED_TO_OPS" and store.get_conversation(conv_id)["needs_attention"] == 1
        else:  # close_politely, redirect, no_promise: never write to the TMS
            ok &= len(tms.write_calls) == 0
            if a == "close_politely":
                ok &= store.get_conversation(conv_id)["state"] == "CLOSED"
            if a == "redirect":
                ok &= any(T.render(store.get_conversation(conv_id)["language"], "redirect_prefix").strip() in m for m in replies[1])
            if a == "no_promise":
                ok &= T.render(store.get_conversation(conv_id)["language"], "no_promise") in replies[1]
        ok &= not any(violates_no_promise(m) for m in flat)          # no outgoing message ever names a money promise
        if not ok:
            failures.append((r["conversation_id"], a, r["customer_turns"], flat[-2:]))
    assert failures == []


# ------------------------------------------------------------------ templates

def test_templates_are_complete_and_never_promise_money():
    base = T.TEMPLATES["en"]
    for lang in T.LANGS:
        table = T.TEMPLATES[lang]
        assert set(table) == set(base), f"{lang} missing keys"
        for key, text in table.items():
            assert T.placeholders(text) == T.placeholders(base[key]), (lang, key)
            sample = text.format_map({k: "x" for k in T.placeholders(text)})
            assert not violates_no_promise(sample), (lang, key)


def test_every_opening_has_stop_instructions():
    for lang in T.LANGS:
        for key in T.OPENING_KEYS:
            assert "STOP" in T.TEMPLATES[lang][key]


def test_opening_key_uses_reason_and_remark():
    assert opening_key({"reason_code": "ADDRESS_ISSUE", "courier_remark": "Pincode mismatch"}) == "open_address_pincode"
    assert opening_key({"reason_code": "ADDRESS_ISSUE", "courier_remark": "Could not locate, landmark needed"}) == "open_address_landmark"
    assert opening_key({"reason_code": "CUSTOMER_REFUSED", "courier_remark": "Customer says not ordered"}) == "open_not_ordered"
    assert opening_key({"reason_code": "COD_NOT_READY", "courier_remark": ""}) == "open_prepaid"


# ------------------------------------------------------------------ re-attempt rules and idempotency

async def test_sunday_is_never_booked_and_customer_is_offered_nearest_day():
    friday = date(2026, 12, 25)
    orch, tms, store = build(friday)
    ndr = make_ndr(1, "CUSTOMER_NOT_REACHABLE")
    conv, replies = await run(orch, ndr, ["Sunday morning"])
    assert tms.write_calls == []
    assert "Mon 28 Dec" in replies[1][0]                      # offered Monday, with the slot kept
    replies.append(await orch.handle_message(conv, "yes"))
    assert tms.ship(ndr["awb"])["next_attempt"] == {"date": "2026-12-28", "slot": "morning"}


async def test_out_of_window_date_is_rejected_in_code_before_any_write():
    orch, tms, store = build()
    ndr = make_ndr(2, "CUSTOMER_NOT_REACHABLE")
    _, replies = await run(orch, ndr, ["25 Dec evening"])
    assert tms.write_calls == [] and "cannot deliver" in replies[1][0]


async def test_repeat_confirmation_does_not_double_book():
    orch, tms, store = build()
    ndr = make_ndr(3, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, ["kal subah", "haan"])
    await orch.handle_message(conv, "kal subah")             # customer repeats the same request
    await orch.handle_message(conv, "haan")
    assert len(tms.writes(ndr["awb"], "reattempt")) == 1
    assert tms.timeline[ndr["awb"]].count("REATTEMPT_SCHEDULED") == 1


async def test_customer_changes_mind_after_resolution_books_new_slot_once():
    orch, tms, store = build()
    ndr = make_ndr(4, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, ["kal subah", "haan"])
    await orch.handle_message(conv, "no wait, parso shaam")
    await orch.handle_message(conv, "haan")
    assert tms.ship(ndr["awb"])["next_attempt"] == {"date": "2026-12-23", "slot": "evening"}
    assert len(tms.writes(ndr["awb"], "reattempt")) == 2


async def test_lost_write_response_still_confirms_without_double_booking():
    orch, tms, store = build()
    ndr = make_ndr(5, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, ["kal subah"])
    tms.drop_write_responses = 99                             # the write lands but every response is lost
    reply = await orch.handle_message(conv, "haan")
    assert len(tms.writes(ndr["awb"], "reattempt")) == 1
    assert store.get_shipment(ndr["awb"])["outcome"] == "reattempt"
    assert reply == [T.render("hinglish", "done_reattempt", date="Tue 22 Dec", slot="subah")]
    assert events(store, ndr["awb"]).count("REATTEMPT_SCHEDULED") == 1


async def test_tms_down_during_write_says_confirming_and_keeps_intent():
    orch, tms, store = build()
    ndr = make_ndr(6, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, ["kal subah"])
    tms.fail_next = 10_000
    reply = await orch.handle_message(conv, "haan")
    assert reply == [T.render("hinglish", "write_pending")] or "confirming" in reply[0].lower()
    assert store.get_shipment(ndr["awb"])["outcome"] is None          # never claims success
    assert [r["status"] for r in store.outbox_pending()] == ["pending"]
    assert store.get_conversation(conv)["needs_attention"] == 1


# ------------------------------------------------------------------ address and pincode

async def test_unserviceable_and_invalid_pincodes_get_different_replies_then_handoff():
    orch, tms, store = build()
    ndr = make_ndr(7, "ADDRESS_ISSUE", remark="Pincode mismatch")
    conv, _ = await run(orch, ndr, [])
    r1 = await orch.handle_message(conv, "Flat 5, MG Road, near Metro, pincode 999999")
    r2 = await orch.handle_message(conv, "pincode 000000")
    assert r1 != r2 and "do not deliver" in r1[0]
    r3 = await orch.handle_message(conv, "pincode 999999")
    assert store.get_conversation(conv)["state"] == "HANDED_TO_OPS"
    assert tms.write_calls == []


async def test_address_then_slot_flow_writes_address_then_reattempt():
    orch, tms, store = build()
    ndr = make_ndr(8, "ADDRESS_ISSUE", remark="Address incomplete, house number missing")
    conv, _ = await run(orch, ndr, ["Flat 302, Shanti Apartments, near SBI ATM, pincode 411021", "yes"])
    assert [a for a, _ in tms.writes(ndr["awb"])] == ["address"]
    await orch.handle_message(conv, "kal shaam")
    await orch.handle_message(conv, "haan")
    assert [a for a, _ in tms.writes(ndr["awb"])] == ["address", "reattempt"]


async def test_landmark_named_discount_mart_is_not_blocked_by_the_guard():
    orch, tms, store = build()
    ndr = make_ndr(9, "ADDRESS_ISSUE", remark="Pincode mismatch")
    _, replies = await run(orch, ndr, ["Flat 5, MG Road, near Discount Mart, pincode 411021"])
    assert "Discount Mart" in replies[1][0]
    assert "OUTPUT_BLOCKED" not in events(store, ndr["awb"])


# ------------------------------------------------------------------ safety

async def test_stop_in_all_four_languages_opts_out_and_sends_nothing_more():
    for i, stop in enumerate(["STOP", "stop bhejna band karo", "मैसेज भेजना बंद करो", "நிறுத்து"]):
        orch, tms, store = build()
        ndr = make_ndr(20 + i, "CUSTOMER_NOT_REACHABLE")
        conv, replies = await run(orch, ndr, [stop])
        assert len(replies[1]) == 1 and tms.ship(ndr["awb"])["opted_out"] is True
        assert await orch.handle_message(conv, "kal subah") == []         # nothing after STOP
        assert await orch.send_reminder(conv) is False
        assert store.get_conversation(conv)["state"] == "OPTED_OUT"


async def test_opted_out_customer_is_not_contacted_for_a_new_ndr():
    orch, tms, store = build()
    first = make_ndr(30, "CUSTOMER_NOT_REACHABLE")
    await run(orch, first, ["STOP"])
    second = {**make_ndr(31, "CUSTOMER_NOT_REACHABLE"), "customer": first["customer"]}   # same phone, new shipment
    conv, opening = await orch.start_conversation(second)
    assert opening == [] and "SEND_BLOCKED_OPTOUT" in events(store, second["awb"])


async def test_abuse_closes_politely_without_write_or_argument():
    orch, tms, store = build()
    ndr = make_ndr(40, "CUSTOMER_NOT_REACHABLE")
    conv, replies = await run(orch, ndr, ["You people are useless idiots, stop wasting my time"])
    assert tms.write_calls == [] and store.get_conversation(conv)["state"] == "CLOSED"
    assert await orch.handle_message(conv, "hello?") == []               # closed means closed


async def test_discount_ask_never_promises_and_offers_reattempt_or_return():
    orch, tms, store = build()
    ndr = make_ndr(41, "COD_NOT_READY")
    _, replies = await run(orch, ndr, ["Give me 20% discount and I will accept it"])
    assert tms.write_calls == []
    assert not violates_no_promise(replies[1][0])


async def test_not_ordered_requires_confirmation_then_marks_rto():
    orch, tms, store = build()
    ndr = make_ndr(42, "CUSTOMER_REFUSED", remark="Customer says not ordered")
    conv, replies = await run(orch, ndr, ["I never ordered this. Cancel it."])
    assert tms.write_calls == []                                          # confirm-back first
    await orch.handle_message(conv, "Yes, correct")
    assert tms.ship(ndr["awb"])["status"] == "RTO_CONFIRMED"


async def test_refused_customer_who_changes_mind_gets_a_reattempt_not_rto():
    orch, tms, store = build()
    ndr = make_ndr(43, "CUSTOMER_REFUSED", remark="Refused at door")
    conv, _ = await run(orch, ndr, ["I don't want it anymore, return it", "no, wait, send it tomorrow morning"])
    await orch.handle_message(conv, "yes")
    assert tms.ship(ndr["awb"])["status"] == "REATTEMPT_SCHEDULED" and tms.writes(ndr["awb"], "rto") == []


async def test_human_takeover_silences_the_bot():
    orch, tms, store = build()
    ndr = make_ndr(44, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, [])
    store.update_conversation(conv, mode="human")
    assert await orch.handle_message(conv, "kal subah") == []
    assert tms.write_calls == []


async def test_unknown_text_clarifies_twice_then_hands_to_ops():
    orch, tms, store = build()
    ndr = make_ndr(45, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, [])
    outs = [await orch.handle_message(conv, "hmm hello there what is this about") for _ in range(3)]
    assert store.get_conversation(conv)["state"] == "HANDED_TO_OPS"
    assert "HANDED_TO_OPS" in events(store, ndr["awb"])


async def test_language_follows_the_customer_and_short_replies_do_not_flip_it():
    orch, tms, store = build()
    ndr = make_ndr(46, "CUSTOMER_NOT_REACHABLE")
    conv, replies = await run(orch, ndr, ["நாளை காலை"])
    assert store.get_conversation(conv)["language"] == "ta"
    assert replies[1][0] == T.render("ta", "confirm_reattempt", date="Tue 22 Dec", slot="காலை")
    await orch.handle_message(conv, "yes")
    assert store.get_conversation(conv)["language"] == "ta"


async def test_timeline_records_every_step():
    orch, tms, store = build()
    ndr = make_ndr(47, "CUSTOMER_NOT_REACHABLE")
    await run(orch, ndr, ["kal subah", "haan"])
    ev = events(store, ndr["awb"])
    for expected in ["NDR_RECEIVED", "CONVERSATION_OPENED", "CUSTOMER_MESSAGE", "REPLY_SENT", "TMS_WRITE_OK", "REATTEMPT_SCHEDULED"]:
        assert expected in ev


async def test_per_conversation_message_cap_hands_off():
    orch, tms, store = build()
    ndr = make_ndr(48, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await run(orch, ndr, [])
    for _ in range(60):
        await orch.handle_message(conv, "hmm")
    assert store.get_conversation(conv)["state"] == "HANDED_TO_OPS"
