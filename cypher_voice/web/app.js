"use strict";
// Cypher Voice web client. No framework, no build step.
// All agent text is rendered with textContent (never innerHTML).

const $ = (id) => document.getElementById(id);
const state = {
  me: null,
  sessions: new Map(),   // id -> summary
  details: new Map(),    // id -> {items: [], permissions: []}
  current: null,
  speak: localStorage.getItem("cv-speak") !== "0",
  speakFor: new Set(),   // sessions whose next reply this device should speak
  ws: null,
  wsDelay: 1000,
  folder: null,
};

// ---------------------------------------------------------------- api
async function api(path, opts = {}) {
  const init = { method: opts.method || "GET", credentials: "same-origin", headers: {} };
  if (opts.json !== undefined) {
    init.headers["Content-Type"] = "application/json";
    init.body = JSON.stringify(opts.json);
  } else if (opts.body !== undefined) {
    init.body = opts.body;
    if (opts.type) init.headers["Content-Type"] = opts.type;
  }
  const r = await fetch(path, init);
  if (r.status === 401) { showUnpaired(); throw new Error("not paired"); }
  if (opts.raw) return r;
  const data = r.headers.get("content-type")?.includes("json") ? await r.json() : {};
  if (!r.ok) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

function toast(msg, ms = 3500) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => t.classList.add("hidden"), ms);
}

// ---------------------------------------------------------------- views
function show(view) {
  for (const v of ["unpaired", "home", "session"]) $(v).classList.toggle("hidden", v !== view);
  $("composer").classList.toggle("hidden", view === "unpaired");
  $("back").classList.toggle("hidden", view !== "session");
  $("text").placeholder = view === "session" ? "Message this session" : "Type a command, e.g. new session in my-app";
}

function showUnpaired(msg) {
  show("unpaired");
  $("title").textContent = "Cypher Voice";
  if (msg) $("pair-error").textContent = msg;
}

function statusLabel(s) {
  return { starting: "starting", idle: "ready", working: "working", waiting: "needs you",
           exited: "exited", stopped: "stopped", error: "error" }[s] || s;
}

function renderList() {
  const ul = $("session-list");
  ul.replaceChildren();
  const list = [...state.sessions.values()].sort((a, b) => a.handle - b.handle);
  $("empty").classList.toggle("hidden", list.length > 0);
  for (const s of list) {
    const li = document.createElement("li");
    li.className = "session-card";
    li.tabIndex = 0;
    const h = document.createElement("div");
    h.className = "row between";
    const name = document.createElement("b");
    name.textContent = `${s.handle}. ${s.title}`;
    const st = document.createElement("span");
    st.className = `badge st-${s.status}`;
    st.textContent = statusLabel(s.status) + (s.pending_permissions ? ` (${s.pending_permissions})` : "");
    h.append(name, st);
    const sub = document.createElement("div");
    sub.className = "muted small mono";
    sub.textContent = `${s.agent_title} - ${s.cwd}`;
    li.append(h, sub);
    li.onclick = () => openSession(s.id);
    li.onkeydown = (e) => { if (e.key === "Enter") openSession(s.id); };
    ul.append(li);
  }
}

async function openSession(id) {
  state.current = id;
  history.replaceState(null, "", "#s=" + id);
  show("session");
  try {
    const d = await api(`/api/sessions/${id}`);
    state.sessions.set(id, d);
    state.details.set(id, { items: d.items, permissions: d.permissions, last_reply: d.last_reply });
  } catch (e) { toast(e.message); goHome(); return; }
  renderSession();
}

function goHome() {
  state.current = null;
  history.replaceState(null, "", location.pathname);
  $("title").textContent = "Cypher Voice";
  show("home");
  renderList();
}

