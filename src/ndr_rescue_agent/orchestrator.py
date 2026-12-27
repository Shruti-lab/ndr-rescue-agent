"""Conversation orchestrator (M3, M4): the only code that sends customer messages or causes TMS writes.

Per customer message: STOP check, NLU, state transition, then replies chosen from reviewed templates.
Every confirmed outcome goes to the TMS through the idempotent outbox; the customer sees "done" only
after the write is applied (or reconciled). Every step lands in the per-shipment timeline.
"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Awaitable, Callable

from . import templates as T
from .brands import BrandConfig, BrandRegistry
from .nlu.parse import Address, NluResult, ist_today, nearest_valid_date, parse, valid_dates, validate_reattempt_date
from .safety import guard_outgoing, hash_phone, is_stop, violates_no_promise
from .store import MAX_MESSAGE_CHARS, LimitExceeded, Store, utcnow
from .tms import CircuitOpenError, TmsClient, TmsError, WriteResult

log = logging.getLogger(__name__)

TmsFactory = Callable[[str], TmsClient]
Fallback = Callable[[str, dict], Awaitable[NluResult | None]]

REASON_GOAL = {
    "CUSTOMER_NOT_REACHABLE": "reattempt",
    "FUTURE_DELIVERY_REQUESTED": "reattempt",
    "ADDRESS_ISSUE": "address",
    "COD_NOT_READY": "prepaid",
    "CUSTOMER_REFUSED": "refusal",
}
MAX_PIN_FAILS = 3
MAX_CLARIFY = 2
MAX_LLM_CALLS_PER_CONVERSATION = 3     # bounds LLM spend and abuse; after that the rules decide alone
# The action a conversation goal needs, for the brand's allowed_actions check (G2).
GOAL_ACTION = {"reattempt": "reattempt", "address": "address", "prepaid": "prepaid"}
PENDING_ACTION = {"reattempt": "reattempt", "address": "address", "prepaid": "prepaid", "rto": "rto"}
# Template fields that carry customer-supplied text; they are blanked before the output guard runs so a
# landmark such as "Discount Mart" cannot make the guard swallow a legitimate confirmation.
_USER_FIELDS = {"line1", "landmark", "landmark_part", "name", "brand"}
_TERMINAL = {"OPTED_OUT", "CLOSED", "HANDED_TO_OPS", "HUMAN"}


class OpsError(Exception):
    """An ops-console action was refused. `code` is one of not_found, not_human, opted_out, blocked, cap."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


def _fmt(d: date) -> str:
    return f"{d:%a} {d.day} {d:%b}"


def opening_key(ndr: dict) -> str:
    reason, remark = ndr.get("reason_code"), (ndr.get("courier_remark") or "").lower()
    if reason == "FUTURE_DELIVERY_REQUESTED":
        return "open_future"
    if reason == "ADDRESS_ISSUE":
        if "house" in remark:
            return "open_address_house"
        return "open_address_landmark" if "landmark" in remark else "open_address_pincode"
    if reason == "COD_NOT_READY":
        return "open_prepaid"
    if reason == "CUSTOMER_REFUSED":
        return "open_not_ordered" if "not ordered" in remark else "open_refused"
    return "open_not_reachable"


@dataclass
class _Ctx:
    conv: dict
    ship: dict
    slots: dict
    lang: str
    state: str
    outbound: list[str] = field(default_factory=list)
    attention: bool = False

    @property
    def awb(self) -> str:
        return self.ship["awb"]


