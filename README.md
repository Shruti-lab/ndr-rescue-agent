# Dellivery NDR Rescue Agent

An AI agent that contacts customers of failed COD deliveries (NDRs) on a WhatsApp-style chat, in their language (English, Hinglish, Hindi script, Tamil script). It collects a fix (new slot, corrected address with pincode check, switch to prepaid, or RTO confirmation), then writes the result back to the TMS safely. Design: [`ARCHITECTURE.md`](ARCHITECTURE.md). Discovery note: [`docs/discovery.md`](docs/discovery.md). Azure deployment: [`AZURE_ARCHITECTURE.md`](AZURE_ARCHITECTURE.md).

## The problem in numbers
- About 18% of COD orders fail first attempt. Each RTO costs the brand INR 150 to 200.
- Pilot targets (4 weeks): RTO rate 31% to under 24%, re-attempt success over 70%, median time to resolve under 2 hours, cost under INR 10 per rescued shipment.

## How it works
A poller (optional) or webhook trigger reads NDRs from the TMS and starts one conversation per NDR. An orchestrator state machine drives the chat. Rules-based NLU handles the four languages (300/300 on the sample conversations). An optional LLM fallback sees PII-masked text only and can never trigger a write. Replies come from reviewed templates behind an output guard, so nothing can promise a refund or discount. Confirmed outcomes go to the TMS through a rate-limited, retrying client with deterministic idempotency keys, an outbox, and verify-after-write. Every event lands in a per-shipment timeline shown in the ops console (live list, filters, conversation view, human takeover, metrics).

## Repository layout
```
src/ndr_rescue_agent/
  main.py            create_app factory, security headers, routers, static mounts
  config.py          pydantic Settings (env only; rejects 0.0.0.0 and plain-http remote URLs)
  tms/               client (rate limit, retry/backoff, pagination, idempotent writes), limits
  ingest.py          poller + webhook receiver
  orchestrator.py    conversation state machine, write-back, ops actions
  nlu/               language/script detection, intent and slot extraction (rules)
  templates.py       reply templates per language and tone
  safety.py          PII masking, output guard, STOP
  llm.py             masked LLM fallback, cost tracking
  brands.py          per-brand tone, allowed actions, languages
  store.py           SQLite (WAL), timeline, outbox, metrics, retention purge
  timers.py          reminder, silent handoff, outbox re-drive, daily purge
  eval_harness.py    replay the 300 sample conversations against the sandbox
  api/               eval hooks, webhook, console API, chat API
  web/chat/          customer WhatsApp-style chat (static, no build step)
  web/console/       ops console (static, no build step)
config/brands.yaml   per-brand settings (G2)
deploy/              nightly SQLite backup (script + systemd timer)
Dockerfile           optional UBI9 build (the documented path is the VM)
tests/               203 unit and failure-injection tests
docs/discovery.md    M1 discovery note
```