function renderSession() {
  const id = state.current;
  const s = state.sessions.get(id);
  const d = state.details.get(id);
  if (!s || !d) return;
  $("title").textContent = `${s.handle}. ${s.title}`;
  $("s-agent").textContent = s.agent_name || s.agent_title;
  $("s-status").textContent = statusLabel(s.status);
  $("s-status").className = `badge st-${s.status}`;
  $("s-skip").classList.toggle("hidden", !s.skip_permissions);
  $("s-cwd").textContent = s.cwd;
  const tr = $("transcript");
  const nearBottom = tr.scrollHeight - tr.scrollTop - tr.clientHeight < 80;
  tr.replaceChildren(...d.items.map(renderItem));
  if (nearBottom) tr.scrollTop = tr.scrollHeight;
  renderPermissions();
}

function renderItem(it) {
  const div = document.createElement("div");
  div.className = `item ${it.role}`;
  if (it.role === "tool" || it.role === "thought" || it.role === "plan") {
    const det = document.createElement("details");
    const sum = document.createElement("summary");
    sum.textContent = it.role === "tool" ? `${it.text}${it.status ? "  [" + it.status + "]" : ""}`
                    : it.role === "plan" ? "Plan" : "Thinking";
    const pre = document.createElement("pre");
    pre.textContent = it.role === "tool" ? (it.detail || "") : it.text;
    det.append(sum, pre);
    div.append(det);
  } else {
    div.textContent = it.text;
  }
  return div;
}

function renderPermissions() {
  const box = $("permissions");
  box.replaceChildren();
  const d = state.details.get(state.current);
  if (!d) return;
  for (const p of d.permissions) {
    const card = document.createElement("div");
    card.className = "perm";
    const t = document.createElement("b");
    t.textContent = "Permission: " + p.title;
    const pre = document.createElement("pre");
    pre.textContent = p.detail || "";
    const row = document.createElement("div");
    row.className = "row gap wrap";
    for (const o of p.options) {
      const b = document.createElement("button");
      b.textContent = o.name;
      b.className = o.kind.startsWith("allow") ? "primary" : "danger";
      b.onclick = () => answerPermission(p.id, o.id);
      row.append(b);
    }
    card.append(t, pre, row);
    box.append(card);
  }
}

async function answerPermission(pid, optionId) {
  try {
    await api(`/api/sessions/${state.current}/permissions/${pid}`, { method: "POST", json: { option_id: optionId } });
  } catch (e) { toast(e.message); }
}