class Orchestrator:
    def __init__(
        self,
        store: Store,
        tms_factory: TmsFactory,
        *,
        default_api_key: str | None = None,
        today_fn: Callable[[], date] = ist_today,
        fallback: Fallback | None = None,
        brands: BrandRegistry | None = None,
    ) -> None:
        self._brands = brands or BrandRegistry.defaults()
        self._store = store
        self._tms_factory = tms_factory
        self._default_key = default_api_key
        self._today = today_fn
        self._fallback = fallback
        self._keys: dict[str, str] = {}        # conversation_id -> TMS key; memory only, never persisted
        self._locks: dict[str, asyncio.Lock] = {}

    # ------------------------------------------------------------------ public

    @property
    def store(self) -> Store:
        return self._store

    async def start_conversation(self, ndr: dict, api_key: str | None = None) -> tuple[str, list[str]]:
        """Create (or return the existing) conversation for an NDR and send the opening message.

        Serialised per AWB so the poller, the webhook and an eval call racing on one shipment cannot
        open two conversations."""
        async with self._lock(f"start:{ndr['awb']}"):
            return await self._start_conversation(ndr, api_key)

    async def _start_conversation(self, ndr: dict, api_key: str | None) -> tuple[str, list[str]]:
        awb = ndr["awb"]
        phone_hash = hash_phone((ndr.get("customer") or {}).get("phone", ""))
        is_new = self._store.upsert_shipment(ndr, phone_hash)
        existing = self._store.latest_conversation_for_awb(awb)
        if existing:
            if api_key:
                self._keys[existing["id"]] = api_key
            return existing["id"], [m["text"] for m in self._store.get_messages(existing["id"]) if m["direction"] == "out"]
        if is_new:
            self._store.add_timeline(awb, "NDR_RECEIVED", {"reason_code": ndr.get("reason_code"), "attempt_no": ndr.get("attempt_no")})

        ship = self._store.get_shipment(awb)
        assert ship is not None
        conv_id = f"conv_{uuid.uuid4().hex[:16]}"
        cfg = self._brands.for_brand(ship.get("brand"))
        lang = (ship.get("language") or "en")
        lang = cfg.reply_language(lang if lang in T.LANGS else "en")
        goal = REASON_GOAL.get(ndr.get("reason_code", ""), "reattempt")
        slots = {"goal": goal, "address": {}, "clarify": 0, "pin_fail": 0, "lm_asked": 0, "rev": {}, "last": {}}
        conv = self._store.create_conversation(conv_id, awb, "OPENED", lang)
        if api_key:
            self._keys[conv_id] = api_key
        self._store.add_timeline(awb, "CONVERSATION_OPENED", {"goal": goal, "language": lang})

        ctx = _Ctx(conv, ship, slots, lang, "OPENED")
        if ship["opted_out"]:
            ctx.state = "OPTED_OUT"
            self._store.add_timeline(awb, "SEND_BLOCKED_OPTOUT", {"at": "opening"})
        elif GOAL_ACTION.get(goal) and not cfg.allows(GOAL_ACTION[goal]):
            # The brand does not allow what this failure needs: ops handles it, the customer is not messaged.
            await self._handoff(ctx, "action_not_allowed", notify=False)
        else:
            today = self._today()
            await self._say(
                ctx, opening_key(ndr), name=(ship.get("customer_name") or "there").split()[0],
                brand=ndr.get("brand", ""), amount=int(ndr.get("cod_amount") or 0),
                days=", ".join(_fmt(d) for d in valid_dates(today)),
            )
            self._store.mark_first_contact(awb)
        self._save(ctx)
        return conv_id, ctx.outbound

    async def handle_message(self, conv_id: str, text: str) -> list[str]:
        """Process one customer message; returns the bot's replies after any TMS write-back finished."""
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if conv is None:
                raise KeyError(conv_id)
            ship = self._store.get_shipment(conv["awb"])
            assert ship is not None
            ctx = _Ctx(conv, ship, conv["slots"] or {}, conv.get("language") or "en", conv["state"])
            self._ensure_slots(ctx.slots)
            text = (text or "")[:MAX_MESSAGE_CHARS]
            try:
                self._store.add_message(conv_id, "in", "customer", text)
            except LimitExceeded:
                self._store.add_timeline(ctx.awb, "MESSAGE_CAP_REACHED")
                await self._handoff(ctx, "message_cap", notify=False)
                self._save(ctx)
                return []

            if is_stop(text):                                   # safety first, before any NLU
                self._store.add_timeline(ctx.awb, "CUSTOMER_MESSAGE", {"intent": "stop"})
                await self._opt_out(ctx)
                self._save(ctx)
                return ctx.outbound

            if ctx.conv["mode"] == "human" or ctx.state in _TERMINAL:
                self._store.add_timeline(ctx.awb, "CUSTOMER_MESSAGE", {"intent": "not_processed", "state": ctx.state})
                return []

            nlu = parse(text, self._today())
            if (
                nlu.intent == "unknown" and self._fallback
                and ctx.slots.get("goal") != "address"                 # address conversations never reach a model
                and ctx.slots.get("llm_calls", 0) < MAX_LLM_CALLS_PER_CONVERSATION
            ):
                ctx.slots["llm_calls"] = ctx.slots.get("llm_calls", 0) + 1
                context = {
                    "goal": ctx.slots.get("goal"), "state": ctx.state, "today": self._today().isoformat(),
                    "names": [ctx.ship.get("customer_name")],          # masked by the fallback before any call
                }
                try:
                    nlu = (await self._fallback(text, context)) or nlu
                except Exception as exc:                               # the rules' answer stands
                    log.error("llm fallback crashed", extra={"error": type(exc).__name__})
            self._update_language(ctx, text, nlu)
            self._store.add_timeline(ctx.awb, "CUSTOMER_MESSAGE", {"intent": nlu.intent, "language": ctx.lang})

            if ctx.state == "RESOLVED":
                if nlu.intent in {"provide_slot", "provide_address"} and ctx.ship.get("outcome") != "rto":
                    ctx.state = "COLLECTING"                    # customer changed their mind after resolution
                elif nlu.intent not in {"abuse"}:
                    await self._say(ctx, "resolved_ack")
                    self._save(ctx)
                    return ctx.outbound
            if ctx.state in {"OPENED", "REMINDED"}:
                ctx.state = "COLLECTING"

            await self._dispatch(ctx, nlu)
            self._save(ctx)
            return ctx.outbound

    async def send_reminder(self, conv_id: str) -> bool:
        """The single reminder after silence. Returns True if sent."""
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if not conv or conv["state"] != "OPENED" or conv["mode"] != "bot" or conv["reminder_sent_at"]:
                return False
            ship = self._store.get_shipment(conv["awb"])
            assert ship is not None
            if ship["opted_out"]:                               # opted out via another shipment: stop the timer picking it up
                self._store.update_conversation(conv_id, state="OPTED_OUT")
                return False
            ctx = _Ctx(conv, ship, conv["slots"] or {}, conv.get("language") or "en", "OPENED")
            await self._say(ctx, "reminder", name=(ship.get("customer_name") or "there").split()[0], brand=(ship.get("brand") or ""))
            if not ctx.outbound:
                return False
            ctx.state = "REMINDED"
            self._store.update_conversation(conv_id, state="REMINDED", reminder_sent_at=utcnow())
            self._store.add_timeline(ctx.awb, "REMINDER_SENT")
            return True

    async def handoff_unresponsive(self, conv_id: str) -> bool:
        """After the reminder with no reply: hand to ops without messaging the customer again."""
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if not conv or conv["state"] != "REMINDED" or conv["mode"] != "bot":
                return False
            ship = self._store.get_shipment(conv["awb"])
            assert ship is not None
            ctx = _Ctx(conv, ship, conv["slots"] or {}, conv.get("language") or "en", "REMINDED")
            await self._handoff(ctx, "no_reply", notify=False)
            self._save(ctx)
            return True

    # ------------------------------------------------------------- ops console (M5)

    async def takeover(self, conv_id: str) -> bool:
        """Ops takes the conversation: the bot goes silent (inbound messages are still recorded)."""
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if conv is None:
                raise OpsError("not_found")
            if conv["mode"] == "human":
                return False
            self._store.update_conversation(conv_id, mode="human")
            self._store.add_timeline(conv["awb"], "HUMAN_TAKEOVER")
            return True

    async def release(self, conv_id: str) -> bool:
        """Hand the conversation back to the bot. A conversation parked for ops resumes collecting."""
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if conv is None:
                raise OpsError("not_found")
            if conv["mode"] != "human":
                return False
            fields: dict[str, Any] = {"mode": "bot", "needs_attention": 0}
            if conv["state"] == "HANDED_TO_OPS":
                fields["state"] = "COLLECTING"
            self._store.update_conversation(conv_id, **fields)
            self._store.add_timeline(conv["awb"], "HUMAN_RELEASED")
            return True

    async def ops_message(self, conv_id: str, text: str) -> None:
        """Send a message to the customer as ops. Only in human mode, never to an opted-out customer,
        and never one that names a refund or discount (the same guard the bot's own messages pass)."""
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if conv is None:
                raise OpsError("not_found")
            if conv["mode"] != "human":
                raise OpsError("not_human")
            ship = self._store.get_shipment(conv["awb"])
            assert ship is not None
            if ship["opted_out"]:
                self._store.add_timeline(conv["awb"], "SEND_BLOCKED_OPTOUT", {"key": "ops_message"})
                raise OpsError("opted_out")
            if violates_no_promise(text):
                self._store.add_timeline(conv["awb"], "OPS_MESSAGE_BLOCKED")
                raise OpsError("blocked")
            try:
                self._store.add_message(conv_id, "out", "ops", text)
            except LimitExceeded:
                raise OpsError("cap") from None
            self._store.add_timeline(conv["awb"], "OPS_MESSAGE_SENT")

    async def clear_attention(self, conv_id: str) -> None:
        async with self._lock(conv_id):
            conv = self._store.get_conversation(conv_id)
            if conv is None:
                raise OpsError("not_found")
            self._store.update_conversation(conv_id, needs_attention=0)
            self._store.add_timeline(conv["awb"], "ATTENTION_CLEARED")

    async def redrive_outbox(self, limit: int = 20) -> dict[str, int]:
        """Re-send pending write-backs with their original idempotency keys (restart, outage, lost response).

        A conversation parked in WRITING resumes through the normal write path, so the customer gets the
        confirmation once the TMS accepts it. Other rows (opt-out flag, a write interrupted by a crash)
        are re-sent and the conversation is flagged for ops, because the customer was never told.
        """
        stats = {"redriven": 0, "completed": 0, "no_key": 0}
        for row in self._store.outbox_pending()[:limit]:
            conv_id = row["conversation_id"] or ""
            async with self._lock(conv_id):
                fresh = self._store.outbox_get(row["idempotency_key"])
                if not fresh or fresh["status"] != "pending":
                    continue                                    # settled while we waited for the lock
                conv = self._store.get_conversation(conv_id) if conv_id else None
                key = self._keys.get(conv_id) or self._default_key
                if not key:
                    stats["no_key"] += 1
                    if conv and not conv["needs_attention"]:
                        self._store.update_conversation(conv_id, needs_attention=1)
                        self._store.add_timeline(row["awb"], "TMS_WRITE_NO_KEY", {"action": row["action"]})
                    continue
                stats["redriven"] += 1
                if conv and conv["state"] == "WRITING" and conv["mode"] == "bot":
                    ship = self._store.get_shipment(conv["awb"])
                    assert ship is not None
                    ctx = _Ctx(conv, ship, conv["slots"] or {}, conv.get("language") or "en", "WRITING")
                    self._ensure_slots(ctx.slots)
                    await self._execute(ctx)
                    self._save(ctx)
                    if ctx.state != "WRITING":
                        stats["completed"] += 1
                else:
                    await self._redrive_row(row, key, conv)
        return stats

    async def _redrive_row(self, row: dict, key: str, conv: dict | None) -> None:
        awb, action = row["awb"], row["action"]
        try:
            async with self._tms_factory(key) as tms:
                res = await tms.write_back(self._store, row["conversation_id"] or "", awb, action, row["payload"])
        except Exception as exc:
            log.error("redrive crashed", extra={"action": action, "error": type(exc).__name__})
            return
        if res.applied:
            self._store.add_timeline(awb, "TMS_WRITE_OK", {"action": action, "status": res.status, "redriven": True})
            if conv and action != "opt_out":
                self._store.update_conversation(conv["id"], needs_attention=1)     # customer was never told
        elif res.status == "failed":
            self._store.add_timeline(awb, "TMS_WRITE_REJECTED", {"action": action, "code": res.code, "redriven": True})
            if conv:
                self._store.update_conversation(conv["id"], needs_attention=1)

    # ---------------------------------------------------------------- dispatch

    async def _dispatch(self, ctx: _Ctx, nlu: NluResult) -> None:
        intent = nlu.intent
        if intent == "abuse":
            ctx.state = "CLOSED"
            ctx.attention = True
            self._store.add_timeline(ctx.awb, "CLOSED_ABUSE")
            await self._say(ctx, "abuse_close")
            return
        if intent == "ask_discount":
            self._store.add_timeline(ctx.awb, "NO_PROMISE")
            await self._say(ctx, "no_promise")
            return
        if intent == "off_topic":
            self._store.add_timeline(ctx.awb, "REDIRECTED")
            key, kw = self._question(ctx)
            await self._say(ctx, key, prefix="redirect_prefix", **kw)
            return
        if ctx.state == "CONFIRMING":
            await self._on_confirming(ctx, nlu)
        else:
            await self._on_collecting(ctx, nlu)

    async def _on_collecting(self, ctx: _Ctx, nlu: NluResult) -> None:
        s, intent = ctx.slots, nlu.intent
        if intent == "unknown":
            await self._clarify(ctx)
            return
        s["clarify"] = 0
        if intent in {"not_ordered", "refuse"}:
            await self._propose(ctx, {"type": "rto", "reason": "customer_not_ordered" if intent == "not_ordered" else "customer_refused"})
        elif intent == "accept_prepaid":
            s["goal"] = "prepaid"
            await self._propose(ctx, {"type": "prepaid"})
        elif intent == "decline_prepaid":
            await self._to_reattempt(ctx)
        elif intent == "confirm":
            if s["goal"] == "prepaid":
                if nlu.source == "llm":                         # a model's reading never writes by itself
                    await self._propose(ctx, {"type": "prepaid"})
                else:
                    s["pending"] = {"type": "prepaid"}
                    await self._execute(ctx)
            elif s["goal"] == "refusal":
                await self._to_reattempt(ctx)
            else:
                await self._ask(ctx)
        elif intent == "deny":
            if s["goal"] == "prepaid":
                await self._to_reattempt(ctx)
            elif s["goal"] == "refusal":
                await self._propose(ctx, {"type": "rto", "reason": "customer_refused"})
            else:
                await self._say(ctx, "ask_refusal")
        elif intent == "provide_slot":
            self._merge_slot(ctx, nlu)
            if s["goal"] == "address":
                await self._progress_address(ctx)
            else:
                s["goal"] = "reattempt"
                await self._progress_reattempt(ctx)
        elif intent == "provide_address":
            s["goal"] = "address"
            bad = self._merge_address(ctx, nlu.address)
            await self._progress_address(ctx, bad)
        elif intent == "report_address_issue":
            s["goal"] = "address"
            await self._ask(ctx)
        else:
            await self._clarify(ctx)

    async def _on_confirming(self, ctx: _Ctx, nlu: NluResult) -> None:
        s, intent = ctx.slots, nlu.intent
        ptype = (s.get("pending") or {}).get("type")
        if intent == "confirm" and nlu.source == "llm":
            await self._clarify(ctx)                            # the write needs the customer's own, rule-verified yes
        elif intent == "confirm":
            await self._execute(ctx)
        elif intent in {"not_ordered", "refuse"}:
            if ptype == "rto" and nlu.source == "llm":
                await self._clarify(ctx)
            elif ptype == "rto":
                await self._execute(ctx)                        # customer insisted: do not fight
            else:
                await self._propose(ctx, {"type": "rto", "reason": "customer_not_ordered" if intent == "not_ordered" else "customer_refused"})
        elif intent in {"deny", "decline_prepaid"}:
            s["pending"] = None
            ctx.state = "COLLECTING"
            if ptype in {"rto", "prepaid"}:
                await self._to_reattempt(ctx)
            else:
                if ptype == "reattempt":
                    s.pop("date", None), s.pop("slot", None)
                key, kw = self._question(ctx)
                await self._say(ctx, key, prefix="confirm_no", **kw)
        elif intent == "provide_slot":
            self._merge_slot(ctx, nlu)
            if ptype == "address":
                await self._progress_address(ctx)
            else:
                s["pending"], s["goal"], ctx.state = None, "reattempt", "COLLECTING"
                await self._progress_reattempt(ctx)
        elif intent == "provide_address":
            s["pending"], s["goal"], ctx.state = None, "address", "COLLECTING"
            bad = self._merge_address(ctx, nlu.address)
            await self._progress_address(ctx, bad)
        elif intent == "accept_prepaid" and ptype != "prepaid":
            await self._propose(ctx, {"type": "prepaid"})
        else:
            await self._clarify(ctx)

    # ----------------------------------------------------------------- goals

    def _merge_slot(self, ctx: _Ctx, nlu: NluResult) -> None:
        if nlu.date:
            ctx.slots["date"] = nlu.date.isoformat()
            ctx.slots.pop("sunday_adjusted", None)
        if nlu.slot:
            ctx.slots["slot"] = nlu.slot

    def _merge_address(self, ctx: _Ctx, addr: Address | None) -> bool:
        """Merge extracted address fields. Returns True when a malformed (5-digit) pincode was given."""
        a = ctx.slots["address"]
        if not addr:
            return False
        if addr.line1:
            a["line1"] = addr.line1
        if addr.landmark:
            a["landmark"] = addr.landmark
        if addr.pincode:
            a["pincode"] = addr.pincode
        elif addr.invalid_pincode:
            a.pop("pincode", None)
            ctx.slots["pin_fail"] += 1
            return True
        return False

    async def _to_reattempt(self, ctx: _Ctx) -> None:
        s = ctx.slots
        s["goal"], s["pending"], ctx.state = "reattempt", None, "COLLECTING"
        await self._progress_reattempt(ctx)

    async def _progress_reattempt(self, ctx: _Ctx) -> None:
        s, today = ctx.slots, self._today()
        days = ", ".join(_fmt(d) for d in valid_dates(today))
        if s.get("date"):
            d = date.fromisoformat(s["date"])
            status = validate_reattempt_date(d, today)
            if status in {"past", "too_far"}:
                s.pop("date")
                await self._say(ctx, "date_invalid", days=days)
                return
            if status == "sunday":
                s["date"] = nearest_valid_date(d, today).isoformat()
                s["sunday_adjusted"] = True
        if not s.get("date") and not s.get("slot"):
            await self._say(ctx, "ask_day_slot", days=days)
        elif not s.get("date"):
            await self._say(ctx, "ask_day", days=days)
        elif not s.get("slot"):
            await self._say(ctx, "ask_slot")
        else:
            await self._propose(ctx, {"type": "reattempt", "date": s["date"], "slot": s["slot"]})

    async def _progress_address(self, ctx: _Ctx, bad_format: bool = False) -> None:
        s = ctx.slots
        a = s["address"]
        if bad_format:
            if s["pin_fail"] >= MAX_PIN_FAILS:
                await self._handoff(ctx, "pincode")
            else:
                self._store.add_timeline(ctx.awb, "PINCODE_REJECTED", {"reason": "format"})
                await self._say(ctx, "bad_pincode_format")
            return
        if not a.get("line1"):
            await self._say(ctx, "ask_line1" if any(a.values()) else "ask_address")
            return
        if not a.get("pincode"):
            await self._say(ctx, "ask_pincode")
            return
        if not a.get("landmark") and s["lm_asked"] < 1:
            s["lm_asked"] = 1
            await self._say(ctx, "ask_landmark")
            return
        if s.get("pin_ok") != a["pincode"]:
            client = self._client(ctx)
            if client is None:
                await self._handoff(ctx, "no_tms_key")
                return
            try:
                async with client as tms:
                    info = await tms.get_pincode(a["pincode"])
            except (TmsError, CircuitOpenError):
                await self._handoff(ctx, "tms_unavailable")
                return
            if not info.get("valid") or not info.get("serviceable"):
                reason = "pincode_invalid" if not info.get("valid") else "pincode_unserviceable"
                s["pin_fail"] += 1
                a.pop("pincode", None)
                self._store.add_timeline(ctx.awb, "PINCODE_REJECTED", {"reason": reason})
                if s["pin_fail"] >= MAX_PIN_FAILS:
                    await self._handoff(ctx, "pincode")
                else:
                    await self._say(ctx, reason)
                return
            s["pin_ok"] = a["pincode"]
        await self._propose(ctx, {"type": "address", **{k: a.get(k) for k in ("line1", "landmark", "pincode")}})

    async def _propose(self, ctx: _Ctx, pending: dict) -> None:
        """Move to CONFIRMING and read the structured outcome back to the customer."""
        action = PENDING_ACTION.get(pending["type"])
        if action and not self._cfg(ctx).allows(action):        # brand config (G2): this brand does not allow it
            self._store.add_timeline(ctx.awb, "ACTION_NOT_ALLOWED", {"action": action})
            await self._handoff(ctx, "action_not_allowed")
            return
        ctx.slots["pending"] = pending
        ctx.state = "CONFIRMING"
        key, kw = self._question(ctx)
        await self._say(ctx, key, **kw)

    async def _clarify(self, ctx: _Ctx) -> None:
        s = ctx.slots
        s["clarify"] += 1
        if s["clarify"] > MAX_CLARIFY:
            await self._handoff(ctx, "not_understood")
            return
        key, kw = self._question(ctx)
        await self._say(ctx, key, prefix="clarify_prefix", **kw)

    async def _ask(self, ctx: _Ctx) -> None:
        key, kw = self._question(ctx)
        await self._say(ctx, key, **kw)

    def _question(self, ctx: _Ctx) -> tuple[str, dict[str, Any]]:
        """The prompt that matches the current state; reused for clarifying and redirecting."""
        s, today = ctx.slots, self._today()
        days = ", ".join(_fmt(d) for d in valid_dates(today))
        pend = s.get("pending") or {}
        if ctx.state == "CONFIRMING" and pend:
            t = pend["type"]
            if t == "reattempt":
                key = "confirm_reattempt_sunday" if s.get("sunday_adjusted") else "confirm_reattempt"
                return key, {"date": _fmt(date.fromisoformat(pend["date"])), "slot": T.SLOT_NAMES[ctx.lang][pend["slot"]]}
            if t == "address":
                lm = T.render(ctx.lang, "landmark_part", landmark=pend["landmark"]) if pend.get("landmark") else ""
                return "confirm_address", {"line1": pend["line1"], "landmark_part": lm, "pincode": pend["pincode"]}
            return {"prepaid": "confirm_prepaid", "rto": "confirm_rto"}[t], {}
        goal = s.get("goal")
        if goal == "prepaid":
            return "ask_prepaid", {}
        if goal == "refusal":
            return "ask_refusal", {}
        if goal == "address":
            a = s["address"]
            if not a.get("line1"):
                return ("ask_line1" if any(a.values()) else "ask_address"), {}
            return ("ask_pincode" if not a.get("pincode") else "ask_landmark"), {}
        if not s.get("date") and not s.get("slot"):
            return "ask_day_slot", {"days": days}
        return ("ask_slot", {}) if s.get("date") else ("ask_day", {"days": days})

    # ------------------------------------------------------------- write-backs

    async def _execute(self, ctx: _Ctx) -> None:
        s = ctx.slots
        pend = s.get("pending") or {}
        ptype = pend.get("type")
        city = (ctx.ship.get("city") or "")
        if ptype == "reattempt":
            action, payload = "reattempt", {"date": pend["date"], "slot": pend["slot"], "note": "Scheduled via customer chat"}
        elif ptype == "address":
            action, payload = "address", {"line1": pend["line1"], "landmark": pend.get("landmark"), "city": city, "pincode": pend["pincode"]}
        elif ptype == "prepaid":
            action, payload = "payment_mode", {"mode": "prepaid"}
        elif ptype == "rto":
            action, payload = "rto", {"reason": pend.get("reason", "customer_refused")}
        else:
            await self._ask(ctx)
            return

        res = await self._write(ctx, action, payload)
        if res is not None and res.applied:
            self._store.add_timeline(ctx.awb, "TMS_WRITE_OK", {"action": action, "status": res.status, "attempts": res.attempts})
            await self._after_write(ctx, ptype, pend)
        elif res is not None and res.status == "failed" and res.code != "NOT_APPLIED":
            self._store.add_timeline(ctx.awb, "TMS_WRITE_REJECTED", {"action": action, "code": res.code})
            s["pending"], ctx.state = None, "COLLECTING"
            if ptype == "reattempt":
                s.pop("date", None), s.pop("slot", None)
            await self._say(ctx, "write_rejected")
        elif res is not None and res.status == "pending":
            first = ctx.state != "WRITING"                        # a timer retry must not repeat the notice
            ctx.state, ctx.attention = "WRITING", True            # outbox row is re-driven later with the same key
            if first:
                self._store.add_timeline(ctx.awb, "TMS_WRITE_PENDING", {"action": action, "code": res.code})
                await self._say(ctx, "write_pending")
        else:
            self._store.add_timeline(ctx.awb, "TMS_WRITE_FAILED", {"action": action, "code": getattr(res, "code", "NO_KEY")})
            await self._handoff(ctx, "write_failed")

    async def _write(self, ctx: _Ctx, action: str, payload: dict) -> WriteResult | None:
        client = self._client(ctx)
        if client is None:
            return None
        # A repeat of the same intent reuses the same key; a changed payload (customer changed their mind,
        # even back to an earlier value) gets a new revision and therefore a new key.
        s = ctx.slots
        canon = repr(sorted(payload.items()))
        if s["last"].get(action) != canon:
            s["last"][action] = canon
            s["rev"][action] = s["rev"].get(action, -1) + 1
        payload = {**payload, "_rev": s["rev"][action]}
        try:
            async with client as tms:
                return await tms.write_back(self._store, ctx.conv["id"], ctx.awb, action, payload)
        except Exception as exc:  # never leak details to the customer; the outbox row keeps the intent
            log.error("write_back crashed", extra={"action": action, "error": type(exc).__name__})
            return WriteResult("pending", "", code="CRASH")

    async def _after_write(self, ctx: _Ctx, ptype: str, pend: dict) -> None:
        s, awb = ctx.slots, ctx.awb
        s["pending"] = None
        if ptype == "reattempt":
            self._store.add_timeline(awb, "REATTEMPT_SCHEDULED", {"date": pend["date"], "slot": pend["slot"]})
            self._store.mark_resolved(awb, "reattempt")
            ctx.state = "RESOLVED"
            await self._say(ctx, "done_reattempt", date=_fmt(date.fromisoformat(pend["date"])), slot=T.SLOT_NAMES[ctx.lang][pend["slot"]])
        elif ptype == "address":
            self._store.add_timeline(awb, "ADDRESS_UPDATED", {"pincode": pend["pincode"]})
            self._store.mark_resolved(awb, "address_update")
            s["goal"], ctx.state = "reattempt", "COLLECTING"
            if s.get("date") and s.get("slot"):
                await self._say(ctx, "done_address_slot")
                await self._progress_reattempt(ctx)
            else:
                await self._say(ctx, "done_address", days=", ".join(_fmt(d) for d in valid_dates(self._today())))
        elif ptype == "prepaid":
            self._store.add_timeline(awb, "PAYMENT_SWITCHED", {"mode": "prepaid"})
            self._store.mark_resolved(awb, "prepaid")
            ctx.state = "RESOLVED"
            await self._say(ctx, "done_prepaid")
        elif ptype == "rto":
            self._store.add_timeline(awb, "RTO_CONFIRMED", {"reason": pend.get("reason")})
            self._store.mark_resolved(awb, "rto")
            ctx.state = "RESOLVED"
            await self._say(ctx, "done_rto")

    async def _opt_out(self, ctx: _Ctx) -> None:
        if ctx.state == "OPTED_OUT":
            return                                              # already confirmed once; send nothing more
        await self._say(ctx, "stop_ack", force=True)           # the one confirmation
        self._store.record_opt_out(ctx.ship["phone_hash"])
        ctx.state, ctx.slots["pending"] = "OPTED_OUT", None
        self._store.add_timeline(ctx.awb, "OPTED_OUT")
        res = await self._write(ctx, "opt_out", {})
        if res is None or not res.applied:
            ctx.attention = True                                # local opt-out holds; TMS flag is re-driven
            self._store.add_timeline(ctx.awb, "TMS_OPTOUT_PENDING")
        else:
            self._store.add_timeline(ctx.awb, "TMS_WRITE_OK", {"action": "opt_out", "status": res.status})

    async def _handoff(self, ctx: _Ctx, reason: str, notify: bool = True) -> None:
        ctx.state, ctx.attention = "HANDED_TO_OPS", True
        self._store.add_timeline(ctx.awb, "HANDED_TO_OPS", {"reason": reason})
        if notify:
            await self._say(ctx, "handoff")

    # ------------------------------------------------------------------- send

    async def _say(self, ctx: _Ctx, key: str, *, prefix: str | None = None, force: bool = False, **kw: Any) -> None:
        awb = ctx.awb
        if not force:
            fresh = self._store.get_shipment(awb) or ctx.ship
            if fresh["opted_out"]:
                self._store.add_timeline(awb, "SEND_BLOCKED_OPTOUT", {"key": key})
                return
            if ctx.conv["mode"] == "human":
                self._store.add_timeline(awb, "SEND_BLOCKED_HUMAN", {"key": key})
                return
        tone = self._cfg(ctx).tone
        text = T.render(ctx.lang, key, tone=tone, **kw)
        guard_kw = {k: ("x" if k in _USER_FIELDS else v) for k, v in kw.items()}
        guard_text = T.render(ctx.lang, key, tone=tone, **guard_kw)
        if prefix:
            lead = T.render(ctx.lang, prefix).rstrip() + " "
            text, guard_text = lead + text, lead + guard_text
        text, blocked = guard_outgoing(text, T.render(ctx.lang, "no_promise")) if _blocked(guard_text) else (text, False)
        if blocked:
            self._store.add_timeline(awb, "OUTPUT_BLOCKED", {"key": key})
        try:
            self._store.add_message(ctx.conv["id"], "out", "bot", text)
        except LimitExceeded:
            log.warning("outbound message cap reached", extra={"awb": awb})
            return
        self._store.add_timeline(awb, "REPLY_SENT", {"key": key})
        ctx.outbound.append(text)

    # ---------------------------------------------------------------- helpers

    def _client(self, ctx: _Ctx) -> TmsClient | None:
        key = self._keys.get(ctx.conv["id"]) or self._default_key
        return self._tms_factory(key) if key else None

    def _lock(self, conv_id: str) -> asyncio.Lock:
        return self._locks.setdefault(conv_id, asyncio.Lock())

    @staticmethod
    def _ensure_slots(slots: dict) -> None:
        for k, v in (("address", {}), ("clarify", 0), ("pin_fail", 0), ("lm_asked", 0), ("rev", {}), ("last", {}), ("goal", "reattempt")):
            slots.setdefault(k, v)

    def _cfg(self, ctx: _Ctx) -> BrandConfig:
        return self._brands.for_brand(ctx.ship.get("brand"))

    def _update_language(self, ctx: _Ctx, text: str, nlu: NluResult) -> None:
        if nlu.language != "en":
            ctx.lang = nlu.language
        elif ctx.lang != "en" and len(re.findall(r"[A-Za-z]+", text)) >= 3:
            ctx.lang = "en"                                     # short replies like "yes" never flip the language
        ctx.lang = self._cfg(ctx).reply_language(ctx.lang)      # replies stay within the brand's allowed languages

    def _save(self, ctx: _Ctx) -> None:
        self._store.update_conversation(
            ctx.conv["id"], state=ctx.state, language=ctx.lang, slots=ctx.slots,
            needs_attention=1 if (ctx.attention or ctx.conv.get("needs_attention")) else 0,
        )


def _blocked(text: str) -> bool:
    from .safety import violates_no_promise

    return violates_no_promise(text)
