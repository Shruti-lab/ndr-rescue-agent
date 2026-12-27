"use strict";
// Ops console. All dynamic text is inserted with textContent (never innerHTML), so customer-supplied text
// cannot inject markup. The token lives in sessionStorage and is sent only as a bearer header.

const $ = (id) => document.getElementById(id);
const API = "/api/console";
const REFRESH_MS = 3000;

const REASONS = {
  CUSTOMER_NOT_REACHABLE: "Not reachable", ADDRESS_ISSUE: "Address issue", CUSTOMER_REFUSED: "Refused",
  FUTURE_DELIVERY_REQUESTED: "Future delivery", COD_NOT_READY: "COD not ready",
};
const STATES = ["OPENED", "REMINDED", "COLLECTING", "CONFIRMING", "WRITING", "RESOLVED", "CLOSED", "OPTED_OUT", "HANDED_TO_OPS"];
const LANGS = { en: "English", hinglish: "Hinglish", hi: "Hindi", ta: "Tamil" };
const BAD_EVENTS = new Set(["TMS_WRITE_FAILED", "TMS_WRITE_REJECTED", "TMS_WRITE_PENDING", "TMS_WRITE_NO_KEY", "OUTPUT_BLOCKED", "OPS_MESSAGE_BLOCKED", "HANDED_TO_OPS", "CLOSED_ABUSE"]);
const OK_EVENTS = new Set(["TMS_WRITE_OK", "REATTEMPT_SCHEDULED", "ADDRESS_UPDATED", "PAYMENT_SWITCHED", "RTO_CONFIRMED"]);

let token = sessionStorage.getItem("console_token") || "";
let selected = null;
let timer = null;

function el(tag, cls, text) {
  const n = document.createElement(tag);
  if (cls) n.className = cls;
  if (text !== undefined && text !== null) n.textContent = text;
  return n;
}

