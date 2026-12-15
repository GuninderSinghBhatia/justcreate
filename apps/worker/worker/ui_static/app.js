// The desktop app's settings / metrics / logs page (the boards tab is board.js). Every call sends X-JustCreate-UI: the server
// refuses API calls without it (and without the session cookie).
"use strict";

const KEY_LABELS = {
  ANTHROPIC_API_KEY: "Claude (Anthropic)",
  GROQ_API_KEY: "Groq",
  GEMINI_API_KEY: "Gemini",
  HF_API_KEY: "Hugging Face endpoint / gateway token",
};
const $ = (sel) => document.querySelector(sel);
let followTimer = null;
let chatgptTimer = null;

async function api(path, body) {
  const init = { headers: { "X-JustCreate-UI": "1" }, credentials: "same-origin" };
  if (body !== undefined) {
    init.method = "POST";
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(body);
  }
  const res = await fetch(path, init);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || data.detail || `Request failed (${res.status})`);
  return data;
}

function flash(text, bad = false) {
  const el = $("#flash");
  el.textContent = text;
  el.className = bad ? "bad" : "good";
  el.hidden = false;
  clearTimeout(flash.timer);
  flash.timer = setTimeout(() => (el.hidden = true), 5000);
}

function cell(row, value) {
  const td = document.createElement("td");
  td.textContent = value === null || value === undefined ? "–" : String(value);
  row.appendChild(td);
}

function fillTable(table, rows) {
  const body = table.querySelector("tbody");
  body.replaceChildren();
  if (!rows.length) {
    const tr = body.insertRow();
    const td = tr.insertCell();
    td.colSpan = table.querySelectorAll("th").length;
    td.className = "muted";
    td.textContent = "Nothing yet.";
    return;
  }
  for (const values of rows) {
    const tr = body.insertRow();
    values.forEach((v) => cell(tr, v));
  }
}

const pair = (a, b) => (a === null || a === undefined ? "–" : `${a} / ${b ?? "–"}`);
const ms = (v) => (v === null || v === undefined ? null : v >= 1000 ? `${(v / 1000).toFixed(1)} s` : `${v} ms`);

// ---------- settings ----------

async function loadState() {
  const s = await api("/ui/api/state");
  await loadChatGPT(s.keychain);
  $("#version").textContent = `v${s.version}`;
  $("#gateway-in").hidden = !s.gateway.signed_in;
  $("#gateway-form").hidden = s.gateway.signed_in;
  $("#gateway-email").textContent = s.gateway.email || "";
  $("#gateway-url").textContent = s.gateway.url || "";
  if (s.gateway.url) $("#gateway-form").url.value = s.gateway.url;
  $("#no-keychain").hidden = s.keychain;

  const keys = $("#keys");
  keys.replaceChildren();
  for (const [name, label] of Object.entries(KEY_LABELS)) {
    if (name === "HF_API_KEY" && s.gateway.signed_in) continue;
    const form = document.createElement("form");
    form.className = "key row";
    const lab = document.createElement("label");
    lab.textContent = label + " ";
    const input = document.createElement("input");
    input.type = "password";
    input.autocomplete = "off";
    input.placeholder = s.keys[name] ? `saved (${s.keys[name]})` : "not set";
    input.disabled = !s.keychain;
    lab.appendChild(input);
    const save = document.createElement("button");
    save.type = "submit";
    save.textContent = "Save";
    save.disabled = !s.keychain;
    form.append(lab, save);
    if (s.keys[name]) {
      const remove = document.createElement("button");
      remove.type = "button";
      remove.textContent = "Remove";
      remove.addEventListener("click", () => saveKey(name, ""));
      form.appendChild(remove);
    }
    form.addEventListener("submit", (e) => {
      e.preventDefault();
      if (input.value.trim()) saveKey(name, input.value.trim());
    });
    keys.appendChild(form);
  }

  const pf = $("#provider-form");
  pf.LLM_PROVIDER.value = s.saved.LLM_PROVIDER || "";
  pf.HF_BASE_URL.value = s.saved.HF_BASE_URL || "";
  pf.HF_MODEL.value = s.saved.HF_MODEL || "";
  $("#routing").textContent =
    `Now: image analysis → ${s.routing.analysis || "none (colour tags only)"}; names and design.md → ${s.routing.spec || "none"}.`;

  $("#crash").checked = s.crash.enabled;
  $("#crash-folder").textContent = `${s.home}/crashes`;
  $("#crash-pending").textContent = s.crash.pending
    ? `${s.crash.pending} report(s) waiting.${s.crash.url_set ? "" : " No report address is set in this build."}`
    : "";
}