// ---------------------------------------------------------------- events
function connectWS() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/api/ws`);
  state.ws = ws;
  ws.onopen = () => { state.wsDelay = 1000; setConn(true); };
  ws.onclose = () => {
    setConn(false);
    if (!state.me) return;
    setTimeout(connectWS, state.wsDelay);
    state.wsDelay = Math.min(state.wsDelay * 2, 15000);
  };
  ws.onmessage = (m) => { if (m.data !== "pong") onEvent(JSON.parse(m.data)); };
}

function setConn(on) {
  $("conn").className = "dot " + (on ? "on" : "off");
  $("conn").title = on ? "connected" : "disconnected";
}

function onEvent(ev) {
  const sid = ev.session;
  switch (ev.type) {
    case "hello":
      state.sessions.clear();
      for (const s of ev.sessions) state.sessions.set(s.id, s);
      if (state.current && !state.sessions.has(state.current)) goHome();
      else if (state.current) openSession(state.current);
      else renderList();
      return;
    case "session":
      state.sessions.set(sid, ev.summary);
      break;
    case "removed":
      state.sessions.delete(sid);
      state.details.delete(sid);
      if (state.current === sid) { toast("Session stopped."); goHome(); return; }
      break;
    case "item": {
      const d = state.details.get(sid);
      if (d) {
        const i = d.items.findIndex((x) => x.id === ev.item.id);
        if (i >= 0) d.items[i] = ev.item; else d.items.push(ev.item);
      }
      break;
    }
    case "permission": {
      const d = state.details.get(sid);
      if (d && !d.permissions.some((p) => p.id === ev.permission.id)) d.permissions.push(ev.permission);
      if (navigator.vibrate) navigator.vibrate([80, 60, 80]);
      if (state.speakFor.has(sid) || state.current === sid)
        say(`Session ${ev.handle} asks permission: ${ev.permission.title}`);
      if (state.current !== sid) toast(`Session ${ev.handle} needs permission`);
      break;
    }
    case "permission_resolved": {
      const d = state.details.get(sid);
      if (d) d.permissions = d.permissions.filter((p) => p.id !== ev.permission_id);
      break;
    }
    case "turn_end": {
      const d = state.details.get(sid);
      if (d) d.last_reply = ev.reply;
      if (state.speakFor.has(sid)) {
        if (!ev.queued) state.speakFor.delete(sid);
        if (ev.reply) say(ev.reply);
      }
      if (state.current !== sid) toast(`Session ${ev.handle} finished`);
      break;
    }
  }
  if (state.current === sid) renderSession();
  else if (!state.current) renderList();
}

// ---------------------------------------------------------------- speech out
let audioEl = null;
function unlockAudio() {
  // iOS only lets audio play after a user gesture; prime both paths on tap.
  if (!audioEl) { audioEl = new Audio(); audioEl.playsInline = true; }
  try { if (window.speechSynthesis) speechSynthesis.speak(new SpeechSynthesisUtterance("")); } catch (_) {}
}

async function say(text) {
  if (!state.speak || !text || state.me?.tts === "none") return;
  try {
    const r = await api("/api/tts", { method: "POST", json: { text }, raw: true });
    if (!r.ok) throw new Error(`TTS HTTP ${r.status}`);
    if (r.headers.get("X-TTS") === "client") {
      const { text: clean } = await r.json();
      if (!window.speechSynthesis || !clean) return;
      speechSynthesis.cancel();
      speechSynthesis.speak(new SpeechSynthesisUtterance(clean));
      return;
    }
    const blob = await r.blob();
    if (!audioEl) audioEl = new Audio();
    if (audioEl.src) URL.revokeObjectURL(audioEl.src);
    audioEl.src = URL.createObjectURL(blob);
    await audioEl.play();
  } catch (e) { console.warn("speak failed", e); }
}

function stopSpeaking() {
  try { speechSynthesis.cancel(); } catch (_) {}
  if (audioEl) audioEl.pause();
}

// ---------------------------------------------------------------- speech in
let rec = null;
async function toggleMic() {
  unlockAudio();
  stopSpeaking();
  const mode = state.me?.stt;
  if (mode === "browser") return browserRecognize();
  if (rec) { rec.stop(); return; }
  if (!navigator.mediaDevices?.getUserMedia) {
    toast("Microphone needs https:// or localhost. See README (Using it from a phone).", 6000);
    return;
  }
  let stream;
  try { stream = await navigator.mediaDevices.getUserMedia({ audio: true }); }
  catch (e) { toast("Microphone blocked: " + e.message); return; }
  const mime = ["audio/webm;codecs=opus", "audio/mp4", "audio/ogg"].find((m) => MediaRecorder.isTypeSupported?.(m)) || "";
  rec = new MediaRecorder(stream, mime ? { mimeType: mime } : undefined);
  const chunks = [];
  rec.ondataavailable = (e) => e.data.size && chunks.push(e.data);
  rec.onstop = async () => {
    stream.getTracks().forEach((t) => t.stop());
    $("mic").classList.remove("live");
    const type = rec.mimeType || mime || "audio/webm";
    rec = null;
    const blob = new Blob(chunks, { type });
    if (blob.size < 1000) { toast("Didn't hear anything."); return; }
    toast("Transcribing...");
    try {
      const { text } = await api("/api/stt", { method: "POST", body: blob, type: type.split(";")[0] });
      if (!text) { toast("Didn't catch that."); return; }
      await runCommand(text, true);
    } catch (e) { toast(e.message); }
  };
  rec.start();
  $("mic").classList.add("live");
  toast("Listening... tap again to send", 60000);
}

function browserRecognize() {
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  if (!SR) { toast("This browser has no speech recognition. Type instead, or enable server STT."); return; }
  const r = new SR();
  r.lang = navigator.language || "en-US";
  r.interimResults = false;
  r.onresult = (e) => runCommand(e.results[0][0].transcript, true);
  r.onerror = (e) => toast("Speech error: " + e.error);
  r.onend = () => $("mic").classList.remove("live");
  $("mic").classList.add("live");
  toast("Listening...", 8000);
  r.start();
}

// ---------------------------------------------------------------- commands
async function runCommand(text, spoken, direct = false) {
  text = text.trim();
  if (!text) return;
  if (spoken) toast("You: " + text, 5000);
  try {
    const res = await api("/api/command", { method: "POST", json: { text, current: state.current, direct } });
    if (res.session && (res.action === "send" || res.action === "new") && (spoken || state.speak)) {
      if (spoken) state.speakFor.add(res.session);
    }
    if (res.say) { toast(res.say, 5000); if (spoken) say(res.say); }
    if (res.action === "new" && res.session) openSession(res.session);
    if (res.action === "stop" && res.session === state.current) goHome();
  } catch (e) {
    toast(e.message, 6000);
    if (spoken) say(e.message);
  }
}

// ---------------------------------------------------------------- new session dialog
async function openNewDialog() {
  const sel = $("nf-agent");
  sel.replaceChildren(...state.me.agents.map((a) => {
    const o = document.createElement("option");
    o.value = a.id; o.textContent = a.title;
    if (a.id === state.me.default_agent) o.selected = true;
    return o;
  }));
  $("nf-skip-wrap").classList.toggle("hidden", !state.me.allow_skip);
  $("nf-skip").checked = false;
  $("nf-error").textContent = "";
  $("nf-title").value = ""; $("nf-prompt").value = "";
  state.folder = null;
  await browse("");
  $("new-dialog").showModal();
}

async function browse(path) {
  try {
    const res = await api("/api/folders?path=" + encodeURIComponent(path));
    state.folder = res.path || null;
    state.folderParent = res.parent;
    $("nf-path").textContent = res.path || "Choose a folder";
    $("nf-up").disabled = !res.path;
    $("nf-dirs").replaceChildren(...res.dirs.map((d) => {
      const li = document.createElement("li");
      li.textContent = "\u{1F4C1} " + d.name;
      li.onclick = () => browse(d.path);
      return li;
    }));
  } catch (e) { $("nf-error").textContent = e.message; }
}

async function createSession(ev) {
  ev.preventDefault();
  if (!state.folder) { $("nf-error").textContent = "Open the folder the agent should work in."; return; }
  const btn = $("nf-create");
  btn.disabled = true; btn.textContent = "Starting...";
  try {
    const s = await api("/api/sessions", { method: "POST", json: {
      agent: $("nf-agent").value, folder: state.folder, title: $("nf-title").value,
      prompt: $("nf-prompt").value, skip_permissions: $("nf-skip").checked,
    } });
    state.sessions.set(s.id, s);
    $("new-dialog").close();
    if ($("nf-prompt").value.trim()) state.speakFor.add(s.id);
    openSession(s.id);
  } catch (e) { $("nf-error").textContent = e.message; }
  finally { btn.disabled = false; btn.textContent = "Start"; }
}

// ---------------------------------------------------------------- boot
async function pairFromFragment() {
  const m = location.hash.match(/^#pair=([A-Za-z0-9_-]+)$/);
  if (!m) return;
  history.replaceState(null, "", location.pathname);  // drop the code from the address bar
  const name = (navigator.userAgentData?.platform || navigator.platform || "browser").slice(0, 40);
  const r = await fetch("/api/pair", { method: "POST", credentials: "same-origin",
    headers: { "Content-Type": "application/json" }, body: JSON.stringify({ code: m[1], name }) });
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    $("pair-error").textContent = d.error || "Pairing failed.";
  }
}

function bindUI() {
  $("back").onclick = goHome;
  $("new-btn").onclick = openNewDialog;
  $("new-form").addEventListener("submit", (e) => {
    if (e.submitter?.value === "ok") createSession(e);
  });
  $("nf-up").onclick = () => browse(state.folderParent || "");
  $("nf-skip").onchange = (e) => {
    if (e.target.checked && !confirm("Skip permission prompts for this session?\n\nThe agent will edit files and run " +
        "commands in this folder without asking. Use only in a throwaway or version-controlled folder.")) {
      e.target.checked = false;
    }
  };
  $("composer").onsubmit = (e) => {
    e.preventDefault();
    const t = $("text").value;
    $("text").value = "";
    runCommand(t, false, !!state.current);
  };
  $("text").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("composer").requestSubmit(); }
  });
  $("mic").onclick = toggleMic;
  $("cancel-btn").onclick = () => api(`/api/sessions/${state.current}/cancel`, { method: "POST" }).catch((e) => toast(e.message));
  $("stop-btn").onclick = async () => {
    if (!confirm("Stop this session? The agent process will be ended.")) return;
    try { await api(`/api/sessions/${state.current}`, { method: "DELETE" }); } catch (e) { toast(e.message); }
  };
  $("replay-btn").onclick = () => {
    unlockAudio();
    const d = state.details.get(state.current);
    if (d?.last_reply) { const was = state.speak; state.speak = true; say(d.last_reply); state.speak = was; }
    else toast("No reply yet.");
  };
  const sp = $("speak-toggle");
  const paintSpeak = () => { sp.setAttribute("aria-pressed", String(state.speak)); sp.classList.toggle("off", !state.speak); };
  paintSpeak();
  sp.onclick = () => { state.speak = !state.speak; localStorage.setItem("cv-speak", state.speak ? "1" : "0"); paintSpeak(); if (!state.speak) stopSpeaking(); };
  $("menu-btn").onclick = () => $("menu").classList.toggle("hidden");
  $("pair-btn").onclick = async () => {
    $("menu").classList.add("hidden");
    try {
      const res = await api("/api/pair/new", { method: "POST" });
      const img = document.createElement("img");
      img.src = res.qr; img.alt = "Pairing QR code";
      $("pair-qr").replaceChildren(img);
      $("pair-url").textContent = res.url;
      $("pair-dialog").showModal();
    } catch (e) { toast(e.message); }
  };
  $("devices-btn").onclick = async () => {
    $("menu").classList.add("hidden");
    const res = await api("/api/devices");
    $("devices-list").replaceChildren(...res.devices.map((d) => {
      const li = document.createElement("li");
      li.textContent = `${d.name} (paired ${new Date(d.created * 1000).toLocaleDateString()})${d.id === res.you ? " - this browser" : ""} `;
      const b = document.createElement("button");
      b.textContent = "Revoke"; b.className = "small-btn danger";
      b.onclick = async () => { await api(`/api/devices/${d.id}`, { method: "DELETE" }); li.remove(); };
      li.append(b);
      return li;
    }));
    $("devices-dialog").showModal();
  };
  $("logout-btn").onclick = async () => {
    if (!confirm("Unpair this browser?")) return;
    await api("/api/logout", { method: "POST" }).catch(() => {});
    location.reload();
  };
}

async function boot() {
  bindUI();
  await pairFromFragment();
  try { state.me = await api("/api/me"); } catch (_) { return; }
  $("about").textContent = `v${state.me.version} - speech in: ${state.me.stt}, out: ${state.me.tts}, router: ${state.me.router}`;
  if (state.me.stt === "none") $("mic").classList.add("hidden");
  const m = location.hash.match(/^#s=([0-9a-f]+)$/);
  show("home");
  connectWS();
  if (m) openSession(m[1]);
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/sw.js").catch(() => {});
}

boot();