async function api(path, opts = {}) {
  const res = await fetch(API + path, {
    method: opts.method || "GET",
    headers: { Authorization: "Bearer " + token, ...(opts.body ? { "Content-Type": "application/json" } : {}) },
    body: opts.body ? JSON.stringify(opts.body) : undefined,
  });
  if (res.status === 401) { signOut("Token rejected"); throw new Error("unauthorized"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(typeof data.detail === "string" ? data.detail : "Request failed");
  return data;
}

function signOut(msg) {
  token = ""; sessionStorage.removeItem("console_token"); clearInterval(timer);
  selected = null;
  $("metrics").replaceChildren(); $("list").replaceChildren(); $("count").textContent = "";
  $("detail").hidden = true; $("empty").hidden = false;
  $("app").hidden = true; $("logout").hidden = true; $("login").hidden = false;
  $("login-error").textContent = msg || "";
}

async function signIn() {
  token = $("token").value.trim(); $("token").value = "";
  if (!token) return;
  try {
    await api("/filters");
  } catch (e) { return; }
  sessionStorage.setItem("console_token", token);
  start();
}

function fill(select, values, labelOf) {
  const keep = select.value;
  while (select.options.length > 1) select.remove(1);
  values.forEach((v) => { const o = el("option", "", labelOf ? labelOf(v) : v); o.value = v; select.append(o); });
  select.value = keep;
}

function ago(iso) {
  const s = Math.max(0, (Date.now() - new Date(iso).getTime()) / 1000);
  if (s < 60) return Math.floor(s) + "s ago";
  if (s < 3600) return Math.floor(s / 60) + "m ago";
  if (s < 86400) return Math.floor(s / 3600) + "h ago";
  return Math.floor(s / 86400) + "d ago";
}

function renderMetrics(m) {
  const box = $("metrics"); box.replaceChildren();
  const tiles = [
    ["Contacted", m.contacted], ["Resolved", m.resolved], ["Rescued", m.rescued],
    ["Rescued %", m.rescued_pct + "%"], ["Median time to resolve", m.median_minutes_to_resolve === null ? "n/a" : m.median_minutes_to_resolve + " min"],
    ["RTO confirmed", m.rto_confirmed], ["Opted out", m.opted_out],
    ["Cost / rescued", m.cost_per_rescued_inr === null ? "n/a" : "₹" + m.cost_per_rescued_inr],
    ["Needs attention", m.needs_attention, "attn"],
  ];
  tiles.forEach(([label, value, cls]) => { const t = el("div", "tile " + (cls || "")); t.append(el("b", "", String(value)), el("small", "", label)); box.append(t); });
}

function query() {
  const p = new URLSearchParams();
  const set = (k, v) => { if (v) p.set(k, v); };
  set("awb", $("f-awb").value.trim()); set("brand", $("f-brand").value); set("reason_code", $("f-reason").value);
  set("state", $("f-state").value); set("language", $("f-lang").value);
  if ($("f-attn").checked) p.set("needs_attention", "true");
  p.set("limit", "200");
  return p.toString();
}

function renderList(rows) {
  $("count").textContent = rows.length + " conversation" + (rows.length === 1 ? "" : "s");
  const ul = $("list"); ul.replaceChildren();
  rows.forEach((r) => {
    const li = el("li", r.id === selected ? "sel" : "");
    const r1 = el("div", "row1"); r1.append(el("span", "", r.awb), el("span", "muted", ago(r.updated_at)));
    const r2 = el("div", "row2");
    r2.append(el("span", "", (r.customer_name || "").split(" ")[0] + " · " + (r.brand || "")), el("span", "", REASONS[r.reason_code] || r.reason_code || ""));
    r2.append(el("span", "badge" + (r.state === "RESOLVED" ? " done" : ""), r.state));
    if (r.mode === "human") r2.append(el("span", "badge human", "Human"));
    if (r.needs_attention) r2.append(el("span", "badge attn", "Needs attention"));
    li.append(r1, r2);
    li.addEventListener("click", () => { selected = r.id; loadDetail(); refreshList(); });
    ul.append(li);
  });
}

async function refreshList() {
  const [list, metrics, filters] = await Promise.all([api("/conversations?" + query()), api("/metrics"), api("/filters")]);
  if (!token) return;
  fill($("f-brand"), filters.brands);
  renderList(list.data); renderMetrics(metrics);
}

function renderDetail(d) {
  const c = d.conversation, s = d.shipment;
  $("empty").hidden = true; $("detail").hidden = false;
  $("d-title").textContent = c.awb + " · " + (s.customer_first_name || "Customer");
  $("d-sub").textContent = [s.brand, s.city, "₹" + s.cod_amount + " COD", REASONS[s.reason_code] || s.reason_code, s.courier_remark, "Attempt " + s.attempt_no,
    LANGS[c.language] || c.language, c.state + (c.mode === "human" ? " (human)" : ""), s.outcome ? "Outcome: " + s.outcome : null].filter(Boolean).join(" · ");
  const human = c.mode === "human";
  $("b-takeover").disabled = human; $("b-release").disabled = !human; $("b-clear").disabled = !c.needs_attention;
  $("ops-text").disabled = !human || s.opted_out; $("b-send").disabled = !human || s.opted_out;
  $("ops-text").placeholder = s.opted_out ? "Customer opted out: nothing can be sent" : human ? "Reply as ops (no refund or discount promises)" : "Take over to reply as ops";
  const pend = $("d-pending");
  pend.hidden = d.pending_writes.length === 0;
  pend.textContent = d.pending_writes.map((w) => "Write-back pending: " + w.action + " (" + w.attempts + " attempts" + (w.last_error ? ", " + w.last_error : "") + ")").join(" | ");

  const box = $("messages"); const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 30;
  box.replaceChildren();
  d.messages.forEach((m) => {
    const b = el("div", "msg " + (m.sender === "customer" ? "" : m.sender));
    b.append(el("small", "", m.sender + " · " + new Date(m.at).toLocaleTimeString()), document.createTextNode(m.text));
    box.append(b);
  });
  if (atBottom) box.scrollTop = box.scrollHeight;

  const tl = $("timeline"); tl.replaceChildren();
  d.timeline.forEach((e) => {
    const li = el("li", BAD_EVENTS.has(e.event) ? "bad" : OK_EVENTS.has(e.event) ? "ok" : "");
    li.append(el("span", "t", new Date(e.at).toLocaleTimeString()), el("b", "", e.event));
    const detail = Object.entries(e.detail || {}).map(([k, v]) => k + "=" + v).join(" ");
    if (detail) li.append(el("span", "d", " " + detail));
    tl.append(li);
  });
}

async function loadDetail() {
  if (!selected) return;
  try { const d = await api("/conversations/" + encodeURIComponent(selected)); if (token) renderDetail(d); }
  catch (e) { if (e.message !== "unauthorized") $("action-error").textContent = e.message; }
}

async function act(path, body) {
  $("action-error").textContent = "";
  try { await api("/conversations/" + encodeURIComponent(selected) + path, { method: "POST", body }); }
  catch (e) { if (e.message !== "unauthorized") $("action-error").textContent = e.message; return false; }
  await loadDetail(); await refreshList();
  return true;
}

function start() {
  $("login").hidden = true; $("login-error").textContent = ""; $("app").hidden = false; $("logout").hidden = false;
  fill($("f-reason"), Object.keys(REASONS), (v) => REASONS[v]);
  fill($("f-state"), STATES); fill($("f-lang"), Object.keys(LANGS), (v) => LANGS[v]);
  const tick = () => { refreshList().catch(() => {}); loadDetail(); };
  tick(); clearInterval(timer); timer = setInterval(tick, REFRESH_MS);
}

$("login-btn").addEventListener("click", signIn);
$("token").addEventListener("keydown", (e) => { if (e.key === "Enter") signIn(); });
$("logout").addEventListener("click", () => signOut(""));
["f-awb", "f-brand", "f-reason", "f-state", "f-lang", "f-attn"].forEach((id) => $(id).addEventListener("input", () => refreshList().catch(() => {})));
$("b-chat").addEventListener("click", () => { if (selected) window.open("/chat/#" + selected, "_blank", "noopener"); });
$("start-btn").addEventListener("click", async () => {
  const awb = $("start-awb").value.trim();
  if (!awb) return;
  $("start-error").textContent = "";
  try {
    const r = await api("/conversations", { method: "POST", body: { awb } });
    $("start-awb").value = ""; selected = r.conversation_id;
    await loadDetail(); await refreshList();
  } catch (e) { if (e.message !== "unauthorized") $("start-error").textContent = e.message; }
});
$("b-takeover").addEventListener("click", () => act("/takeover"));
$("b-release").addEventListener("click", () => act("/release"));
$("b-clear").addEventListener("click", () => act("/clear-attention"));
$("b-send").addEventListener("click", async () => {
  const text = $("ops-text").value.trim();
  if (text && (await act("/messages", { text }))) $("ops-text").value = "";
});
$("ops-text").addEventListener("keydown", (e) => { if (e.key === "Enter") $("b-send").click(); });

if (token) { api("/filters").then(start).catch(() => signOut("")); } else { signOut(""); }
