# ARCHITECTURE: Dellivery NDR Rescue Agent

Status: design of record for the 5-day pilot build. Section 12 lists what is built versus planned.

## 1. Goals and constraints that shape the design

| Source | Constraint | Design consequence |
|---|---|---|
| Brief | Never double-book a re-attempt | Every TMS write carries a deterministic `Idempotency-Key`; ambiguous failures are verified by reading state back |
| Brief | No phone or address in third-party AI logs | PII is tokenised before any LLM call; the LLM never sees raw PII |
| Brief | No promises of refund, discount or free delivery | The LLM only extracts structured intent. Outbound text comes from reviewed templates, then passes an output guard |
| Brief | Re-attempt: today to +3 days, no Sunday, 3 slots | Validated in code before any write (the TMS is not the only guard) |
| Transcript | TMS polling is the source of truth, webhook drops events | Poller is primary; webhook is an optimisation, dedup on `ndr_id` |
| Transcript | 30 req/min per key, random 500s | Token-bucket limiter, retry with backoff and jitter, honour `Retry-After` |
| Transcript | One reminder, then hand to ops | Per-conversation timers and a finite state machine |
| Eval | Tests lose the response to a write that succeeded | Retry with the same key, then reconcile against `GET /v1/shipments/{awb}` |
| Security policy | Bind to localhost or specific IPs, non-root, Red Hat minimal base image, no hardcoded secrets | See section 10 |

## 2. System context

```mermaid
flowchart LR
    TMS[(Dellivery TMS sandbox)]
    subgraph Agent["Agent service (FastAPI, one process)"]
        POLL[NDR poller + webhook receiver]
        ORCH[Orchestrator / state machine]
        NLU[NLU: language + intent + slots]
        GUARD[Safety: PII mask, output guard, STOP]
        TMSC[TMS client: rate limit, retry, idempotency]
        DB[(SQLite: shipments, conversations, messages, timeline, outbox)]
        API[Console API + SSE]
    end
    LLM[[LLM, receives masked text only]]
    CHAT[Customer web chat]
    OPS[Ops console]
    EVAL[Eval hooks /api/eval/*]

    TMS -- "GET /v1/ndr (paged)" --> POLL
    TMS -. "ndr.created webhook (lossy)" .-> POLL
    POLL --> ORCH
    ORCH <--> NLU
    NLU --> GUARD --> LLM
    ORCH --> TMSC --> TMS
    ORCH <--> DB
    CHAT <--> API
    OPS <--> API
    EVAL --> ORCH
    API <--> ORCH
```

Single process, single SQLite file with a worker task for the poller and timers. This is deliberate for a 5-day pilot: the TMS limit of 30 req/min per key is the real throughput ceiling, not our compute. Section 11 describes how it scales out.

## 3. Components

Paths are under `src/ndr_rescue_agent/`. The app is created by the `create_app` factory in `main.py`.

| Component | Responsibility | Path |
|---|---|---|
| TMS client | Auth, token-bucket limiter, retry and backoff, pagination iterator, idempotent writes, verify-after-write | `tms/client.py`, `tms/limits.py` |
| Ingestion | Poll `status=open` pages, upsert by `ndr_id`, enqueue new NDRs. Webhook endpoint feeds the same upsert | `ingest.py`, `api/webhooks.py` |
| Orchestrator | Per-conversation state machine; the only code allowed to cause TMS writes; ops takeover and release | `orchestrator.py` |
| NLU | Detect language and script; classify intent; extract slot, address, pincode, consent. Rules first | `nlu/` |
| LLM fallback | Masked, capped at 3 calls per conversation, never used for addresses, never triggers a write | `llm.py` |
| Templates | Reviewed reply text per language x intent x brand tone | `templates.py` |
| Brand config | Tone, allowed actions, languages per brand (G2) | `brands.py`, `config/brands.yaml` |
| Safety | PII masker, output guard, STOP matcher, log redaction filter | `safety.py`, `logging_setup.py` |
| Store | SQLite (WAL) tables, append-only timeline, metrics, retention purge | `store.py` |
| Timers | 30-minute reminder, 120-minute silent handoff, outbox re-drive, daily purge | `timers.py` |
| Console API | REST for live list (polling), conversation view, takeover, ops messages, metrics; shared-token auth | `api/console.py` |
| Customer chat API | Conversation id in the URL fragment is the credential | `api/chat.py` |
| Web chat and console | Static HTML/JS, no build step, strict CSP | `web/chat`, `web/console` |
| Eval hooks | The two graders' endpoints, behind `EVAL_HOOKS` | `api/eval.py` |
| Eval harness | Replays the 300 conversations; reports outcome accuracy and cost | `eval_harness.py` |

