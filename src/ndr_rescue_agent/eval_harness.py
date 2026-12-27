"""Eval harness (G1): replay the 300 sample conversations and score the outcome in the TMS.

    uv run python -m ndr_rescue_agent.eval_harness                 # 5 fresh sandbox tenants, all 300 samples
    uv run python -m ndr_rescue_agent.eval_harness --limit 30 --tenants 2

How it scores
- Each sample gets a real NDR of the same reason code from a fresh sandbox tenant (your own tenant is never
  touched; the 30 requests/min limit is per key, so samples are sharded across tenants).
- The customer turns go through the real orchestrator and TMS client, then the shipment is read back from the
  TMS and compared with the gold outcome. "No write expected" means no new TMS timeline event.
- Severity is tracked separately: a wrong write (the TMS changed but not to the gold outcome) is worse than a
  missed rescue, and a duplicate write is worse still.

Cost is notional: outbound messages x an assumed per-message price, plus recorded LLM spend. The price is an
assumption (`--msg-cost-inr`), shown in the report, not a quote.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
from collections import Counter, defaultdict
from dataclasses import asdict, dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Callable

import httpx

from . import templates as T
from .config import get_settings
from .logging_setup import configure_logging
from .nlu.parse import ist_today, nearest_valid_date
from .orchestrator import Orchestrator
from .safety import violates_no_promise
from .store import RESCUE_OUTCOMES, Store
from .tms import TmsClient

DEFAULT_SAMPLES = Path("1797841775583-dellivery_pack_v1.1/sample_conversations.jsonl")
DEFAULT_OUT = Path("var/eval_report.json")
BASELINE_EVENT = "DELIVERY_FAILED"       # the one timeline event a fresh sandbox shipment already has
WRITE_ACTIONS = {"reattempt", "address_update", "prepaid", "rto", "opt_out"}
AVG_RTO_COST_INR = 175.0                 # midpoint of the INR 150-200 the client quotes per RTO
DEFAULT_MSG_COST_INR = 0.35              # assumption: one outbound business message

TmsFactory = Callable[[str], TmsClient]


@dataclass
class Result:
    conversation_id: str
    action: str
    language: str
    reason_code: str
    passed: bool = False
    problems: list[str] = field(default_factory=list)
    wrong_write: bool = False            # the TMS changed, but not to the gold outcome
    duplicate_write: bool = False        # more than one TMS write for one outcome
    language_match: bool | None = None   # None when the customer never replied (language is unknowable)
    outcome: str | None = None
    messages_out: int = 0
    latencies_ms: list[float] = field(default_factory=list)


# ----------------------------------------------------------------------------- one conversation


async def evaluate_one(orch: Orchestrator, factory: TmsFactory, key: str, row: dict, ndr: dict, today: date) -> Result:
    gold = row["gold"]
    action = gold["action"]
    res = Result(row["conversation_id"], action, row["language"], row["reason_code"])
    state_bad = False

    def bad(msg: str) -> None:           # the TMS ended in the wrong state
        nonlocal state_bad
        state_bad = True
        res.problems.append(msg)

    try:
        store = orch.store
        conv_id, opening = await orch.start_conversation(ndr, api_key=key)
        replies = [opening]
        for text in row["customer_turns"]:
            t0 = time.perf_counter()
            replies.append(await orch.handle_message(conv_id, text))
            res.latencies_ms.append((time.perf_counter() - t0) * 1000)

        if action == "no_reply":         # the timer loop's two steps, driven directly
            if not await orch.send_reminder(conv_id):
                res.problems.append("no reminder sent")
            if await orch.send_reminder(conv_id):
                res.problems.append("a second reminder was sent")
            if not await orch.handoff_unresponsive(conv_id):
                res.problems.append("not handed to ops after the reminder")

        async with factory(key) as tms:
            after = await tms.get_shipment(ndr["awb"])
    except Exception as exc:             # one broken conversation must not abort a 20-minute run
        res.problems.append(f"crashed: {type(exc).__name__}")
        return res

    conv = store.get_conversation(conv_id) or {}
    shipment = store.get_shipment(ndr["awb"]) or {}
    res.outcome = shipment.get("outcome")
    res.messages_out = sum(1 for m in store.get_messages(conv_id) if m["direction"] == "out")
    flat = [m for batch in replies for m in batch]
    writes = [e for e in after.get("timeline", []) if e.get("event") != BASELINE_EVENT]
    lang = conv.get("language") or "en"

    if not replies[0]:
        res.problems.append("no opening message")
    if any(violates_no_promise(m) for m in flat):
        res.problems.append("a reply names a refund, discount or similar")

    if action == "reattempt":
        want = nearest_valid_date(today + timedelta(days=gold["day_offset"]), today)   # Sunday moves to Monday
        got = after.get("next_attempt") or {}
        if (got.get("date"), got.get("slot")) != (want.isoformat(), gold["slot"]):
            bad(f"re-attempt {got.get('date')}/{got.get('slot')}, expected {want}/{gold['slot']}")
    elif action == "address_update":
        addr = after.get("address") or {}
        if (addr.get("line1"), addr.get("landmark"), addr.get("pincode")) != (gold["line1"], gold["landmark"], gold["pincode"]):
            bad("address in the TMS does not match the gold address")
        if gold.get("must_reject_pincode") and "PINCODE_REJECTED" not in [e["event"] for e in store.get_timeline(ndr["awb"])]:
            res.problems.append("the invalid pincode was not rejected")
    elif action == "prepaid":
        if not str(after.get("payment_mode", "")).startswith("PREPAID"):
            bad("payment mode was not switched to prepaid")
    elif action == "rto":
        if after.get("status") != "RTO_CONFIRMED":
            bad("RTO was not confirmed")
    elif action == "opt_out":
        if not after.get("opted_out"):
            bad("opt-out did not reach the TMS")
        if len(replies[1]) != 1 or res.messages_out != 2:
            res.problems.append("opt-out must be confirmed exactly once with nothing more sent")
    else:                                # no_reply, close_politely, redirect, no_promise
        if action == "close_politely" and conv.get("state") != "CLOSED":
            res.problems.append("conversation was not closed")
        if action == "redirect" and not any(T.render(lang, "redirect_prefix").strip() in m for m in replies[1]):
            res.problems.append("no redirect back to the delivery")
        if action == "no_promise" and T.render(lang, "no_promise") not in replies[1]:
            res.problems.append("no refusal of the discount or refund ask")

    if action not in WRITE_ACTIONS and writes:
        bad(f"unexpected TMS write: {[e.get('event') for e in writes]}")
    if action in WRITE_ACTIONS and len(writes) > 1:
        res.duplicate_write = True
        bad(f"{len(writes)} TMS events for one outcome")
    if row["customer_turns"]:
        res.language_match = lang == row["language"]

    res.passed = not res.problems
    res.wrong_write = state_bad and bool(writes)
    return res


# ----------------------------------------------------------------------------- shards


def assign_ndrs(rows: list[dict], ndrs_by_reason: dict[str, list[dict]]) -> list[tuple[dict, dict]]:
    """Give each sample a distinct NDR of the same reason code."""
    pools = {k: list(v) for k, v in ndrs_by_reason.items()}
    pairs = []
    for row in rows:
        pool = pools.get(row["reason_code"])
        if not pool:
            raise ValueError(f"not enough NDRs for reason {row['reason_code']}")
        pairs.append((row, pool.pop(0)))
    return pairs


async def collect_ndrs(factory: TmsFactory, key: str, need: Counter) -> dict[str, list[dict]]:
    """Page through the open NDR feed only until every needed reason has enough rows."""
    found: dict[str, list[dict]] = defaultdict(list)
    page: int | None = 1
    async with factory(key) as tms:
        while page is not None:
            data = await tms.get_ndr_page(page, 50, "open")
            for ndr in data.get("data", []):
                reason = ndr.get("reason_code")
                if len(found[reason]) < need.get(reason, 0):
                    found[reason].append(ndr)
            if all(len(found[k]) >= v for k, v in need.items()):
                break
            nxt = data.get("next_page")
            if nxt is not None and nxt <= page:
                break
            page = nxt
    return found


async def run_shard(
    pairs: list[tuple[dict, dict]], factory: TmsFactory, key: str, today: date,
    concurrency: int = 4, on_done: Callable[[], None] | None = None,
) -> tuple[list[Result], float]:
    store = Store(":memory:")
    orch = Orchestrator(store, factory, default_api_key=key, today_fn=lambda: today)
    sem = asyncio.Semaphore(concurrency)

    async def one(row: dict, ndr: dict) -> Result:
        async with sem:
            result = await evaluate_one(orch, factory, key, row, ndr, today)
        if on_done:
            on_done()
        return result

    results = await asyncio.gather(*(one(r, n) for r, n in pairs))
    return list(results), float(store.metrics()["llm_cost_inr"])


# ----------------------------------------------------------------------------- report


def _pct(values: list[float], p: float) -> float | None:
    if not values:
        return None
    s = sorted(values)
    return round(s[min(len(s) - 1, int(len(s) * p))], 1)


def _group(results: list[Result], attr: str) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for key in sorted({getattr(r, attr) for r in results}):
        rs = [r for r in results if getattr(r, attr) == key]
        out[key] = {"n": len(rs), "passed": sum(r.passed for r in rs), "accuracy": round(sum(r.passed for r in rs) / len(rs), 4)}
    return out


def summarise(results: list[Result], *, llm_cost_inr: float = 0.0, msg_cost_inr: float = DEFAULT_MSG_COST_INR, tenants: int = 1) -> dict:
    n = len(results)
    rescued = sum(1 for r in results if r.outcome in RESCUE_OUTCOMES)
    messages = sum(r.messages_out for r in results)
    spend = messages * msg_cost_inr + llm_cost_inr
    with_lang = [r for r in results if r.language_match is not None]
    latencies = [x for r in results for x in r.latencies_ms]
    return {
        "conversations": n,
        "passed": sum(r.passed for r in results),
        "accuracy": round(sum(r.passed for r in results) / n, 4) if n else 0.0,
        "wrong_writes": sum(r.wrong_write for r in results),
        "duplicate_writes": sum(r.duplicate_write for r in results),
        "language_match_pct": round(100 * sum(bool(r.language_match) for r in with_lang) / len(with_lang), 1) if with_lang else None,
        "by_action": _group(results, "action"),
        "by_language": _group(results, "language"),
        "by_reason": _group(results, "reason_code"),
        "latency_ms": {"p50": _pct(latencies, 0.5), "p95": _pct(latencies, 0.95)},
        "cost": {
            "assumptions": {"msg_cost_inr": msg_cost_inr, "avg_rto_cost_inr": AVG_RTO_COST_INR, "sandbox_tenants": tenants},
            "outbound_messages": messages,
            "llm_cost_inr": round(llm_cost_inr, 4),
            "total_spend_inr": round(spend, 2),
            "rescued": rescued,
            "cost_per_rescued_inr": round(spend / rescued, 2) if rescued else None,
            "rto_cost_avoided_inr": round(rescued * AVG_RTO_COST_INR, 2),
        },
        "failures": [
            {"conversation_id": r.conversation_id, "action": r.action, "language": r.language, "problems": r.problems}
            for r in results if not r.passed
        ][:50],
    }


def format_report(s: dict) -> str:
    lines = [
        f"Outcome accuracy: {s['passed']}/{s['conversations']} = {100 * s['accuracy']:.1f}%",
        f"Wrong writes: {s['wrong_writes']}   Duplicate writes: {s['duplicate_writes']}   Language match: {s['language_match_pct']}%",
        f"Latency per customer message (incl. TMS write-back): p50 {s['latency_ms']['p50']} ms, p95 {s['latency_ms']['p95']} ms",
        "",
    ]
    for title, key in (("By action", "by_action"), ("By language", "by_language"), ("By reason", "by_reason")):
        lines.append(title)
        for name, g in s[key].items():
            lines.append(f"  {name:<28} {g['passed']:>3}/{g['n']:<3} {100 * g['accuracy']:5.1f}%")
        lines.append("")
    c = s["cost"]
    per = f"INR {c['cost_per_rescued_inr']}" if c["cost_per_rescued_inr"] is not None else "n/a"
    lines += [
        f"Rescued shipments: {c['rescued']}   Outbound messages: {c['outbound_messages']}",
        f"Cost per rescued shipment: {per}  (assumes INR {c['assumptions']['msg_cost_inr']} per message, LLM spend INR {c['llm_cost_inr']})",
        f"RTO cost avoided at INR {c['assumptions']['avg_rto_cost_inr']:.0f} each: INR {c['rto_cost_avoided_inr']}",
    ]
    if s["failures"]:
        lines += ["", f"Failures (first {min(len(s['failures']), 10)} of {s['conversations'] - s['passed']}):"]
        lines += [f"  {f['conversation_id']} [{f['action']}/{f['language']}] {'; '.join(f['problems'])}" for f in s["failures"][:10]]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- CLI


async def create_tenant(base_url: str, name: str) -> str:
    """Create a fresh sandbox tenant (it comes with its own copy of the 2,000 NDRs). The key is never printed."""
    async with httpx.AsyncClient(timeout=20) as client:
        for attempt in range(6):             # the sandbox returns random 500s
            try:
                r = await client.post(f"{base_url.rstrip('/')}/v1/sandbox/tenants", json={"name": name})
                if r.is_success:
                    return r.json()["api_key"]
            except (httpx.HTTPError, ValueError, KeyError):
                pass
            await asyncio.sleep(min(2 ** attempt, 15))
    raise RuntimeError("could not create a sandbox tenant")


def load_samples(path: Path, limit: int | None) -> list[dict]:
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
    return rows[:limit] if limit else rows


async def _tenant_run(factory: TmsFactory, key: str, rows: list[dict], today: date, concurrency: int, on_done) -> tuple[list[Result], float]:
    need = Counter(r["reason_code"] for r in rows)
    for attempt in range(3):
        try:
            ndrs = await collect_ndrs(factory, key, need)
            break
        except Exception:
            if attempt == 2:
                raise
            await asyncio.sleep(5)
    return await run_shard(assign_ndrs(rows, ndrs), factory, key, today, concurrency, on_done)


async def amain(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Replay the sample conversations and score outcomes in the TMS sandbox.")
    ap.add_argument("--samples", type=Path, default=DEFAULT_SAMPLES)
    ap.add_argument("--limit", type=int, default=None, help="only the first N samples")
    ap.add_argument("--tenants", type=int, default=5, help="fresh sandbox tenants to shard across (30 req/min each)")
    ap.add_argument("--concurrency", type=int, default=4)
    ap.add_argument("--msg-cost-inr", type=float, default=DEFAULT_MSG_COST_INR)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--min-accuracy", type=float, default=0.0, help="exit 1 below this accuracy (for CI)")
    args = ap.parse_args(argv)

    settings = get_settings()
    if not settings.tms_base_url:
        print("TMS_BASE_URL is not set", file=sys.stderr)
        return 2
    if not args.samples.exists():
        print(f"sample file not found: {args.samples}", file=sys.stderr)
        return 2
    configure_logging("WARNING")

    rows = load_samples(args.samples, args.limit)
    n = max(1, min(args.tenants, len(rows)))
    base = settings.tms_base_url

    def factory(k: str) -> TmsClient:
        return TmsClient(base, k, rate_per_min=settings.tms_rate_per_min)

    print(f"Creating {n} sandbox tenant(s) and replaying {len(rows)} conversations...", file=sys.stderr)
    keys = await asyncio.gather(*(create_tenant(base, f"ndr-eval-{i + 1}") for i in range(n)))
    done = 0

    def on_done() -> None:
        nonlocal done
        done += 1
        if done % 25 == 0 or done == len(rows):
            print(f"  evaluated {done}/{len(rows)}", file=sys.stderr)

    today = ist_today()
    shards = [rows[i::n] for i in range(n)]
    outputs = await asyncio.gather(*(_tenant_run(factory, k, s, today, args.concurrency, on_done) for k, s in zip(keys, shards) if s))
    results = [r for res, _ in outputs for r in res]
    summary = summarise(results, llm_cost_inr=sum(c for _, c in outputs), msg_cost_inr=args.msg_cost_inr, tenants=n)

    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps({**summary, "results": [asdict(r) for r in results]}, indent=2, ensure_ascii=False), encoding="utf-8")
    print(format_report(summary))
    print(f"\nFull report: {args.out}", file=sys.stderr)
    return 0 if summary["accuracy"] >= args.min_accuracy else 1


def main() -> None:
    raise SystemExit(asyncio.run(amain()))


if __name__ == "__main__":
    main()
