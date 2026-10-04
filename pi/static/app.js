"use strict";

const POLL_MS = 5000;          // normal refresh
const WAKING_POLL_MS = 2000;   // refresh while waiting for the PC to come up
const WAKE_TIMEOUT_S = 180;    // give up waiting after this

const $ = (id) => document.getElementById(id);
let waking = null;   // {start: ms} while a wake is in progress
let timer = null;
let lastOk = 0;
let ledsPending = false;
let lightsPending = false;
let notifyPending = false;
let sleepPending = false;
let roomPending = false;
let pendingOpen = null;        // session id from "#s=<id>" (tapped notification), opened after render
const openChats = new Set();   // which session chats are expanded, kept across refreshes

function fmtDuration(s) {
  if (s == null) return "";
  if (s < 90) return `${Math.round(s)} s`;
  const m = Math.round(s / 60);
  if (m < 90) return `${m} min`;
  const h = Math.floor(m / 60);
  if (h < 48) return `${h} h ${m % 60} min`;
  return `${Math.floor(h / 24)} d ${h % 24} h`;
}

function setCard(id, cls, text) {
  const card = $(id);
  card.className = `card ${cls}`;
  card.querySelector(".detail").textContent = text;
}

function folderName(cwd) {
  const parts = (cwd || "").split(/[\\/]/).filter(Boolean);
  return parts[parts.length - 1] || cwd;
}