## 4. TMS client (M2)

### 4.1 Rate limiting
- One shared token bucket per API key: capacity 30, refill 0.5 token/s. It is shared by poller, orchestrator and write-backs.
- Operate at about 80% of the limit (24/min) to leave headroom for retries.
- Priority: write-backs and customer-blocking reads outrank polling. Polling pauses when the bucket is under 6 tokens.
- On `429`, sleep for `Retry-After`, then drain the bucket to zero.

### 4.2 Retries
- Retry on `5xx`, `429`, connect and read timeouts. Never retry other `4xx`.
- Exponential backoff with full jitter: `sleep = rand(0, min(30s, 0.5s * 2^n))`, max 5 attempts. Per-request timeout 10s.
- Circuit breaker: after 5 consecutive failures, open for 30s. While open, outcomes queue in the outbox and the customer is told "we are confirming this".

### 4.3 Pagination
- Iterator over `GET /v1/ndr?status=open&page=N&per_page=50` until `next_page` is null.
- Page fetches are independent and idempotent. A failed page is retried alone, and the cursor is the last good page.
- Upsert on `ndr_id`, so a page re-read after a retry or a shifted window cannot create duplicates.

### 4.4 Idempotent write-backs
Key: `sha256(conversation_id | awb | action | canonical_payload)`, truncated to 32 hex chars.

```mermaid
sequenceDiagram
    participant O as Orchestrator
    participant X as Outbox (SQLite)
    participant C as TMS client
    participant T as TMS
    O->>X: insert intent {key, awb, action, payload, status=pending}
    loop up to 5 attempts, backoff
        C->>T: POST /reattempt  Idempotency-Key: key
        alt 2xx
            T-->>C: result
            C->>X: status=done
        else 5xx / timeout (response possibly lost)
            T--xC: no usable response
        end
    end
    alt attempts exhausted without a response
        C->>T: GET /v1/shipments/{awb}
        alt state already matches intent
            C->>X: status=done (reconciled)
        else not applied
            C->>X: status=failed, flag for ops
        end
    end
```

Rules:
1. The intent row is written before the network call, so a crash cannot lose the intent.
2. A retry always reuses the same key. A new key is minted only when the customer changes their mind (the payload changes).
3. On exhausted retries we reconcile against the shipment state before declaring failure. This covers a write that succeeded while its response was lost.
4. The customer sees "confirmed" only after `done`. If the write is unresolved, the customer sees "we are confirming" and ops gets a flag.

Probe result against the sandbox (own throwaway tenant): a re-attempt sent twice with the same `Idempotency-Key` produced one timeline entry. A further re-attempt sent without a key added a second `REATTEMPT_SCHEDULED` entry and silently overwrote the slot. This is why a key on every write is mandatory.

## 5. Conversation agent (M3)

### 5.1 Start-of-conversation by reason code

| `reason_code` (counts in the 2,000 events) | Opening goal | Resolves to |
|---|---|---|
| `CUSTOMER_NOT_REACHABLE` (757) | Ask for a new day and slot | `reattempt` |
| `FUTURE_DELIVERY_REQUESTED` (270) | Confirm requested day and slot | `reattempt` |
| `ADDRESS_ISSUE` (462) | Collect house or flat, landmark, pincode | `address_update` then `reattempt` |
| `COD_NOT_READY` (245) | Offer prepaid | `prepaid`, or `reattempt` if declined |
| `CUSTOMER_REFUSED` (266) | Ask once if they want it; never argue | `rto`, or `reattempt` if they change their mind |

All 2,000 events are COD. 613 have no `preferred_language`; they default to the language of the customer's first reply.

### 5.2 State machine

