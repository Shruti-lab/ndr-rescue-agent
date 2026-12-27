# Dellivery NDR Rescue Agent

An AI agent that contacts customers of failed COD deliveries (NDRs) on a WhatsApp-style chat, in their language. It collects a fix (new slot, corrected address, switch to prepaid, or RTO confirmation), then writes the result back to the TMS safely.

Status: design and scoping done, sandbox behaviour verified, implementation not yet written. See [`ARCHITECTURE.md`](ARCHITECTURE.md), section 12. Commands below describe the intended interface of the build.

## The problem in numbers
- About 18% of COD orders fail first attempt. Each RTO costs the brand INR 150 to 200.
- Pilot targets (4 weeks): RTO rate 31% to under 24%, re-attempt success over 70%, median time to resolve under 2 hours, cost under INR 10 per rescued shipment.

## Pilot pack facts used in the design
- 2,000 NDR events, all COD. Reasons: not reachable 757, address 462, refused 266, future delivery 270, COD not ready 245.
- Customer language: `hi` 675, `en` 452, `ta` 260, unset 613.
- 300 sample conversations (English, Hinglish, Hindi, Tamil) with gold outcomes: reattempt 97, address update 55, prepaid 31, RTO 26, no reply 21, close politely 20, redirect 18, no promise 17, opt-out 15.

## Architecture in one paragraph
A poller reads the paginated TMS NDR feed (webhook is an optimisation only) and starts one conversation per NDR. An orchestrator state machine drives the chat. NLU extracts intent and slots (rules first, LLM fallback, PII masked). Replies come from reviewed templates, so the model cannot promise anything. Confirmed outcomes go to the TMS through a rate-limited, retrying client using deterministic idempotency keys and verify-after-write. Everything lands in a per-shipment timeline shown in an ops console with human takeover and metrics.

## Repository layout (planned)
```
app/
  main.py            FastAPI app, routes, startup
  tms/client.py      rate limit, retry/backoff, pagination, idempotent writes
  ingest.py          poller + webhook receiver
  orchestrator.py    conversation state machine, write-back
  nlu/               language, intent, slot extraction
  templates/         per-language reply templates
  safety.py          PII masking, output guard, STOP
  store.py           SQLite access
  api/               console REST + SSE, eval hooks
web/
  chat/              customer WhatsApp-style chat
  console/           ops console
eval/run.py          replay the 300 sample conversations
tests/               unit + failure-injection tests
docs/discovery.md    M1 discovery note
ARCHITECTURE.md
```

## Quick start (target)
Requires Python 3.11 or newer.

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 1. Create a sandbox key (each key gets its own copy of the 2,000 NDRs)
curl -s -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants \
  -H 'content-type: application/json' -d '{"name":"my-pilot"}'

# 2. Configure (never commit these)
export TMS_BASE_URL=https://d2fx6o52qv8n2b.cloudfront.net
export TMS_API_KEY=<key from step 1>
export CONSOLE_TOKEN=<random string, e.g. python -c "import secrets;print(secrets.token_urlsafe(32))">
export LLM_API_KEY=<optional; without it the agent runs rules-only>
export BIND_HOST=127.0.0.1
export EVAL_HOOKS=1

# 3. Run
uvicorn app.main:app --host "$BIND_HOST" --port 8080
```

Chat UI: `http://127.0.0.1:8080/chat`. Ops console: `http://127.0.0.1:8080/console`.

## Configuration

| Variable | Purpose | Default |
|---|---|---|
| `TMS_BASE_URL` | TMS sandbox URL | none |
| `TMS_API_KEY` | Key for the poller and write-backs | none |
| `TMS_RATE_PER_MIN` | Self-imposed limit (TMS allows 30) | `24` |
| `CONSOLE_TOKEN` | Ops console shared token | none (required) |
| `LLM_API_KEY`, `LLM_ENDPOINT` | LLM for NLU fallback; receives masked text only | unset (rules-only) |
| `EVAL_HOOKS` | Enable `/api/eval/*` | `0` |
| `BIND_HOST` | Bind address | `127.0.0.1` |
| `REMINDER_AFTER_MIN` | Silence before the single reminder | `30` |
| `HANDOFF_AFTER_MIN` | Silence after reminder before ops handoff | `120` |

Per-brand tone, allowed actions and languages live in `config/brands.yaml` (G2).

## Evaluation hooks (kept exactly as specified)
Enabled with `EVAL_HOOKS=1`.

```bash
# Start a conversation for a shipment's NDR, read from the TMS using the supplied key
curl -s -X POST http://127.0.0.1:8080/api/eval/conversations \
  -H 'content-type: application/json' \
  -d '{"awb":"DLV...","tms_api_key":"tms_..."}'
# -> {"conversation_id":"...","messages":[{"text":"..."}]}

# Deliver one customer message; returns after any TMS write-back completes
curl -s -X POST http://127.0.0.1:8080/api/eval/conversations/<id>/messages \
  -H 'content-type: application/json' -d '{"text":"kal shaam ko aa jao"}'
# -> {"messages":[{"text":"..."}]}
```

## Tests and evaluation (target)
```bash
pytest -q                 # unit tests plus failure injection (500s, 429s, lost write response)
python eval/run.py        # replays the 300 sample conversations; prints accuracy and INR per rescued shipment
```

Key tests: no double reschedule when the write response is lost; Sunday and out-of-window dates rejected; a 5-digit pincode rejected and re-asked; STOP in all four languages; no phone or address string in any LLM payload or log line; no refund or discount wording in any outgoing message.

## Safety summary
- PII is tokenised before any LLM call and redacted from logs.
- The LLM never authors customer-facing text; replies are templates behind an output guard.
- STOP calls the TMS opt-out endpoint and the customer is never messaged again.
- Re-attempt rules enforced in code: today to +3 days, no Sunday, morning, afternoon or evening.

## Deployment
Container image on `registry.redhat.io/ubi9/python-311-minimal`, non-root user, read-only filesystem, TLS terminated by the platform ingress. Secrets come from environment variables or a secret store, never from the repository.

## Scope
In: NDR rescue chat, TMS write-back, ops console, eval harness.
Out: real WhatsApp Business API onboarding, brand-side reporting, refunds or commercial decisions, courier route planning.