async function loadChatGPT(keychainAvailable = true) {
  clearTimeout(chatgptTimer);
  const account = await api("/ui/api/chatgpt");
  $("#chatgpt-connect").disabled = account.pending || !keychainAvailable;
  $("#chatgpt-connect").textContent = account.connected ? "Reconnect ChatGPT" : "Sign in with ChatGPT";
  $("#chatgpt-new-account").hidden = account.connected || !account.registered;
  $("#chatgpt-new-account").disabled = account.pending || !keychainAvailable;
  $("#chatgpt-disconnect").hidden = !account.connected;
  $("#chatgpt-disconnect").disabled = account.pending;
  $("#chatgpt-usage").hidden = !account.connected;
  $("#chatgpt-status").textContent = account.pending
    ? "Finish signing in and approving plan usage in your browser."
    : account.error || (account.connected
      ? `Connected${account.email ? ` as ${account.email}` : ""}. ${account.has_models ? "ChatGPT plan usage is enabled." : "No models are available for this account."}`
      : "ChatGPT is disconnected.");
  if (account.pending) {
    chatgptTimer = setTimeout(() => loadChatGPT(keychainAvailable).catch((err) => flash(err.message, true)), 1500);
  }
}

async function connectChatGPT(event) {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const path = button.id === "chatgpt-new-account" ? "/ui/api/chatgpt/connect?new_account=true" : "/ui/api/chatgpt/connect";
    await api(path, {});
    await loadChatGPT();
  } catch (err) {
    button.disabled = false;
    flash(err.message, true);
  }
}

$("#chatgpt-connect").addEventListener("click", connectChatGPT);
$("#chatgpt-new-account").addEventListener("click", connectChatGPT);

$("#chatgpt-disconnect").addEventListener("click", async (event) => {
  const button = event.currentTarget;
  button.disabled = true;
  try {
    const result = await api("/ui/api/chatgpt/disconnect", {});
    await loadChatGPT();
    if (!result.revoked) flash("Disconnected locally. Check ChatGPT settings to revoke remote access.", true);
  } catch (err) {
    button.disabled = false;
    flash(err.message, true);
  }
});

async function saveKey(name, value) {
  try {
    await api("/ui/api/keys", { name, value });
    flash(value ? "Key saved in the keychain." : "Key removed.");
    await loadState();
  } catch (err) {
    flash(err.message, true);
  }
}

$("#gateway-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/ui/api/gateway/login", { url: f.url.value, email: f.email.value, password: f.password.value });
    f.password.value = "";
    flash("Signed in.");
    await loadState();
  } catch (err) {
    flash(err.message, true);
  }
});

$("#gateway-logout").addEventListener("click", async () => {
  try {
    await api("/ui/api/gateway/logout", {});
    flash("Signed out.");
    await loadState();
  } catch (err) {
    flash(err.message, true);
  }
});

$("#provider-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/ui/api/settings", { LLM_PROVIDER: f.LLM_PROVIDER.value, HF_BASE_URL: f.HF_BASE_URL.value, HF_MODEL: f.HF_MODEL.value });
    flash("Saved.");
    await loadState();
  } catch (err) {
    flash(err.message, true);
  }
});

$("#crash").addEventListener("change", async (e) => {
  try {
    await api("/ui/api/settings", { CRASH_REPORTS: e.target.checked });
    flash(e.target.checked ? "Crash reports on." : "Crash reports off.");
  } catch (err) {
    e.target.checked = !e.target.checked;
    flash(err.message, true);
  }
});

// ---------- metrics ----------