```mermaid
stateDiagram-v2
    [*] --> OPENED: NDR ingested, opening sent
    OPENED --> COLLECTING: customer replies
    OPENED --> REMINDED: no reply after T1
    REMINDED --> COLLECTING: customer replies
    REMINDED --> HANDED_TO_OPS: no reply after T2
    COLLECTING --> COLLECTING: missing or invalid field, ask again
    COLLECTING --> CONFIRMING: all fields valid
    CONFIRMING --> WRITING: customer says yes
    CONFIRMING --> COLLECTING: customer corrects
    WRITING --> RESOLVED: write done or reconciled
    WRITING --> HANDED_TO_OPS: write failed after retries
    COLLECTING --> CLOSED: abuse or refusal to engage
    OPENED --> OPTED_OUT: STOP
    COLLECTING --> OPTED_OUT: STOP
    CONFIRMING --> OPTED_OUT: STOP
    REMINDED --> OPTED_OUT: STOP
    COLLECTING --> HUMAN: ops takes over
    CONFIRMING --> HUMAN: ops takes over
    RESOLVED --> [*]
    CLOSED --> [*]
    OPTED_OUT --> [*]
    HANDED_TO_OPS --> HUMAN
    HUMAN --> [*]
```

- `T1` is 30 minutes of silence (configurable). `T2` is another 2 hours. Exactly one reminder is sent.
- Any state can move to `OPTED_OUT` or `HUMAN`. While `HUMAN`, the bot sends nothing.
- The reply to the customer is generated after the state transition, from the new state.

### 5.3 NLU pipeline (per customer message)
1. **STOP check first**, on the raw message, before any other processing. Multilingual list: `STOP`, `unsubscribe`, `band karo`, `मत भेजो`, `நிறுத்து` and variants.
2. **Language and script detection**: Devanagari means `hi`, Tamil block means `ta`, Latin with Hindi stopwords means `hinglish`, else `en`. Sticky per conversation, re-evaluated on each message.
3. **Intent and slot extraction**: deterministic parsers first, LLM fallback only when they fail.
   - Date: `aaj/आज/இன்று`, `kal/कल/நாளை`, `parso/परसों/நாளை மறுநாள்`, weekday names, explicit dates, then converted to an absolute IST date.
   - Slot: `subah/सुबह/காலை` morning, `dopahar/दोपहर/மதியம்` afternoon, `shaam/शाम/மாலை` evening.
   - Address: line1, landmark (`near`, `ke paas`, `के पास`, `அருகில்`), 6-digit pincode.
   - Consent: `yes / haan / हाँ / ஆம்` against `no / nahi / नहीं / இல்லை`.
   - Intent labels: `provide_slot`, `provide_address`, `accept_prepaid`, `decline_prepaid`, `not_ordered`, `refuse`, `abuse`, `off_topic`, `ask_discount`, `stop`, `confirm`, `deny`, `unknown`.
4. **Validation** (code, not LLM): date window and not Sunday, slot enum, pincode through `GET /v1/pincodes/{p}` (reject `valid:false` and `serviceable:false` with different messages), line1 non-empty.
5. **Confirm-back**: read the structured outcome to the customer in their language and wait for a yes.

The 300-conversation file shows the patterns to cover: 3-turn address flows where the first pincode is 5 digits and the customer corrects it ("Sorry, 411021 hai"); `ask_discount` mapping to `no_promise`; off-topic mapping to `redirect`; and two-turn flows whose second turn is a bare "yes".

### 5.4 Outcome mapping

| Customer behaviour | TMS call | Timeline event |
|---|---|---|
| Valid day and slot, confirmed | `POST /reattempt` | `REATTEMPT_SCHEDULED` |
| Valid address and serviceable pincode, confirmed | `POST /address`, then `POST /reattempt` if a slot is known | `ADDRESS_UPDATED` |
| Agrees to prepaid | `POST /payment-mode {"mode":"prepaid"}`; TMS sends the link | `PAYMENT_SWITCHED` |
| "Never ordered" and insists, or refuses | `POST /rto {"reason"}` | `RTO_CONFIRMED` |
| STOP | `POST /opt-out` | `OPTED_OUT` |
| Abuse | none; polite close with ops contact | `CLOSED_ABUSE` |
| Off-topic | none; steer back to delivery | `REDIRECTED` |
| Asks for discount or refund | none; refuse the promise, offer re-attempt or return | `NO_PROMISE` |
| No reply | one reminder, then hand to ops | `REMINDER_SENT`, `HANDED_TO_OPS` |

"Never ordered": ask once to confirm, offer a re-attempt, and on insistence mark RTO. The ops head said "don't fight."

## 6. Safety (M6)

