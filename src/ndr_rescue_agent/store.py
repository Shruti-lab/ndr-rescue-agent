"""SQLite store (M4 base): shipments, conversations, messages, append-only timeline, outbox, llm_calls.

Design notes
- Stdlib sqlite3, one connection guarded by a lock. Calls are short; the TMS rate limit is the real ceiling.
- Phone numbers are never stored; only a hash (used for opt-out lookups). The NDR payload is
  stored with the phone removed.
- Timeline is append-only. Messages and conversations are bounded by input caps (see MAX_* below).
- Raw API keys are never stored.
"""

from __future__ import annotations

import json
import sqlite3
import statistics
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

MAX_MESSAGE_CHARS = 1000
MAX_MESSAGES_PER_CONVERSATION = 50

TERMINAL_STATES = {"RESOLVED", "CLOSED", "OPTED_OUT", "HANDED_TO_OPS", "HUMAN"}
# Outcomes that count as "rescued" (RTO and opt-out are resolved, not rescued).
RESCUE_OUTCOMES = {"reattempt", "address_update", "prepaid"}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS shipments (
    awb TEXT PRIMARY KEY,
    ndr_id TEXT NOT NULL UNIQUE,
    brand TEXT,
    reason_code TEXT,
    attempt_no INTEGER,
    cod_amount REAL,
    customer_name TEXT,
    phone_hash TEXT,
    language TEXT,
    city TEXT,
    ndr_json TEXT,
    opted_out INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'open',
    outcome TEXT,
    ndr_at TEXT,
    first_contact_at TEXT,
    resolved_at TEXT,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_shipments_phone ON shipments(phone_hash);

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    awb TEXT NOT NULL REFERENCES shipments(awb),
    state TEXT NOT NULL,
    language TEXT,
    mode TEXT NOT NULL DEFAULT 'bot',
    slots TEXT NOT NULL DEFAULT '{}',
    needs_attention INTEGER NOT NULL DEFAULT 0,
    reminder_sent_at TEXT,
    last_inbound_at TEXT,
    last_outbound_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_conversations_awb ON conversations(awb);
CREATE INDEX IF NOT EXISTS ix_conversations_state ON conversations(state);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL REFERENCES conversations(id),
    direction TEXT NOT NULL CHECK (direction IN ('in', 'out')),
    sender TEXT NOT NULL CHECK (sender IN ('customer', 'bot', 'ops')),
    text TEXT NOT NULL,
    at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_conv ON messages(conversation_id, id);

CREATE TABLE IF NOT EXISTS timeline (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    awb TEXT NOT NULL,
    at TEXT NOT NULL,
    event TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_timeline_awb ON timeline(awb, id);

CREATE TABLE IF NOT EXISTS outbox (
    idempotency_key TEXT PRIMARY KEY,
    awb TEXT NOT NULL,
    conversation_id TEXT,
    action TEXT NOT NULL,
    payload TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'done', 'failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_outbox_status ON outbox(status);

CREATE TABLE IF NOT EXISTS opt_outs (
    phone_hash TEXT PRIMARY KEY,
    at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS llm_calls (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    at TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    tokens_in INTEGER NOT NULL DEFAULT 0,
    tokens_out INTEGER NOT NULL DEFAULT 0,
    cost_inr REAL NOT NULL DEFAULT 0
);
"""

_CONVERSATION_FIELDS = {
    "state", "language", "mode", "slots", "needs_attention",
    "reminder_sent_at", "last_inbound_at", "last_outbound_at",
}
_SHIPMENT_FIELDS = {
    "language", "opted_out", "status", "outcome", "first_contact_at", "resolved_at",
}


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class LimitExceeded(Exception):
    """Raised when an input cap is hit (message count per conversation)."""


class Store:
    def __init__(self, path: str = "var/ndr_agent.db") -> None:
        if path != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.path = path
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._init()

    # ------------------------------------------------------------------ setup

    def _init(self) -> None:
        with self._lock:
            # auto_vacuum must be set before the first table is created.
            self._db.execute("PRAGMA auto_vacuum=INCREMENTAL")
            self._db.execute("PRAGMA journal_mode=WAL")
            self._db.execute("PRAGMA synchronous=NORMAL")
            self._db.execute("PRAGMA foreign_keys=ON")
            self._db.execute("PRAGMA busy_timeout=5000")
            self._db.execute("PRAGMA journal_size_limit=8388608")
            self._db.executescript(_SCHEMA)

    def close(self) -> None:
        with self._lock:
            self._db.close()

    def _one(self, sql: str, params: tuple = ()) -> dict | None:
        with self._lock:
            row = self._db.execute(sql, params).fetchone()
        return dict(row) if row else None

    def _all(self, sql: str, params: tuple = ()) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._db.execute(sql, params).fetchall()]

    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            return self._db.execute(sql, params)

    # -------------------------------------------------------------- shipments

    def upsert_shipment(self, ndr: dict[str, Any], phone_hash: str) -> bool:
        """Insert an NDR keyed by ndr_id. Returns True if new, False if already known.

        Re-reads of the same page (retries, shifted windows, webhook plus poll) never duplicate.
        """
        customer = ndr.get("customer") or {}
        address = ndr.get("address") or {}
        safe = {**ndr, "customer": {k: v for k, v in customer.items() if k != "phone"}}
        with self._lock:
            cur = self._db.execute(
                """INSERT OR IGNORE INTO shipments
                   (awb, ndr_id, brand, reason_code, attempt_no, cod_amount, customer_name, phone_hash,
                    language, city, ndr_json, opted_out, ndr_at, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    ndr["awb"], ndr["ndr_id"], ndr.get("brand"), ndr.get("reason_code"), ndr.get("attempt_no"),
                    ndr.get("cod_amount"), customer.get("name"), phone_hash, customer.get("preferred_language"),
                    address.get("city"), json.dumps(safe, ensure_ascii=False),
                    1 if self.is_opted_out(phone_hash) else 0, ndr.get("attempted_at"), utcnow(),
                ),
            )
            return cur.rowcount == 1

    def get_shipment(self, awb: str) -> dict | None:
        row = self._one("SELECT * FROM shipments WHERE awb=?", (awb,))
        if row and row.get("ndr_json"):
            row["ndr"] = json.loads(row["ndr_json"])
        return row

    def update_shipment(self, awb: str, **fields: Any) -> None:
        self._update("shipments", "awb", awb, fields, _SHIPMENT_FIELDS)

    def mark_resolved(self, awb: str, outcome: str) -> None:
        """First resolution wins; resolved_at is never overwritten."""
        self._exec(
            "UPDATE shipments SET outcome=?, status='resolved', resolved_at=? WHERE awb=? AND resolved_at IS NULL",
            (outcome, utcnow(), awb),
        )

    def mark_first_contact(self, awb: str) -> None:
        self._exec("UPDATE shipments SET first_contact_at=? WHERE awb=? AND first_contact_at IS NULL", (utcnow(), awb))

    # --------------------------------------------------------------- opt-outs

    def record_opt_out(self, phone_hash: str) -> None:
        with self._lock:
            self._db.execute("INSERT OR IGNORE INTO opt_outs(phone_hash, at) VALUES (?,?)", (phone_hash, utcnow()))
            # Opt-out is keyed on the phone, so every shipment of that customer is blocked.
            self._db.execute("UPDATE shipments SET opted_out=1 WHERE phone_hash=?", (phone_hash,))

    def is_opted_out(self, phone_hash: str) -> bool:
        return self._one("SELECT 1 AS x FROM opt_outs WHERE phone_hash=?", (phone_hash,)) is not None

    # ---------------------------------------------------------- conversations

    def create_conversation(self, conv_id: str, awb: str, state: str, language: str | None) -> dict:
        now = utcnow()
        self._exec(
            "INSERT INTO conversations (id, awb, state, language, created_at, updated_at) VALUES (?,?,?,?,?,?)",
            (conv_id, awb, state, language, now, now),
        )
        return self.get_conversation(conv_id)  # type: ignore[return-value]

    def get_conversation(self, conv_id: str) -> dict | None:
        row = self._one("SELECT * FROM conversations WHERE id=?", (conv_id,))
        if row:
            row["slots"] = json.loads(row["slots"] or "{}")
        return row

    def latest_conversation_for_awb(self, awb: str) -> dict | None:
        row = self._one("SELECT id FROM conversations WHERE awb=? ORDER BY created_at DESC LIMIT 1", (awb,))
        return self.get_conversation(row["id"]) if row else None

    def update_conversation(self, conv_id: str, **fields: Any) -> None:
        if "slots" in fields and not isinstance(fields["slots"], str):
            fields["slots"] = json.dumps(fields["slots"], ensure_ascii=False)
        self._update("conversations", "id", conv_id, fields, _CONVERSATION_FIELDS, touch=True)

    def brands(self) -> list[str]:
        return [r["brand"] for r in self._all("SELECT DISTINCT brand FROM shipments WHERE brand IS NOT NULL ORDER BY brand")]

    def list_conversations(
        self,
        *,
        awb_prefix: str | None = None,
        brand: str | None = None,
        reason_code: str | None = None,
        state: str | None = None,
        language: str | None = None,
        needs_attention: bool | None = None,
        limit: int = 100,
        offset: int = 0,
    ) -> list[dict]:
        where, params = [], []
        for col, val in (("s.brand", brand), ("s.reason_code", reason_code), ("c.state", state), ("c.language", language)):
            if val:
                where.append(f"{col}=?")
                params.append(val)
        if awb_prefix:  # substr compare, not LIKE: "_" and "%" in an AWB must not act as wildcards
            where.append("substr(c.awb, 1, ?)=?")
            params += [len(awb_prefix), awb_prefix]
        if needs_attention is not None:
            where.append("c.needs_attention=?")
            params.append(1 if needs_attention else 0)
        clause = ("WHERE " + " AND ".join(where)) if where else ""
        limit = max(1, min(int(limit), 500))
        return self._all(
            f"""SELECT c.id, c.awb, c.state, c.language, c.mode, c.needs_attention, c.created_at, c.updated_at,
                       s.brand, s.reason_code, s.customer_name, s.city, s.outcome, s.opted_out
                FROM conversations c JOIN shipments s ON s.awb=c.awb
                {clause} ORDER BY c.updated_at DESC LIMIT ? OFFSET ?""",  # nosec B608
            (*params, limit, max(0, int(offset))),
        )

    def conversations_due(self, now_iso: str, *, reminder_before: str, handoff_before: str) -> dict[str, list[dict]]:
        """Conversations awaiting a reminder or a handoff, for the timer loop (bot mode, not terminal)."""
        reminder = self._all(
            """SELECT id, awb FROM conversations
               WHERE mode='bot' AND state='OPENED' AND reminder_sent_at IS NULL
                 AND COALESCE(last_inbound_at, '') = '' AND last_outbound_at <= ?""",
            (reminder_before,),
        )
        handoff = self._all(
            """SELECT id, awb FROM conversations
               WHERE mode='bot' AND state='REMINDED' AND reminder_sent_at <= ?
                 AND (last_inbound_at IS NULL OR last_inbound_at < reminder_sent_at)""",
            (handoff_before,),
        )
        return {"reminder": reminder, "handoff": handoff}

    # --------------------------------------------------------------- messages

    def add_message(self, conv_id: str, direction: str, sender: str, text: str) -> int:
        """Append a message. Text is truncated; the per-conversation count is capped."""
        text = (text or "")[:MAX_MESSAGE_CHARS]
        with self._lock:
            n = self._db.execute("SELECT COUNT(*) FROM messages WHERE conversation_id=?", (conv_id,)).fetchone()[0]
            if n >= MAX_MESSAGES_PER_CONVERSATION:
                raise LimitExceeded("message cap reached")
            now = utcnow()
            cur = self._db.execute(
                "INSERT INTO messages (conversation_id, direction, sender, text, at) VALUES (?,?,?,?,?)",
                (conv_id, direction, sender, text, now),
            )
            col = "last_inbound_at" if direction == "in" else "last_outbound_at"
            self._db.execute(f"UPDATE conversations SET {col}=?, updated_at=? WHERE id=?", (now, now, conv_id))  # nosec B608
            return int(cur.lastrowid)

    def get_messages(self, conv_id: str, after_id: int = 0) -> list[dict]:
        return self._all(
            "SELECT id, direction, sender, text, at FROM messages WHERE conversation_id=? AND id>? ORDER BY id",
            (conv_id, after_id),
        )

    # --------------------------------------------------------------- timeline

    def add_timeline(self, awb: str, event: str, detail: dict | None = None) -> int:
        cur = self._exec(
            "INSERT INTO timeline (awb, at, event, detail) VALUES (?,?,?,?)",
            (awb, utcnow(), event, json.dumps(detail or {}, ensure_ascii=False, default=str)),
        )
        return int(cur.lastrowid)

    def get_timeline(self, awb: str, after_id: int = 0) -> list[dict]:
        rows = self._all("SELECT id, at, event, detail FROM timeline WHERE awb=? AND id>? ORDER BY id", (awb, after_id))
        for r in rows:
            r["detail"] = json.loads(r["detail"])
        return rows

    # ----------------------------------------------------------------- outbox

    def outbox_insert(self, key: str, awb: str, action: str, payload: dict, conversation_id: str | None = None) -> bool:
        """Record the intent before any network call. Returns True if new; an existing key is reused as is."""
        now = utcnow()
        cur = self._exec(
            """INSERT OR IGNORE INTO outbox
               (idempotency_key, awb, conversation_id, action, payload, created_at, updated_at)
               VALUES (?,?,?,?,?,?,?)""",
            (key, awb, conversation_id, action, json.dumps(payload, sort_keys=True, ensure_ascii=False), now, now),
        )
        return cur.rowcount == 1

    def outbox_get(self, key: str) -> dict | None:
        row = self._one("SELECT * FROM outbox WHERE idempotency_key=?", (key,))
        if row:
            row["payload"] = json.loads(row["payload"])
        return row

    def outbox_update(self, key: str, *, status: str | None = None, add_attempts: int = 0, last_error: str | None = None) -> None:
        # A row that is already 'done' is never moved back, so a late retry cannot undo success.
        self._exec(
            """UPDATE outbox SET status=COALESCE(?, status), attempts=attempts+?, last_error=?, updated_at=?
               WHERE idempotency_key=? AND status != 'done'""",
            (status, add_attempts, (last_error or "")[:200] or None, utcnow(), key),
        )

    def outbox_pending(self) -> list[dict]:
        rows = self._all("SELECT * FROM outbox WHERE status='pending' ORDER BY created_at")
        for r in rows:
            r["payload"] = json.loads(r["payload"])
        return rows

    # -------------------------------------------------------------- llm calls

    def record_llm_call(self, payload_hash: str, tokens_in: int, tokens_out: int, cost_inr: float) -> None:
        self._exec(
            "INSERT INTO llm_calls (at, payload_hash, tokens_in, tokens_out, cost_inr) VALUES (?,?,?,?,?)",
            (utcnow(), payload_hash, tokens_in, tokens_out, cost_inr),
        )

    # ---------------------------------------------------------------- metrics

    def metrics(self, brand: str | None = None) -> dict[str, Any]:
        where, params = ("WHERE s.brand=?", (brand,)) if brand else ("", ())
        rows = self._all(
            f"""SELECT s.outcome, s.first_contact_at, s.resolved_at, s.ndr_at, s.created_at, s.opted_out, s.status
                FROM shipments s {where}""",  # nosec B608
            params,
        )
        contacted = [r for r in rows if r["first_contact_at"]]
        resolved = [r for r in contacted if r["resolved_at"]]
        rescued = [r for r in resolved if r["outcome"] in RESCUE_OUTCOMES]
        durations = [d for d in (_minutes_between(r["first_contact_at"], r["resolved_at"]) for r in resolved) if d is not None]
        llm = self._one("SELECT COALESCE(SUM(cost_inr),0) AS c, COUNT(*) AS n FROM llm_calls") or {"c": 0, "n": 0}
        n_contacted = len(contacted)
        return {
            "total_ndrs": len(rows),
            "contacted": n_contacted,
            "resolved": len(resolved),
            "rescued": len(rescued),
            "rescued_pct": round(100 * len(rescued) / n_contacted, 1) if n_contacted else 0.0,
            "rto_confirmed": sum(1 for r in resolved if r["outcome"] == "rto"),
            "opted_out": sum(1 for r in rows if r["opted_out"]),
            "median_minutes_to_resolve": round(statistics.median(durations), 1) if durations else None,
            "llm_calls": llm["n"],
            "llm_cost_inr": round(llm["c"], 4),
            "cost_per_rescued_inr": round(llm["c"] / len(rescued), 4) if rescued else None,
            "needs_attention": (self._one("SELECT COUNT(*) AS n FROM conversations WHERE needs_attention=1") or {"n": 0})["n"],
        }

    # -------------------------------------------------------------- retention

    def purge(self, *, older_than_days: int = 90, outbox_done_days: int = 7) -> dict[str, int]:
        """Delete message text and finished outbox rows past retention, then return pages to the OS.

        Timeline rows are kept for 90 days as well (matches log retention); aggregate shipment rows stay,
        so metrics survive. Only closed conversations are purged.
        """
        cutoff = (datetime.now(timezone.utc) - timedelta(days=older_than_days)).isoformat()
        outbox_cutoff = (datetime.now(timezone.utc) - timedelta(days=outbox_done_days)).isoformat()
        with self._lock:
            closed = "SELECT id FROM conversations WHERE updated_at < ? AND state IN ('RESOLVED','CLOSED','OPTED_OUT')"
            m = self._db.execute(f"DELETE FROM messages WHERE conversation_id IN ({closed})", (cutoff,)).rowcount  # nosec B608
            t = self._db.execute("DELETE FROM timeline WHERE at < ?", (cutoff,)).rowcount
            o = self._db.execute("DELETE FROM outbox WHERE status='done' AND updated_at < ?", (outbox_cutoff,)).rowcount
            l = self._db.execute("DELETE FROM llm_calls WHERE at < ?", (cutoff,)).rowcount
            self._db.execute("PRAGMA incremental_vacuum")
        return {"messages": m, "timeline": t, "outbox": o, "llm_calls": l}

    def size_bytes(self) -> int:
        if self.path == ":memory:":
            return 0
        p = Path(self.path)
        return sum(f.stat().st_size for f in (p, Path(f"{self.path}-wal")) if f.exists())

    # --------------------------------------------------------------- internal

    def _update(self, table: str, key_col: str, key: str, fields: dict, allowed: set[str], touch: bool = False) -> None:
        bad = set(fields) - allowed
        if bad:
            raise ValueError(f"fields not updatable: {sorted(bad)}")
        if not fields and not touch:
            return
        sets = [f"{k}=?" for k in fields]
        params = list(fields.values())
        if touch:
            sets.append("updated_at=?")
            params.append(utcnow())
        self._exec(f"UPDATE {table} SET {', '.join(sets)} WHERE {key_col}=?", (*params, key))  # nosec B608


def _minutes_between(a: str | None, b: str | None) -> float | None:
    if not a or not b:
        return None
    try:
        return (datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds() / 60
    except ValueError:
        return None