function render(s) {
  const on = s.pc.online;
  const a = s.agent;

  // Headline and button
  // Pick up a wake started earlier or from another device.
  if (!on && !waking && s.last_wake && s.now - s.last_wake < WAKE_TIMEOUT_S) {
    waking = { start: Date.now() - (s.now - s.last_wake) * 1000 };
  }

  const btn = $("wake");
  btn.classList.remove("is-on", "is-busy", "is-unknown");
  if (on) {
    waking = null;
    $("headline").textContent = "PC is on";
    $("headline").className = "headline on";
    btn.classList.add("is-on");
    btn.disabled = true;
    $("wakeLabel").textContent = "Running";
  } else if (waking) {
    const secs = Math.round((Date.now() - waking.start) / 1000);
    if (secs > WAKE_TIMEOUT_S) {
      waking = null;
      note("No response after 3 minutes. Is the PC shut down with ErP on, or unplugged?", true);
    } else {
      $("headline").textContent = "Waking…";
      $("headline").className = "headline";
      btn.classList.add("is-busy");
      btn.disabled = true;
      $("wakeLabel").textContent = `${secs} s`;
    }
  }
  if (!on && !waking) {
    $("headline").textContent = "PC is off or asleep";
    $("headline").className = "headline off";
    btn.disabled = false;
    $("wakeLabel").textContent = "Wake PC";
  }

  // PC card
  const ip = s.pc.ip || "address unknown";
  const pcBits = [ip];
  if (on) pcBits.push(`${s.pc.ping_ms} ms`);
  if (on && a.fresh && a.uptime_s != null) pcBits.push(`up ${fmtDuration(a.uptime_s)}`);
  setCard("cardPc", on ? "ok" : "", on ? pcBits.join(" · ") : `${ip} · no ping reply`);

  // Apollo card
  const svc = s.apollo.service ? ` · service ${s.apollo.service}` : "";
  if (s.apollo.up) setCard("cardApollo", "ok", `Web UI port ${s.apollo.port} open${svc}`);
  else if (on) setCard("cardApollo", "bad", `Web UI port ${s.apollo.port} closed${svc}`);
  else setCard("cardApollo", "", "PC is off");

  // Sessions card: folders (one Remote Control server each) with their chats inside.
  const list = $("cardSessions").querySelector(".sessions");
  list.replaceChildren();
  $("sessionsBox").classList.toggle("empty", !(a.fresh && a.sessions.length));
  if (!a.fresh) {
    const why = !on ? "PC is off"
      : "Agent not reporting. Nobody logged in yet, or the agent isn't running.";
    setCard("cardSessions", on ? "warn" : "", why);
  } else {
    const folders = new Map();
    for (const sess of a.sessions) {
      if (!folders.has(sess.cwd)) folders.set(sess.cwd, []);
      folders.get(sess.cwd).push(sess);
    }
    // An idle Remote Control session with no messages is just the server waiting: not a chat.
    const isChat = (x) => !(x.kind === "remote" && !(x.chat && x.chat.count));
    const chats = a.sessions.filter(isChat);
    const busy = chats.filter((x) => x.status === "busy").length;
    const needy = chats.filter((x) => x.status === "waiting").length;
    setCard("cardSessions", needy ? "warn" : folders.size ? "ok" : "bad", folders.size
      ? `${plural(chats.length, "chat")} in ${plural(folders.size, "folder")}${busy ? ` · ${busy} working` : ""}${needy ? ` · ${needy} need${needy === 1 ? "s" : ""} you` : ""}`
      : "None running");

    const sortedFolders = [...folders.entries()].sort((x, y) => x[0].localeCompare(y[0]));
    for (const [cwd, sessions] of sortedFolders) {
      const folderChats = sessions.filter(isChat)
        .sort((x, y) => (y.updated || 0) - (x.updated || 0));
      const remote = sessions.some((x) => x.kind === "remote");
      const working = folderChats.filter((x) => x.status === "busy").length;

      const li = document.createElement("li");
      const box = expandable("folder", `f:${cwd}`);
      const sum = document.createElement("summary");
      const top = row(folderName(cwd), remote ? ["badge", "Remote Control"] : null);
      const meta = line("meta", `${plural(folderChats.length, "chat")}${working ? ` · ${working} working` : ""}`);
      sum.append(top, meta, line("path", cwd));

      const inner = document.createElement("ul");
      inner.className = "chats";
      if (!folderChats.length) inner.append(line("empty-chat", "No chats yet."));
      for (const sess of folderChats) {
        const cli = document.createElement("li");
        cli.dataset.sid = sess.id || "";
        const cbox = expandable("chat", `c:${sess.id || sess.name}`);
        const csum = document.createElement("summary");
        const busyNow = sess.status === "busy";
        const waitNow = sess.status === "waiting";
        const pill = waitNow ? ["pill waiting", sess.waiting_for === "permission prompt" ? "needs permission"
          : sess.waiting_for === "input needed" ? "asks you" : "waiting"]
          : [busyNow ? "pill busy" : "pill", busyNow ? "working" : "idle"];
        const ctop = row(sess.title || sess.name, pill);
        const where = sess.kind === "remote" ? "Remote Control" : sess.kind === "desktop" ? "Desktop app" : "Terminal";
        const when = sess.updated ? ` · active ${fmtDuration(Math.max(0, s.now - sess.updated))} ago` : "";
        csum.append(ctop);
        if (sess.activity) csum.append(line(busyNow ? "doing now" : "doing", sess.activity));
        csum.append(line("meta", `${where}${when}`));
        cbox.append(csum, renderChat(sess.chat));
        cli.append(cbox);
        inner.append(cli);
      }
      box.append(sum, inner);
      li.append(box);
      list.append(li);
    }
  }

  renderNotify(s.notify);
  renderSleep(s.autosleep, s.now);
  renderVault(s.vault);
  renderRoom(s.room, s.now);
  if (pendingOpen) openSession(a.fresh);

  // PC lights card: shown while the agent reports (it applies the change through OpenRGB)
  const pl = s.pc_lights || {};
  $("cardPcLights").hidden = !(a.fresh || pl.want);
  if (!lightsPending) {
    const want = pl.want || pl.applied;
    $("pcLights").checked = want === "on";
    $("pcLights").disabled = !a.fresh;
    let text;
    if (!a.fresh) text = "PC agent not reporting";
    else if (!pl.want) text = "Not controlled yet";
    else if (pl.applied !== pl.want) text = pl.want === "on" ? "Turning on… (up to 15 s)" : "Turning off… (up to 15 s)";
    else text = pl.applied === "on" ? "On" : "Off (motherboard and GPU)";
    setCard("cardPcLights", pl.applied === "on" && pl.want === "on" ? "ok" : "", text);
  }

  // Pi lights card (hidden when pi-leds isn't installed)
  $("cardPiLeds").hidden = s.pi_leds == null;
  if (s.pi_leds != null && !ledsPending) {
    const on = s.pi_leds === "on";
    $("piLeds").checked = on;
    setCard("cardPiLeds", on ? "ok" : "", on ? "On" : "Off (board and Ethernet LEDs)");
  }

  if (!waking && s.last_wake && s.now - s.last_wake < 600 && !$("wakeNote").classList.contains("err")) {
    note(`Wake packet sent ${fmtDuration(s.now - s.last_wake)} ago`);
  }
}

