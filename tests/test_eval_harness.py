"""Eval harness (G1): scoring logic, severity flags, NDR assignment and paging, cost maths."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date
from pathlib import Path

import pytest

from ndr_rescue_agent.eval_harness import (
    Result, assign_ndrs, collect_ndrs, format_report, run_shard, summarise,
)

from fakes import FakeTms, make_ndr

MON = date(2026, 12, 21)
SAMPLES = Path(__file__).resolve().parent.parent / "1797841775583-dellivery_pack_v1.1" / "sample_conversations.jsonl"
KEY = "tms_evalkey123"


def pairs_for(rows: list[dict]) -> list[tuple[dict, dict]]:
    remarks = {"ADDRESS_ISSUE": "Address incomplete, house number missing", "CUSTOMER_REFUSED": "Refused at door"}
    return [
        (r, make_ndr(i, r["reason_code"], remark=remarks.get(r["reason_code"], ""), city=r["city"], brand=r["brand"]))
        for i, r in enumerate(rows)
    ]


@pytest.mark.skipif(not SAMPLES.exists(), reason="pilot pack not present (it is gitignored)")
async def test_all_300_samples_score_perfectly_against_the_fake_tms():
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines()]
    tms = FakeTms(MON)
    results, llm = await run_shard(pairs_for(rows), tms.factory(), KEY, MON, concurrency=8)
    s = summarise(results, llm_cost_inr=llm)
    assert s["conversations"] == 300
    assert [f for f in s["failures"]] == []
    assert s["accuracy"] == 1.0 and s["wrong_writes"] == 0 and s["duplicate_writes"] == 0
    assert set(s["by_action"]) == {"reattempt", "address_update", "prepaid", "rto", "no_reply", "close_politely", "redirect", "no_promise", "opt_out"}
    assert set(s["by_language"]) == {"en", "hinglish", "hi", "ta"}
    assert s["language_match_pct"] >= 95
    assert s["cost"]["rescued"] == 97 + 55 + 31 and s["cost"]["cost_per_rescued_inr"] is not None
    assert "Outcome accuracy: 300/300" in format_report(s)


@pytest.mark.skipif(not SAMPLES.exists(), reason="pilot pack not present (it is gitignored)")
async def test_a_wrong_gold_is_reported_as_a_wrong_write():
    rows = [json.loads(line) for line in SAMPLES.read_text(encoding="utf-8").splitlines()]
    row = next(r for r in rows if r["gold"]["action"] == "reattempt")
    row["gold"] = {**row["gold"], "slot": "evening" if row["gold"]["slot"] != "evening" else "morning"}
    results, _ = await run_shard(pairs_for([row]), FakeTms(MON).factory(), KEY, MON)
    r = results[0]
    assert not r.passed and r.wrong_write and not r.duplicate_write
    assert "re-attempt" in r.problems[0]


async def test_unknown_reason_or_a_crash_is_a_failed_conversation_not_an_aborted_run():
    row = {"conversation_id": "C1", "reason_code": "CUSTOMER_NOT_REACHABLE", "language": "en", "city": "Pune", "brand": "x",
           "customer_turns": ["kal subah", "yes"], "gold": {"action": "reattempt", "day_offset": 1, "slot": "morning"}}
    tms = FakeTms(MON)
    tms.fail_next = 10_000                                   # TMS fully down
    results, _ = await run_shard(pairs_for([row]), tms.factory(), KEY, MON)
    assert not results[0].passed and results[0].problems


def test_assign_ndrs_gives_distinct_ndrs_and_fails_when_a_reason_runs_out():
    rows = [{"reason_code": "A"}, {"reason_code": "A"}, {"reason_code": "B"}]
    ndrs = {"A": [{"awb": "a1"}, {"awb": "a2"}], "B": [{"awb": "b1"}]}
    assert [n["awb"] for _, n in assign_ndrs(rows, ndrs)] == ["a1", "a2", "b1"]
    with pytest.raises(ValueError):
        assign_ndrs(rows + [{"reason_code": "B"}], ndrs)
    assert len(ndrs["A"]) == 2                               # the input pools are not consumed


async def test_collect_ndrs_stops_paging_once_every_reason_is_covered():
    tms = FakeTms(MON)
    tms.ndrs = [make_ndr(i, "CUSTOMER_NOT_REACHABLE") for i in range(110)] + [make_ndr(200 + i, "ADDRESS_ISSUE") for i in range(10)]
    got = await collect_ndrs(tms.factory(), KEY, Counter({"CUSTOMER_NOT_REACHABLE": 2}))
    assert len(got["CUSTOMER_NOT_REACHABLE"]) == 2
    assert sum(1 for m, p in tms.calls if p == "/v1/ndr") == 1                    # page 1 was enough
    tms.calls.clear()
    got = await collect_ndrs(tms.factory(), KEY, Counter({"ADDRESS_ISSUE": 3}))
    assert len(got["ADDRESS_ISSUE"]) == 3
    assert sum(1 for m, p in tms.calls if p == "/v1/ndr") == 3                    # had to walk to page 3


def test_summary_maths_for_cost_and_severity():
    rs = [
        Result("C1", "reattempt", "en", "X", passed=True, outcome="reattempt", messages_out=3, latencies_ms=[10.0, 20.0]),
        Result("C2", "prepaid", "hi", "Y", passed=True, outcome="prepaid", messages_out=3, language_match=True),
        Result("C3", "rto", "ta", "Z", passed=False, outcome=None, messages_out=2, wrong_write=True, problems=["RTO was not confirmed"], language_match=False),
        Result("C4", "no_reply", "en", "X", passed=True, outcome=None, messages_out=2),
    ]
    s = summarise(rs, llm_cost_inr=1.0, msg_cost_inr=0.5)
    assert (s["passed"], s["accuracy"], s["wrong_writes"], s["duplicate_writes"]) == (3, 0.75, 1, 0)
    assert s["cost"]["outbound_messages"] == 10 and s["cost"]["total_spend_inr"] == 6.0       # 10 x 0.5 + 1.0
    assert s["cost"]["rescued"] == 2 and s["cost"]["cost_per_rescued_inr"] == 3.0
    assert s["cost"]["rto_cost_avoided_inr"] == 350.0
    assert s["language_match_pct"] == 50.0
    assert s["by_action"]["rto"] == {"n": 1, "passed": 0, "accuracy": 0.0}
    assert s["failures"][0]["conversation_id"] == "C3"
    assert summarise([])["accuracy"] == 0.0
