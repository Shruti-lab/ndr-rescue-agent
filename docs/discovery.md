# Discovery Note: Dellivery NDR Rescue Pilot

Sources: client brief, kick-off transcript, 2,000 NDR events, 300 sample conversations, TMS sandbox probing.

## 1. Problem and users
About 18% of COD shipments fail first attempt (NDR). Each RTO costs the brand INR 150 to 200, and pilot brands sit at 31% RTO. A 40-person desk calls from a spreadsheet, reaches about 35% of customers, and usually after the courier has marked the shipment for return. The gap is speed and coverage, not intent.

| User | Need |
|---|---|
| Customer (hi, en, ta, Hinglish) | Fix delivery in own language, few messages, no spam, STOP respected |
| Desk agent / Fatima | See every conversation, take over any, get a queue of exceptions only |
| Ritu (Ops head) | Rescue count, time to resolve, cost per rescued shipment |
| Courier | One re-attempt per shipment, never a duplicate |
| Brand | Lower RTO; no discount, refund or free-delivery promise in its name |

## 2. Today's process
Courier fails attempt with reason code and remark, then the NDR goes to a spreadsheet, an agent phones, and the outcome is keyed in by hand. Losses: delay to first call, phone-only contact, language mismatch, manual re-entry.

Pack data (2,000 events, all COD): not reachable 757, address 462, future delivery 270, refused 266, COD not ready 245. Language: `hi` 675, `en` 452, `ta` 260, unset 613. About 51% of events need only a day and slot, so they are the safest to automate first.

## 3. Success metrics

| Metric | Baseline | Target | Measured by |
|---|---|---|---|
| RTO rate (pilot brands) | 31% | below 24% | TMS final status per AWB, pilot vs control brands |
| Re-attempt success | not given | above 70% | Re-attempts delivered / re-attempts scheduled |
| Median time to resolve | not given | under 2 h | First NDR timestamp to resolution, from timeline |
| First contact | after RTO | within 30 min of `attempted_at` | Timeline |
| Cost per rescued shipment | not given | under INR 10 | LLM + messaging cost / rescued count |

Guardrails, target zero: double-booked re-attempts, money promises, messages after STOP, phone or address in LLM payloads or logs, writes the customer did not confirm.

"Rescued" = confirmed re-attempt, address fix or prepaid switch that is not later RTO. RTO and opt-out are resolved, not rescued.

## 4. Scope
**In:** polling the paginated NDR feed (webhook as speed-up only); web chat in English, Hindi, Hinglish, Tamil; all five reason codes; outcomes of new slot, address with pincode check and landmark, prepaid switch, RTO, STOP; idempotent write-back and per-shipment timeline; ops console (live list, filters, takeover, metrics); PII masking, no-promise guard, opt-out; eval harness on the 300 samples; per-brand config.

**Out:** real WhatsApp Business onboarding (channel is behind an interface); refunds, discounts, compensation; payment collection (TMS sends the link); courier routing; brand dashboards; voice (bonus only). "I never ordered this" is not investigated: if the customer insists, mark RTO.

**Trade-offs:** rules first with a masked-LLM fallback (cost, latency, PII); templates only, no free generation (no false promises); always confirm back (one more message, far fewer wrong reschedules); SQLite and one process (the TMS limit of 30 requests/min is the bottleneck, not compute); hard cases go to humans rather than the bot persisting. Design: [`ARCHITECTURE.md`](../ARCHITECTURE.md).

## 5. Risks and mitigations

| Risk | Mitigation |
|---|---|
| Duplicate or wrong re-attempt (I confirmed in the sandbox that a write without a key adds a second timeline entry) | Deterministic idempotency key, read-back after ambiguous failure, confirm-back, code check of window (today to +3 days, no Sunday) |
| TMS 5xx, lost write responses | Backoff and retry with same key, reconcile via shipment state, outbox re-driven after crash |
| 30 req/min vs 30-minute SLA | Sending a chat message needs no TMS call; polling and writes share one token bucket, writes first. A 2,000 backlog is 40 read pages plus 1 to 2 writes per resolved case, so hours not minutes; confirm in week 1 |
| Language misread | Confirm-back in customer's language, clarifying question, handoff after repeats; measured on the 300 samples |
| PII reaches LLM or logs | Tokenise before LLM, log redaction, automated payload test |
| False promise | Template-only replies, output guard, fixed refusal for discount asks |
| STOP missed | Checked first in all four languages, TMS opt-out call, send-time check |
| Wrong pincode | Pincode endpoint before write; re-ask; handoff after two failures |
| Abuse, spam perception | Polite close with ops contact, no write-back; one reminder only |

## 6. Assumptions and open questions
- The chat link goes to the phone on file; the 30 minutes runs from `attempted_at`.
- One phone may appear on several NDRs; opt-out is keyed on phone. Confirm with legal.
- No baseline for re-attempt success or time to resolve: ask Karan and Ritu for 4 weeks of history.
- Is the 30 req/min limit per brand key or one key for the pilot?
- Ops contact (number, hours) is needed for abuse and handoff messages.
- The agent computes windows from the current IST date, not from dates in the pack.

## 7. Week-1 measurements in a real rollout
1. Time to first contact (p50, p95) and share within 30 minutes.
2. Reply rate by language and reason; no-reply share after the single reminder.
3. Outcome mix and human takeover rate.
4. Wrong-action rate: desk spot-check of 100 conversations a day against TMS writes.
5. Write-back health: failures, reconciled lost responses, duplicates in the TMS timeline (must be zero).
6. Re-attempt success and RTO rate, pilot vs control brands.
7. Opt-out and complaint rate; cost per rescued shipment against INR 10.

Decision rule: if wrong-action rate exceeds 2% or any duplicate appears, pause auto-writes and route confirmed outcomes through the desk.