## Quick start
Requires Python 3.12 or newer and [uv](https://docs.astral.sh/uv/).

```bash
uv sync

# 1. Create a sandbox key (each key gets its own copy of the 2,000 NDRs)
curl -s -X POST https://d2fx6o52qv8n2b.cloudfront.net/v1/sandbox/tenants \
  -H 'content-type: application/json' -d '{"name":"my-pilot"}'

# 2. Configure: copy .env.example to .env (gitignored) and fill TMS_API_KEY and CONSOLE_TOKEN
cp .env.example .env
python -c "import secrets; print(secrets.token_urlsafe(32))"   # use as CONSOLE_TOKEN

# 3. Run (binds 127.0.0.1:8080)
uv run ndr-rescue-agent
```

Customer chat: `http://127.0.0.1:8080/chat/`. Ops console: `http://127.0.0.1:8080/console/` (needs `CONSOLE_TOKEN`; start a chat for an AWB from the console). Health: `/health`.

## Configuration
All settings are environment variables (or `.env`); see [`.env.example`](.env.example) for the full list.

| Variable | Purpose | Default |
|---|---|---|
| `TMS_BASE_URL` | TMS URL (https only) | none |
| `TMS_API_KEY` | Key for the poller and webhook path. Eval hooks use the key sent per request | none |
| `TMS_RATE_PER_MIN` | Self-imposed limit (TMS allows 30) | `24` |
| `CONSOLE_TOKEN` | Ops console shared token, 24+ chars. Console is not mounted without it | none |
| `LLM_API_KEY`, `LLM_ENDPOINT`, `LLM_MODEL` | Optional LLM fallback; masked text only | unset (rules-only) |
| `BRANDS_PATH` | Per-brand tone, allowed actions, languages | `config/brands.yaml` |
| `EVAL_HOOKS` | Enable `/api/eval/*` | `0` |
| `POLLER_ENABLED`, `POLL_INTERVAL_MIN` | Background poller (opens a conversation for every open NDR) | `0`, `15` |
| `REMINDER_AFTER_MIN`, `HANDOFF_AFTER_MIN` | Silence before the single reminder / before ops handoff | `30`, `120` |
| `BIND_HOST`, `PORT` | Bind address (never all interfaces), port | `127.0.0.1`, `8080` |
| `DB_PATH` | SQLite file | `var/ndr_agent.db` |

## Evaluation hooks (kept exactly as specified)
Enabled with `EVAL_HOOKS=1`.

```bash
curl -s -X POST http://127.0.0.1:8080/api/eval/conversations \
  -H 'content-type: application/json' \
  -d '{"awb":"DLV...","tms_api_key":"tms_..."}'
# -> {"conversation_id":"...","messages":[{"text":"..."}]}

curl -s -X POST http://127.0.0.1:8080/api/eval/conversations/<id>/messages \
  -H 'content-type: application/json' -d '{"text":"kal shaam ko aa jao"}'
# -> {"messages":[{"text":"..."}]}   (returned after any TMS write-back finishes)
```

## Tests, eval and security checks
```bash
uv run pytest -q                                   # 203 tests incl. lost-response, 500s, 429s, duplicates
uv run python -m ndr_rescue_agent.eval_harness --limit 20 --tenants 2   # live replay vs sandbox, accuracy + INR per rescued
uv run bandit -r src -ll -q                        # SAST (medium and above must be clean)
uv run pip-audit --skip-editable                   # dependency vulnerabilities
```
CI (`.github/workflows/ci.yml`) runs the tests, bandit and pip-audit on every push.

Key tests: no double reschedule when the write response is lost; Sunday and out-of-window dates rejected; a 5-digit pincode rejected and re-asked; STOP in all four languages; no phone or address in any LLM payload or log line; no refund or discount wording in any outgoing message; every console route needs the token; generic error bodies.

## Safety summary
- PII is masked before any LLM call and redacted from logs. Message text is stored for the ops console and purged after 90 days.
- The LLM never authors customer-facing text; replies are templates behind an output guard. LLM results never trigger writes.
- STOP calls the TMS opt-out endpoint and the customer is never messaged again.
- Re-attempt rules enforced in code: today to +3 days, no Sunday, morning, afternoon or evening.
- Strict CSP and security headers; the app binds only 127.0.0.1; secrets only from the environment.

## Deployment
Primary path: one Ubuntu VM on Azure, app on `127.0.0.1`, Caddy for TLS 1.2+, systemd service, nightly SQLite backup. Step-by-step in [`AZURE_ARCHITECTURE.md`](AZURE_ARCHITECTURE.md). Optional container: [`Dockerfile`](Dockerfile) on `registry.redhat.io/ubi9/python-312-minimal`, non-root, read-only root filesystem, data volume at `/data`.

## Scope
In: NDR rescue chat, TMS write-back, ops console, eval harness, per-brand config.
Out: real WhatsApp Business API onboarding, brand-side reporting, refunds or commercial decisions, courier route planning, outbound voice (bonus, not built).