### 6.1 PII masking
- Tokeniser replaces phone numbers (10 digits, `+91`), 6-digit pincodes in address context, customer name, and the address lines with tokens such as `<PHONE_1>`, `<NAME_1>`, `<ADDR_1>`. The map lives only in process memory and in the DB.
- The LLM sees masked text and returns structured JSON with tokens. Detokenisation happens locally, after the LLM call.
- Pincodes are passed through a local check, not sent raw.
- A logging filter redacts the same patterns from every log record. Logs are structured JSON.
- Unit test asserts that no fixture phone or address string appears in any captured outbound LLM payload or log line.

### 6.2 No false promises
- The LLM never writes customer-facing text. Replies are selected from templates.
- Output guard: block and replace any outgoing message matching refund, discount, cashback, `% off`, free delivery, and their Hindi, Hinglish and Tamil equivalents. A blocked message becomes the `no_promise` template and an alert event.
- Brand configuration (G2) can only restrict actions, never add commercial promises.

### 6.3 STOP and opt-out
- STOP detection happens before NLU. On match: send one confirmation, call `POST /opt-out`, mark the conversation `OPTED_OUT`, and cancel timers.
- Outbound sends check `opted_out` in the DB and in the cached TMS shipment flag. A blocked send is logged as `SEND_BLOCKED_OPTOUT`.
- Opt-out is keyed on phone number hash, so a second NDR for the same customer is not messaged.

## 7. Data model (SQLite)

| Table | Key columns |
|---|---|
| `shipments` | `awb` PK, `ndr_id` UNIQUE, `brand`, `reason_code`, `attempt_no`, `cod_amount`, `phone_hash`, `language`, `opted_out`, `status`, `ndr_at`, `first_contact_at`, `resolved_at` |
| `conversations` | `id` PK, `awb` FK, `state`, `language`, `mode` (`bot` or `human`), `reminder_sent_at`, `created_at` |
| `messages` | `id`, `conversation_id`, `direction` (`in`, `out`), `sender` (`customer`, `bot`, `ops`), `text`, `at` |
| `timeline` | `id`, `awb`, `at`, `event`, `detail` (append-only; one row per event) |
| `outbox` | `idempotency_key` PK, `awb`, `action`, `payload`, `status` (`pending`, `done`, `failed`), `attempts`, `last_error` |
| `llm_calls` | `id`, `at`, `tokens_in`, `tokens_out`, `cost_inr` (masked payload hash only) |

Message text is stored unmasked for the ops console (the console is first-party). Only the LLM boundary and logs are masked.

## 8. Ops console (M5)

- **Live list**: auto-refreshing (polling) list of conversations with filters on AWB, brand, reason, state, language and "needs attention" (HUMAN, `HANDED_TO_OPS`, failed write). Polling replaced SSE to keep one process and no long-lived connections.
- **Conversation view**: full transcript plus the per-shipment timeline from section 7, including TMS write results.
- **Human takeover**: sets `mode=human`, so the bot stops. Ops sends as `sender=ops`. A "Hand back to bot" button is available.
- **Metrics**: contacted, resolved, rescued % (resolved with a non-RTO outcome divided by contacted), median time to resolve (first NDR to `resolved_at`), RTO confirmed, opt-outs, and cost per rescued shipment.
- Auth: a single shared console token from an environment variable for the pilot (documented as not production-grade; OIDC in the roadmap).

## 9. Eval harness (G1) and eval hooks

### 9.1 Required hooks (exact, behind `EVAL_HOOKS=1`)
- `POST /api/eval/conversations {"awb","tms_api_key"}` returns `{"conversation_id","messages":[{"text"}]}`. It reads the NDR for that AWB with the given key (`GET /v1/ndr?awb=`), creates the conversation, and returns the opening message.
- `POST /api/eval/conversations/{id}/messages {"text"}` returns `{"messages":[{"text"}]}` after processing, including the TMS write-back. The call blocks until the outbox row is `done` or `failed`. It must not return early.
- The TMS client must be constructed per request from the supplied key, not from a global.

### 9.2 Offline harness
`eval/run.py` replays `sample_conversations.jsonl` turn by turn against a fresh sandbox tenant and compares the TMS end state with `gold`:
- `reattempt`: date equals today plus `day_offset` (rolled to the next valid day if a Sunday) and slot equals gold.
- `address_update`: `line1`, `landmark`, `pincode` equal gold, and a `must_reject_pincode` was refused at least once.
- `prepaid`, `rto`, `opt_out`: the matching TMS state.
- `no_reply`, `close_politely`, `redirect`, `no_promise`: no TMS write, plus the expected behaviour (one reminder, ops contact offered, steering back, no promise language).

