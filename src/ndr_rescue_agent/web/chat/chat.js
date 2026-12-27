"use strict";
// Customer chat. The conversation id comes from the URL fragment (never sent to the server in a request
// line or logged). All message text is inserted with textContent, never innerHTML.

const $ = (id) => document.getElementById(id);
const convId = location.hash.slice(1);
const VALID = /^conv_[a-f0-9]{16}$/.test(convId);
const POLL_MS = 2000;

let lastId = 0;
let sending = false;
let timer = null;

function notice(text) { const n = $("notice"); n.textContent = text || ""; n.hidden = !text; }

function bubble(m) {
  const box = $("messages");
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 40;
  const b = document.createElement("div");
  b.className = "msg " + m.from;
  b.append(document.createTextNode(m.text));
  const t = document.createElement("time");
  t.textContent = new Date(m.at).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  b.append(t);
  box.append(b);
  if (atBottom || m.from === "customer") box.scrollTop = box.scrollHeight;
}

async function load() {
  if (!VALID) return;
  try {
    const res = await fetch(`/api/chat/${convId}/messages?after=${lastId}`);
    if (res.status === 404) { clearInterval(timer); notice("This chat link is not valid."); setEnabled(false); return; }
    if (!res.ok) throw new Error("load failed");
    const data = await res.json();
    data.messages.forEach((m) => { bubble(m); lastId = Math.max(lastId, m.id); });
    notice("");
  } catch (e) {
    notice("Reconnecting...");
  }
}

function setEnabled(on) { $("text").disabled = !on; $("send").disabled = !on; }

async function send() {
  const text = $("text").value.trim();
  if (!text || sending) return;
  sending = true; setEnabled(false);
  try {
    const res = await fetch(`/api/chat/${convId}/messages`, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ text }),
    });
    if (!res.ok) throw new Error("send failed");
    $("text").value = "";
    await load();
  } catch (e) {
    notice("Message not sent. Please try again.");
  } finally {
    sending = false; setEnabled(true); $("text").focus();
  }
}

if (!VALID) {
  notice("This chat link is not valid.");
} else {
  setEnabled(true);
  $("send").addEventListener("click", send);
  $("text").addEventListener("keydown", (e) => { if (e.key === "Enter") send(); });
  load(); timer = setInterval(load, POLL_MS);
}
