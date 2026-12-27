"""Timer loop: single reminder, silent handoff, human/opt-out respect, outbox re-drive, daily purge."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from ndr_rescue_agent.orchestrator import Orchestrator
from ndr_rescue_agent.store import Store
from ndr_rescue_agent.timers import TimerLoop

from fakes import FakeTms, make_ndr

MON = date(2026, 12, 21)


def build():
    tms = FakeTms(MON)
    store = Store(":memory:")
    orch = Orchestrator(store, tms.factory(), default_api_key="tms_testkey", today_fn=lambda: MON)
    return orch, tms, store


class Clock:
    def __init__(self) -> None:
        self.offset = timedelta(0)

    def __call__(self) -> datetime:
        return datetime.now(timezone.utc) + self.offset


def loop(orch: Orchestrator, clock: Clock) -> TimerLoop:
    return TimerLoop(orch, reminder_after_min=30, handoff_after_min=120, clock=clock)


def outbound(store: Store, conv: str) -> list[str]:
    return [m["text"] for m in store.get_messages(conv) if m["direction"] == "out"]


async def test_silence_gets_one_reminder_then_a_silent_handoff():
    orch, tms, store = build()
    clock = Clock()
    timers = loop(orch, clock)
    conv, _ = await orch.start_conversation(make_ndr(1, "CUSTOMER_NOT_REACHABLE"))

    assert (await timers.tick())["reminders"] == 0                    # too early
    clock.offset = timedelta(minutes=31)
    assert (await timers.tick())["reminders"] == 1
    assert (await timers.tick())["reminders"] == 0                    # never a second reminder
    assert len(outbound(store, conv)) == 2 and store.get_conversation(conv)["state"] == "REMINDED"

    clock.offset = timedelta(minutes=31 + 121)
    assert (await timers.tick())["handoffs"] == 1
    c = store.get_conversation(conv)
    assert c["state"] == "HANDED_TO_OPS" and c["needs_attention"] == 1
    assert len(outbound(store, conv)) == 2                            # handoff does not message the customer
    assert tms.write_calls == []


async def test_customer_reply_cancels_the_reminder():
    orch, _, store = build()
    clock = Clock()
    conv, _ = await orch.start_conversation(make_ndr(2, "CUSTOMER_NOT_REACHABLE"))
    await orch.handle_message(conv, "kal subah")
    clock.offset = timedelta(minutes=45)
    assert (await loop(orch, clock).tick())["reminders"] == 0


async def test_reply_after_reminder_cancels_the_handoff():
    orch, _, store = build()
    clock = Clock()
    timers = loop(orch, clock)
    conv, _ = await orch.start_conversation(make_ndr(3, "CUSTOMER_NOT_REACHABLE"))
    clock.offset = timedelta(minutes=31)
    await timers.tick()
    await orch.handle_message(conv, "kal subah")
    clock.offset = timedelta(minutes=300)
    assert (await timers.tick())["handoffs"] == 0
    assert store.get_conversation(conv)["state"] != "HANDED_TO_OPS"


async def test_human_takeover_suppresses_timers():
    orch, _, store = build()
    clock = Clock()
    conv, _ = await orch.start_conversation(make_ndr(4, "CUSTOMER_NOT_REACHABLE"))
    store.update_conversation(conv, mode="human")
    clock.offset = timedelta(minutes=500)
    stats = await loop(orch, clock).tick()
    assert stats["reminders"] == 0 and stats["handoffs"] == 0 and len(outbound(store, conv)) == 1


async def test_customer_who_opted_out_elsewhere_gets_no_reminder():
    orch, _, store = build()
    clock = Clock()
    first = make_ndr(5, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(first)
    store.record_opt_out(store.get_shipment(first["awb"])["phone_hash"])    # STOP arrived on another shipment
    clock.offset = timedelta(minutes=45)
    assert (await loop(orch, clock).tick())["reminders"] == 0
    assert len(outbound(store, conv)) == 1 and store.get_conversation(conv)["state"] == "OPTED_OUT"


async def test_pending_write_is_redriven_once_with_the_same_key_and_customer_is_told():
    orch, tms, store = build()
    ndr = make_ndr(6, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    await orch.handle_message(conv, "kal subah")
    tms.fail_next = 10_000
    await orch.handle_message(conv, "haan")                           # TMS down: parked in WRITING
    assert store.get_conversation(conv)["state"] == "WRITING"
    n_before = len(outbound(store, conv))

    tms.fail_next = 0                                                 # TMS recovers
    stats = await loop(orch, Clock()).tick()
    assert stats["redriven"] == 1
    assert len(tms.writes(ndr["awb"], "reattempt")) == 1
    assert store.get_shipment(ndr["awb"])["outcome"] == "reattempt"
    assert store.get_conversation(conv)["state"] == "RESOLVED"
    assert len(outbound(store, conv)) == n_before + 1                 # exactly one confirmation
    assert store.outbox_pending() == []
    assert (await loop(orch, Clock()).tick())["redriven"] == 0        # nothing left: no second write
    assert len(tms.writes(ndr["awb"], "reattempt")) == 1


async def test_still_down_redrive_keeps_waiting_without_repeating_the_notice():
    orch, tms, store = build()
    ndr = make_ndr(7, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr)
    await orch.handle_message(conv, "kal subah")
    tms.fail_next = 10_000
    await orch.handle_message(conv, "haan")
    n_before = len(outbound(store, conv))
    timers = loop(orch, Clock())
    await timers.tick()
    await timers.tick()
    assert len(outbound(store, conv)) == n_before
    assert store.get_conversation(conv)["state"] == "WRITING"
    assert len(store.outbox_pending()) == 1


async def test_pending_row_without_any_key_is_flagged_for_ops():
    tms = FakeTms(MON)
    store = Store(":memory:")
    orch = Orchestrator(store, tms.factory(), default_api_key=None, today_fn=lambda: MON)
    ndr = make_ndr(8, "CUSTOMER_NOT_REACHABLE")
    conv, _ = await orch.start_conversation(ndr, api_key="tms_evalkey")
    await orch.handle_message(conv, "kal subah")
    tms.fail_next = 10_000
    await orch.handle_message(conv, "haan")
    store.update_conversation(conv, needs_attention=0)
    orch._keys.clear()                                                # simulate a restart: the key lived in memory only
    stats = await orch.redrive_outbox()
    assert stats["no_key"] == 1 and store.get_conversation(conv)["needs_attention"] == 1


async def test_purge_runs_at_most_once_a_day():
    orch, _, _ = build()
    clock = Clock()
    timers = loop(orch, clock)
    await timers.tick()
    first = timers._last_purge
    assert first is not None
    await timers.tick()
    assert timers._last_purge == first
    clock.offset = timedelta(hours=25)
    await timers.tick()
    assert timers._last_purge > first


async def test_one_failing_step_does_not_stop_the_tick():
    orch, _, store = build()
    clock = Clock()
    a, _ = await orch.start_conversation(make_ndr(9, "CUSTOMER_NOT_REACHABLE"))
    b, _ = await orch.start_conversation(make_ndr(10, "CUSTOMER_NOT_REACHABLE"))
    real = orch.send_reminder

    async def flaky(conv_id: str) -> bool:
        if conv_id == a:
            raise RuntimeError("boom")
        return await real(conv_id)

    orch.send_reminder = flaky                                        # type: ignore[method-assign]
    clock.offset = timedelta(minutes=31)
    assert (await loop(orch, clock).tick())["reminders"] == 1
    assert store.get_conversation(b)["state"] == "REMINDED"