// Notifications card: mute switch on the card, settings and recent events inside.
function renderNotify(n) {
  if (!n) return;
  const st = n.settings;
  if (!notifyPending) {
    $("notifyOn").checked = !st.muted;
    let text = st.muted ? "Muted" : "On";
    if (!st.muted && st.quiet_on) text += ` · quiet ${st.quiet_from}–${st.quiet_to}`;
    if (!st.muted && st.away_only) text += " · only when away";
    setCard("cardNotify", st.muted ? "" : "ok", text);
  }
  // Don't overwrite a field while it is being edited.
  if (!$("notifyBox").contains(document.activeElement)) {
    $("quietOn").checked = st.quiet_on;
    $("quietFrom").value = st.quiet_from;
    $("quietTo").value = st.quiet_to;
    $("awayOnly").checked = st.away_only;
    $("stuckMin").value = st.stuck_min;
  }
  const list = $("cardNotify").querySelector(".events");
  list.replaceChildren();
  if (!n.recent.length) list.append(line("hint", "Nothing yet."));
  for (const e of n.recent) {
    const li = document.createElement("li");
    const when = new Date(e.at * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
    const how = !e.deliver ? `held: ${e.why}` : e.quiet ? "sent silently (quiet hours)" : "sent";
    li.append(line("ev-title", e.title), line("ev-body", e.body), line("ev-meta", `${when} · ${how}`));
    list.append(li);
  }
}

// Auto-sleep card: on/off switch on the card; idle time, keep-awake, weekly savings and log inside.
function renderSleep(x, now) {
  if (!x) return;
  const st = x.settings;
  const n = x.now;
  const hm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const kept = st.keep_awake_until > now;
  if (!sleepPending) {
    $("sleepOn").checked = st.enabled;
    let text, cls = st.enabled ? "ok" : "";
    if (!st.enabled) text = "Off";
    else if (!n) text = `After ${st.idle_min} min without input · PC not reporting`;
    else if (n.warning) { text = `Going to sleep at ${hm(n.sleep_at)}`; cls = "warn"; }
    else if (n.blockers.length) text = `Stays awake: ${n.blockers[0]}${n.blockers.length > 1 ? ` (+${n.blockers.length - 1})` : ""}`;
    else {
      const left = Math.max(0, Math.ceil((n.limit_s - n.input_idle_s) / 60));
      text = `No input for ${Math.floor(n.input_idle_s / 60)} min · sleeps in about ${left} min`;
    }
    setCard("cardSleep", cls, text);
  }
  $("sleepWhy").textContent = n && n.blockers.length > 1 ? `Keeping it awake: ${n.blockers.join(", ")}.` : "";
  if (!$("sleepBox").contains(document.activeElement)) {
    $("sleepIdle").value = st.idle_min;
    $("keepOn").checked = kept;
    if (kept) $("keepUntil").value = new Date(st.keep_awake_until * 1000).toTimeString().slice(0, 5);
    else if (!$("keepUntil").value) $("keepUntil").value = "23:00";
  }
  const w = x.week;
  $("sleepWeek").textContent = `Slept ${w.auto_h.toFixed(1)} h automatically, saving about ${w.kwh.toFixed(2)} kWh`
    + (w.all_h > w.auto_h ? ` (all sleeps: ${w.all_h.toFixed(1)} h).` : ".");
  const p = x.power;
  $("sleepPower").textContent = `Awake and idle the PC draws about ${p.awake_w} W at the wall: CPU + GPU `
    + `${p.cpu_gpu_idle_w} W (${p.measured ? "measured by the PC: CPU package via RAPL, GPU via nvidia-smi" : "a guess until the first idle measurement"})`
    + ` plus an estimated ${p.rest_w} W for the rest, at ${Math.round(p.psu_eff * 100)} % PSU efficiency. `
    + `Asleep (S3) it draws an estimated ${p.s3_w} W, so each hour asleep saves about ${p.saved_w} Wh.`;
  const list = $("sleepLog");
  list.replaceChildren();
  if (!x.recent.length) list.append(line("hint", "No sleeps logged yet."));
  for (const r of x.recent) {
    const li = document.createElement("li");
    const day = new Date(r.sleep * 1000).toLocaleDateString([], { weekday: "short" });
    const woke = /PCI Express|Ethernet|Network/i.test(r.source) ? "network (Wake-on-LAN)" : (r.source || "unknown");
    li.append(line("ev-title", `${day} ${hm(r.sleep)} → ${hm(r.wake)} · ${fmtDuration(r.wake - r.sleep)}`),
      line("ev-meta", `${r.auto ? "Auto sleep" : "Manual sleep"} · woken by ${woke}`));
    list.append(li);
  }
}

async function saveSleep(change) {
  sleepPending = true;
  try {
    const r = await fetch("/api/autosleep", {
      method: "POST",
      headers: { "X-Requested-With": "pc-waker", "Content-Type": "application/json" },
      body: JSON.stringify(change),
    });
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  } catch (e) {
    $("sleepWhy").textContent = `Couldn't save: ${e.message}`;
  }
  sleepPending = false;
  refresh();
}

// "Keep awake until HH:MM": today, or tomorrow if that time has already passed.
function keepUntilEpoch() {
  const [h, m] = ($("keepUntil").value || "23:00").split(":").map(Number);
  const t = new Date();
  t.setHours(h, m, 0, 0);
  if (t <= new Date()) t.setDate(t.getDate() + 1);
  return t.getTime() / 1000;
}

// Room card: presence from the ESP32 Wi-Fi sensor, live signal graph, today's visits, settings.
function renderRoom(r, now) {
  $("cardRoom").hidden = !r || !(r.sensor || r.last_motion);
  if (!r || $("cardRoom").hidden) return;
  const st = r.settings;
  const hm = (t) => new Date(t * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  if (!roomPending) {
    let cls, text;
    if (!r.fresh) {
      cls = "warn";
      text = r.sensor ? `Sensor offline · last data ${fmtDuration(r.sensor.age_s)} ago` : "Sensor offline";
    } else if (r.threshold == null) {
      cls = ""; text = "Learning what a quiet room looks like…";
    } else if (r.present) {
      cls = "ok";
      text = `Someone is here · moved ${fmtDuration(Math.max(0, now - r.last_motion))} ago`;
    } else {
      cls = "";
      text = r.last_motion ? `Empty · last movement ${fmtDuration(now - r.last_motion)} ago` : "Empty";
    }
    setCard("cardRoom", cls, text);
  }
  if (!$("roomBox").contains(document.activeElement)) {
    $("roomBlock").checked = st.block_sleep;
    $("roomPresent").value = st.present_min;
    $("roomWake").checked = st.wake_on_enter;
    $("roomFrom").value = st.wake_from;
    $("roomTo").value = st.wake_to;
    $("roomEmpty").value = st.empty_min;
    $("roomSens").value = st.sensitivity;
    $("roomFixed").value = st.threshold || 0;
  }
  if ($("roomBox").open) drawRoomChart(r);

  // Today: green = someone here, amber tick = PC woken by the sensor, white = now.
  const day0 = new Date(); day0.setHours(0, 0, 0, 0);
  const t0 = day0.getTime() / 1000;
  const pct = (t) => `${Math.min(100, Math.max(0, (t - t0) / 864))}%`;
  const bar = $("roomToday");
  bar.replaceChildren();
  for (const [a, b] of r.today) {
    const seg = document.createElement("span");
    seg.style.left = pct(a);
    seg.style.width = `${Math.max(0, (b - a) / 864)}%`;
    seg.title = `${hm(a)}–${hm(b)}`;
    bar.append(seg);
  }
  for (const w of r.wakes) {
    if (w.at < t0) continue;
    const tick = document.createElement("i");
    tick.style.left = pct(w.at);
    bar.append(tick);
  }
  const nowMark = document.createElement("b");
  nowMark.style.left = pct(now);
  bar.append(nowMark);

  const sn = r.sensor;
  $("roomSensor").textContent = sn
    ? `Sensor ${sn.ip || ""} · firmware ${sn.fw} · Wi-Fi ${sn.rssi} dBm, channel ${sn.channel} · ${sn.frames} packets/s · up ${fmtDuration(sn.uptime_s)}`
      + (r.fresh ? "" : ` · last data ${fmtDuration(sn.age_s)} ago`)
    : "";

  const list = $("roomVisits");
  list.replaceChildren();
  const items = r.visits.map((v) => ({ at: v[0], el: [line("ev-title", `${new Date(v[0] * 1000).toLocaleDateString([], { weekday: "short" })} ${hm(v[0])} → ${r.present && v === r.visits[0] && v[1] >= now - 5 ? "now" : hm(v[1])}`),
    line("ev-meta", `Moving around for ${fmtDuration(v[1] - v[0])}`)] }))
    .concat(r.wakes.map((w) => ({ at: w.at, el: [line("ev-title", `${new Date(w.at * 1000).toLocaleDateString([], { weekday: "short" })} ${hm(w.at)} · PC woken`),
      line("ev-meta", w.sent ? "Someone came in, Wake-on-LAN sent" : "Someone came in, wake not sent (another wake was just sent)")] })))
    .sort((x, y) => y.at - x.at).slice(0, 8);
  if (!items.length) list.append(line("hint", "Nothing yet."));
  for (const it of items) {
    const li = document.createElement("li");
    li.append(...it.el);
    list.append(li);
  }
}

// Last 5 minutes of the sensor's score (log scale) with the motion threshold as a dashed line.
function drawRoomChart(r) {
  const c = $("roomChart");
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth, h = c.clientHeight;
  if (!w) return;
  c.width = Math.round(w * dpr);
  c.height = Math.round(h * dpr);
  const g = c.getContext("2d");
  g.scale(dpr, dpr);
  const css = getComputedStyle(document.documentElement);
  const pts = r.scores.filter((p) => p[1] > 0);
  const vals = pts.map((p) => Math.log10(p[1]));
  if (r.threshold) vals.push(Math.log10(r.threshold));
  if (!pts.length) {
    $("roomChartHint").textContent = r.fresh ? "Waiting for data…" : "No recent data.";
    return;
  }
  let lo = Math.min(...vals), hi = Math.max(...vals);
  if (hi - lo < 1) { const mid = (hi + lo) / 2; lo = mid - 0.5; hi = mid + 0.5; }
  const pad = 6;
  const x = (age) => w - (age / 300) * w;
  const y = (v) => h - pad - ((Math.log10(v) - lo) / (hi - lo)) * (h - 2 * pad);
  g.lineWidth = 1.5;
  g.strokeStyle = css.getPropertyValue("--accent");
  g.beginPath();
  pts.forEach((p, i) => (i ? g.lineTo(x(p[0]), y(p[1])) : g.moveTo(x(p[0]), y(p[1]))));
  g.stroke();
  if (r.threshold) {
    g.strokeStyle = css.getPropertyValue("--warn");
    g.setLineDash([4, 4]);
    g.beginPath();
    g.moveTo(0, y(r.threshold));
    g.lineTo(w, y(r.threshold));
    g.stroke();
    g.setLineDash([]);
    g.fillStyle = css.getPropertyValue("--ok");
    for (const p of pts) if (p[1] > r.threshold) g.fillRect(x(p[0]) - 1.5, y(p[1]) - 1.5, 3, 3);
  }
  $("roomChartHint").textContent = "Signal movement, last 5 minutes. Above the dashed line = movement"
    + (r.threshold ? ` (threshold ${r.threshold.toPrecision(2)}${r.auto && r.baseline ? `, quiet level ${r.baseline.toPrecision(2)}` : ""}).` : ".");
}

async function saveRoom(change) {
  roomPending = true;
  try {
    const r = await fetch("/api/room-settings", {
      method: "POST",
      headers: { "X-Requested-With": "pc-waker", "Content-Type": "application/json" },
      body: JSON.stringify(change),
    });
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  } catch (e) {
    $("roomChartHint").textContent = `Couldn't save: ${e.message}`;
  }
  roomPending = false;
  refresh();
}

async function saveNotify(change) {
  notifyPending = true;
  try {
    const r = await fetch("/api/notify-settings", {
      method: "POST",
      headers: { "X-Requested-With": "pc-waker", "Content-Type": "application/json" },
      body: JSON.stringify(change),
    });
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  } catch (e) {
    $("notifyHint").textContent = `Couldn't save: ${e.message}`;
  }
  notifyPending = false;
  refresh();
}

// Vaultwarden backup card (hidden when Vaultwarden isn't installed on the Pi).
let vaultOpenPending = false;
function renderVault(v) {
  $("cardVault").hidden = !v;
  if (!v) return;
  setCard("cardVault", v.level, v.summary);
  $("cardVault").querySelector(".vault-lines").replaceChildren(...v.lines.map((t) => {
    const li = document.createElement("li");
    li.textContent = t;
    return li;
  }));
  if (vaultOpenPending) {
    vaultOpenPending = false;
    $("vaultBox").open = true;
    $("cardVault").scrollIntoView({ block: "center", behavior: "smooth" });
  }
}

// A tapped notification opens "#s=<session id>": expand that chat and bring it into view.
// Vault alerts open "#vault".
function takeHash() {
  if (location.hash === "#vault") {
    vaultOpenPending = true;
    history.replaceState(null, "", location.pathname);
    return;
  }
  const m = /^#s=([\w-]+)$/.exec(location.hash);
  if (!m) return;
  pendingOpen = m[1];
  history.replaceState(null, "", location.pathname);
}

function openSession(agentFresh) {
  const li = $("cardSessions").querySelector(`li[data-sid="${pendingOpen}"]`);
  if (!li) {
    if (agentFresh) { note("That Claude session has ended."); pendingOpen = null; }
    return;   // otherwise wait for the next report
  }
  pendingOpen = null;
  $("sessionsBox").open = true;
  const chat = li.querySelector("details.chat");
  const folder = li.closest("details.folder");
  for (const d of [folder, chat]) {
    if (d && !d.open) d.open = true;   // the toggle listener remembers it across refreshes
  }
  li.classList.add("flash");
  li.scrollIntoView({ block: "center", behavior: "smooth" });
}

function plural(n, word) {
  return `${n} ${word}${n === 1 ? "" : "s"}`;
}

function line(cls, text) {
  const d = document.createElement("div");
  d.className = cls;
  d.textContent = text;
  return d;
}

// Title on the left, optional [class, text] pill on the right.
function row(title, pill) {
  const r = document.createElement("div");
  r.className = "row";
  const name = document.createElement("span");
  name.className = "name";
  name.textContent = title;
  r.append(name);
  if (pill) {
    const p = document.createElement("span");
    p.className = pill[0];
    p.textContent = pill[1];
    r.append(p);
  }
  return r;
}

// A <details> whose open/closed state survives the 5 s re-render.
function expandable(cls, key) {
  const box = document.createElement("details");
  box.className = cls;
  box.open = openChats.has(key);
  box.addEventListener("toggle", () => {
    if (box.open) openChats.add(key); else openChats.delete(key);
  });
  return box;
}

// The chat behind one session: title, message count, last few messages as bubbles.
function renderChat(chat) {
  const body = document.createElement("div");
  body.className = "chat-body";
  if (!chat || !chat.count) {
    body.textContent = "No messages yet.";
    body.classList.add("empty-chat");
    return body;
  }
  const head = document.createElement("div");
  head.className = "chat-head";
  const shown = chat.messages.length;
  head.textContent = shown < chat.count ? `Last ${shown} of ${chat.count} messages` : `${chat.count} messages`;
  body.append(head);
  for (const m of chat.messages) {
    const b = document.createElement("div");
    b.className = `bubble ${m.role}`;
    b.textContent = m.text;
    body.append(b);
  }
  return body;
}

function note(text, isErr = false) {
  $("wakeNote").textContent = text;
  $("wakeNote").className = isErr ? "note err" : "note";
}

async function refresh() {
  clearTimeout(timer);
  try {
    const r = await fetch("/api/status", { cache: "no-store" });
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    render(await r.json());
    lastOk = Date.now();
  } catch (e) {
    $("headline").textContent = "Can't reach the Pi";
    $("headline").className = "headline off";
    $("wake").classList.add("is-unknown");
    $("wake").disabled = true;
  }
  $("updated").textContent = lastOk ? `Updated ${new Date(lastOk).toLocaleTimeString()}` : "";
  // Poll only while the page is visible: every ping to a sleeping PC is a chance to wake it.
  if (!document.hidden) timer = setTimeout(refresh, waking ? WAKING_POLL_MS : POLL_MS);
}

$("wake").addEventListener("click", async () => {
  $("wake").disabled = true;
  note("");
  try {
    const r = await fetch("/api/wake", { method: "POST", headers: { "X-Requested-With": "pc-waker" } });
    if (r.status === 401) { location.href = "/login"; return; }
    const body = await r.json().catch(() => ({}));
    if (!r.ok) throw new Error(body.error || `HTTP ${r.status}`);
    waking = { start: Date.now() };
    note("Magic packet sent");
  } catch (e) {
    note(`Wake failed: ${e.message}`, true);
  }
  refresh();
});

$("piLeds").addEventListener("change", async (ev) => {
  const on = ev.target.checked;
  ledsPending = true;
  setCard("cardPiLeds", "", on ? "Turning on…" : "Turning off…");
  try {
    const r = await fetch("/api/pi-leds", {
      method: "POST",
      headers: { "X-Requested-With": "pc-waker", "Content-Type": "application/json" },
      body: JSON.stringify({ on }),
    });
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  } catch (e) {
    ev.target.checked = !on;
  }
  setTimeout(() => { ledsPending = false; refresh(); }, 1200);   // the root helper applies it async
});

$("pcLights").addEventListener("change", async (ev) => {
  const on = ev.target.checked;
  lightsPending = true;
  setCard("cardPcLights", "", on ? "Turning on… (up to 15 s)" : "Turning off… (up to 15 s)");
  try {
    const r = await fetch("/api/pc-lights", {
      method: "POST",
      headers: { "X-Requested-With": "pc-waker", "Content-Type": "application/json" },
      body: JSON.stringify({ on }),
    });
    if (r.status === 401) { location.href = "/login"; return; }
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
  } catch (e) {
    ev.target.checked = !on;
  }
  lightsPending = false;
  refresh();
});

$("sleepOn").addEventListener("change", (ev) => saveSleep({ enabled: ev.target.checked }));
$("sleepIdle").addEventListener("change", (ev) => {
  const v = Math.round(Number(ev.target.value));
  if (v >= 5 && v <= 240) saveSleep({ idle_min: v });
});
$("keepOn").addEventListener("change", (ev) => saveSleep({ keep_awake_until: ev.target.checked ? keepUntilEpoch() : 0 }));
$("keepUntil").addEventListener("change", () => { if ($("keepOn").checked) saveSleep({ keep_awake_until: keepUntilEpoch() }); });
$("roomBlock").addEventListener("change", (ev) => saveRoom({ block_sleep: ev.target.checked }));
$("roomWake").addEventListener("change", (ev) => saveRoom({ wake_on_enter: ev.target.checked }));
$("roomFrom").addEventListener("change", (ev) => ev.target.value && saveRoom({ wake_from: ev.target.value }));
$("roomTo").addEventListener("change", (ev) => ev.target.value && saveRoom({ wake_to: ev.target.value }));
for (const [id, key, lo, hi] of [["roomPresent", "present_min", 1, 120], ["roomEmpty", "empty_min", 2, 240]]) {
  $(id).addEventListener("change", (ev) => {
    const v = Math.round(Number(ev.target.value));
    if (v >= lo && v <= hi) saveRoom({ [key]: v });
  });
}
$("roomSens").addEventListener("change", (ev) => {
  const v = Number(ev.target.value);
  if (v >= 1.2 && v <= 50) saveRoom({ sensitivity: v });
});
$("roomFixed").addEventListener("change", (ev) => {
  const v = Number(ev.target.value || 0);
  if (v >= 0 && v < 1) saveRoom({ threshold: v });
});
$("roomBox").addEventListener("toggle", () => { if ($("roomBox").open) refresh(); });
$("notifyOn").addEventListener("change", (ev) => saveNotify({ muted: !ev.target.checked }));
$("quietOn").addEventListener("change", (ev) => saveNotify({ quiet_on: ev.target.checked }));
$("quietFrom").addEventListener("change", (ev) => ev.target.value && saveNotify({ quiet_from: ev.target.value }));
$("quietTo").addEventListener("change", (ev) => ev.target.value && saveNotify({ quiet_to: ev.target.value }));
$("awayOnly").addEventListener("change", (ev) => saveNotify({ away_only: ev.target.checked }));
$("stuckMin").addEventListener("change", (ev) => {
  const v = Math.round(Number(ev.target.value));
  if (v >= 5 && v <= 240) saveNotify({ stuck_min: v });
});
$("testNotify").addEventListener("click", async () => {
  const r = await fetch("/api/test-notification", { method: "POST", headers: { "X-Requested-With": "pc-waker" } });
  $("notifyHint").textContent = r.ok ? "Test sent. It should appear on your phone within a few seconds." : `Failed: HTTP ${r.status}`;
  refresh();
});
$("notifyHint").textContent = /PCWakerApp/.test(navigator.userAgent) ? ""
  : "Notifications are shown by the PC Waker Android app.";
window.addEventListener("hashchange", () => { takeHash(); refresh(); });
takeHash();

// Remember whether the session list was left open.
try {
  if (localStorage.getItem("sessionsOpen") === "1") $("sessionsBox").open = true;
} catch (e) {}
$("sessionsBox").addEventListener("toggle", () => {
  try { localStorage.setItem("sessionsOpen", $("sessionsBox").open ? "1" : "0"); } catch (e) {}
});

// Offer the Android app in phone browsers, but not inside the app itself.
$("getApp").hidden = !/Android/.test(navigator.userAgent) || /PCWakerApp/.test(navigator.userAgent);

document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });
refresh();