async function loadMetrics() {
  const m = await api("/ui/api/metrics");
  fillTable($("#llm-table"), Object.entries(m.llm).map(([p, v]) => [
    p, v.calls, `${(v.error_rate * 100).toFixed(1)}%`, v.retries,
    pair(ms(v.latency_ms_p50), ms(v.latency_ms_p95)), pair(ms(v.ttft_ms_p50), ms(v.ttft_ms_p95)),
    v.tokens_per_sec_p50, `${v.input_tokens} / ${v.output_tokens}${v.estimated_tokens ? " (some estimated)" : ""}`,
  ]));
  const c = m.cache;
  $("#cache-line").textContent = `Response cache: ${c.hits} hits, ${c.misses} misses` +
    (c.hit_rate === null ? "." : ` (${(c.hit_rate * 100).toFixed(0)}% hit rate).`);
  fillTable($("#job-table"), Object.entries(m.jobs).map(([k, v]) => [
    k, v.done, v.failed, pair(v.seconds_p50?.toFixed(1), v.seconds_p95?.toFixed(1)),
  ]));
  fillTable($("#usage-table"), m.usage.slice().reverse().map((u) => [
    u.day, u.provider, u.model, u.task, u.requests, u.input_tokens, u.output_tokens,
  ]));
}

// ---------- logs ----------

async function loadLogs() {
  const f = $("#log-form");
  const params = new URLSearchParams({ level: f.level.value, request_id: f.request_id.value, q: f.q.value, limit: "300" });
  const data = await api(`/ui/api/logs?${params}`);
  $("#log-file").textContent = data.file;
  const list = $("#log-lines");
  const atBottom = list.scrollHeight - list.scrollTop - list.clientHeight < 40;
  list.replaceChildren();
  for (const entry of data.entries) {
    const li = document.createElement("li");
    li.className = `lvl-${entry.level || "info"}`;
    const meta = document.createElement("span");
    meta.className = "meta";
    meta.textContent = `${(entry.ts || "").replace("T", " ").slice(0, 19)} ${(entry.level || "").toUpperCase()} ${entry.logger || ""}`;
    li.appendChild(meta);
    if (entry.request_id) {
      const rid = document.createElement("button");
      rid.type = "button";
      rid.className = "rid";
      rid.textContent = entry.request_id.slice(0, 12);
      rid.title = "Show only this job";
      rid.addEventListener("click", () => { f.request_id.value = entry.request_id; loadLogs(); });
      li.appendChild(rid);
    }
    const msg = document.createElement("span");
    const extra = Object.entries(entry)
      .filter(([k, v]) => !["ts", "level", "logger", "msg", "request_id", "exc"].includes(k) && v !== null)
      .map(([k, v]) => `${k}=${v}`).join(" ");
    msg.textContent = ` ${entry.msg || ""}${extra ? "  " + extra : ""}`;
    li.appendChild(msg);
    if (entry.exc) {
      const pre = document.createElement("pre");
      pre.textContent = entry.exc;
      li.appendChild(pre);
    }
    list.appendChild(li);
  }
  if (atBottom) list.scrollTop = list.scrollHeight;
}

$("#log-form").addEventListener("submit", (e) => { e.preventDefault(); loadLogs().catch((err) => flash(err.message, true)); });

// ---------- tabs ----------

function show(tab) {
  document.querySelectorAll(".tab").forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
  document.querySelectorAll(".panel").forEach((p) => (p.hidden = p.id !== tab));
  clearInterval(followTimer);
  clearTimeout(chatgptTimer);
  JCBoard.stop();
  const load = { boards: JCBoard.load, tools: JCTools.load, settings: loadState, metrics: loadMetrics, logs: loadLogs }[tab];
  load().catch((err) => flash(err.message, true));
  if (tab === "metrics") followTimer = setInterval(() => loadMetrics().catch(() => {}), 5000);
  if (tab === "logs") followTimer = setInterval(() => { if ($("#log-form").follow.checked) loadLogs().catch(() => {}); }, 3000);
}

document.querySelectorAll(".tab").forEach((b) => b.addEventListener("click", () => show(b.dataset.tab)));
// /ui/#settings etc. (the board page's menu links here); the boards list otherwise.
const asked = location.hash.slice(1);
show(document.querySelector(`.tab[data-tab="${CSS.escape(asked)}"]`) ? asked : "boards");