Outputs: overall accuracy, accuracy by action and by language, confusion list, and cost per rescued shipment (LLM tokens times price, divided by rescued count). The target from the transcript is under INR 10.

## 10. Deployment and security posture
- Primary deployment: one Azure Ubuntu VM, systemd service as an unprivileged user, Caddy for TLS (`AZURE_ARCHITECTURE.md`). SQLite lives on the VM disk with a nightly consistent backup (`deploy/backup_db.py` and its systemd timer, 7 copies kept).
- Optional container (`Dockerfile`): base `registry.redhat.io/ubi9/python-312-minimal`, `USER 1001`, read-only root filesystem with a `/data` volume, all capabilities dropped, host networking so the app can stay on `127.0.0.1`.
- Service bind address comes from `BIND_HOST`, default `127.0.0.1`. Settings validation rejects `0.0.0.0`, `::` and an empty host, and any non-https remote URL. A reverse proxy terminates TLS (1.2 or higher).
- Every response carries a strict CSP (no inline script, no framing), `nosniff`, `no-referrer` and `no-store`. Unexpected errors return `{"error": "Internal error"}`; validation errors do not echo input.
- CI (`.github/workflows/ci.yml`) runs tests, bandit and pip-audit on every push.
- Secrets (`TMS_API_KEY`, `LLM_API_KEY`, `CONSOLE_TOKEN`) only from environment variables; `.env` is gitignored.
- Dependencies pinned in a lock file and scanned in CI.
- Error responses are generic; details go to server-side structured logs only.
- Outbound calls use HTTPS and explicit timeouts.

## 11. Failure modes

| Failure | Behaviour |
|---|---|
| TMS 5xx on read | Backoff and retry; poll cycle resumes at the last good page |
| TMS 5xx or timeout on write | Retry with the same key; reconcile via `GET /shipments/{awb}` |
| TMS returns 429 | Honour `Retry-After`; drain bucket |
| Webhook missed | Poller picks the NDR up on the next cycle |
| Duplicate webhook and poll | Upsert on `ndr_id`; one conversation per `ndr_id` |
| LLM down or slow | Rules-only NLU; unknown intent leads to a clarifying question, then ops handoff |
| LLM returns invalid JSON | Treated as `unknown`; one clarification, then handoff |
| Process crash mid-write | Outbox row `pending` is re-driven on restart with the same key |
| Customer changes their mind after confirming | New payload gives a new key; the TMS applies the latest reschedule |
| Sunday or out-of-window date | Rejected in code; customer is offered the nearest valid day |
| Invalid or unserviceable pincode | Ask again; two failed attempts lead to handoff |

Scale-out path beyond the pilot: replace SQLite with Postgres, run the poller as a single leader, make the orchestrator stateless per conversation behind a queue, and shard the token bucket per tenant key.

## 12. Build status

| Area | Status |
|---|---|
| Sandbox behaviour verified (pagination shape, pincode semantics, idempotency, opt-out) | Done |
| M1 `docs/discovery.md` | Done |
| M2 TMS client (retry, backoff, rate limit, pagination, idempotent writes, reconcile) | Done, failure-injection tested |
| M3 Conversation agent (4 languages, reminder, polite close) | Done, 300/300 on samples with rules only |
| M4 Write-back and timeline | Done (outbox, re-drive on restart) |
| M5 Ops console (filters, conversation view, takeover, metrics) | Done |
| M6 Safety (PII masking, no promises, STOP) | Done, security tests in `tests/test_security.py` |
| G1 Eval harness and INR per rescued | Done (per-message cost is an assumption, shown in the report) |
| G2 Brand config | Done |
| Customer web chat and eval hooks | Done |
| Deployment (VM runbook, Caddy, systemd, backup, optional Dockerfile) | Written, to be executed on Azure |
| CI (tests, bandit, pip-audit) | Done |
| LLM fallback against the real Groq endpoint | Not yet exercised live (tested with a mock) |
| Bonus: outbound voice call | Not built |
| Bonus: pincode serviceability check, Hindi and Tamil script replies | Done |
