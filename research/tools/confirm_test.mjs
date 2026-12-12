// Live write test for exactly TWO switches: one dimmer and one fan controller, named on the command line.
// Captures every websocket message in full and a full before/after diff of each switch's REST record.
//
// usage: node confirm_test.mjs <dimmerId> "<dimmer name>" <fanId> "<fan name>" <outDir> <mode> [args]
//   observe <seconds>                 websocket only (subscribe to the two switches), no writes
//   steps '<json [{dev,body,wait}]>'  one PATCH per step, then wait (s) and diff; dev is "L" or "F"
//   nowait '<json [{dev,body,wait}]>' as steps, but each step opens its own socket and PATCHes as soon
//                                     as the subscription is sent (no 1 s pause)
//   burst <dev> <n> <a> <b>           n brightness PATCHes alternating a/b, no waits, stop at first non-200
//   faketoken <dev> '<json body>'     one PATCH with an obviously fake token; diff the record
//   wsfake                            websocket sign-in with an obviously fake token; log what comes back
//   restore                           put both switches back to <outDir>/original.json and verify
//
// Hard limits (refuses otherwise): only the two ids, each only when its current name matches exactly;
// bodies of exactly one field: power ON/OFF, brightness 1..100 (dimmer) or 25/50/75/100 (fan);
// at most 40 PATCHes per switch in total, counted in <outDir>/counts.json (shared with server_live.py).
// Every step except observe/wsfake restores the original power and brightness in a finally block.
import fs from "node:fs"; import os from "node:os"; import path from "node:path";

const [lightId, lightName, fanId, fanName, outDir, mode, ...rest] = process.argv.slice(2);
if (!mode) { console.error("see usage at the top of this file"); process.exit(2); }
const DEV = { L: { id: String(lightId), name: lightName, fan: false }, F: { id: String(fanId), name: fanName, fan: true } };
const MAX_PER_DEVICE = 40;
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const BASE = "https://my.leviton.com/api";
const FAKE_TOKEN = "fake-token-for-testing-0000000000000000000000000000000000000000";
fs.mkdirSync(outDir, { recursive: true });
const stamp = new Date().toISOString().replace(/[:.]/g, "-");
const logPath = path.join(outDir, `${mode}-${stamp}.jsonl`);
const log = o => fs.appendFileSync(logPath, JSON.stringify({ t: Date.now(), ...o }) + "\n");
const t0 = Date.now(), ts = () => ((Date.now() - t0) / 1000).toFixed(2).padStart(6) + "s";
const sleep = ms => new Promise(r => setTimeout(r, ms));
const countsPath = path.join(outDir, "counts.json");
const origPath = path.join(outDir, "original.json");

function validBody(dev, body) {
  const keys = Object.keys(body || {});
  if (keys.length !== 1) return false;
  const [k] = keys, v = body[k];
  if (k === "power") return v === "ON" || v === "OFF";
  if (k === "brightness") return Number.isInteger(v) && (dev.fan ? [25, 50, 75, 100].includes(v) : v >= 1 && v <= 100);
  return false;
}
function bump(dev) {  // count before sending; refuse past the cap
  const c = fs.existsSync(countsPath) ? JSON.parse(fs.readFileSync(countsPath)) : {};
  const n = (c[dev.id] || 0) + 1;
  if (n > MAX_PER_DEVICE) throw new Error(`cap: ${MAX_PER_DEVICE} commands already sent to ${dev.id}`);
  c[dev.id] = n; fs.writeFileSync(countsPath, JSON.stringify(c));
  return n;
}
async function get(dev) {
  for (let attempt = 1; ; attempt++) {  // a GET changes nothing, so a passing 5xx is retried
    const r = await fetch(`${BASE}/IotSwitches/${dev.id}`, { headers: { Authorization: tok.id } });
    if (r.status === 401) throw new Error("the cached session was rejected (401): stopping");
    const text = await r.text();
    if (r.status === 200) { try { return JSON.parse(text); } catch {} }
    log({ kind: "get-retry", dev: dev.id, status: r.status, attempt });
    if (attempt >= 5) throw new Error(`GET ${dev.id} -> ${r.status} after ${attempt} attempts`);
    await sleep(1500);
  }
}
async function checkedGet(dev) {
  const rec = await get(dev);
  if (String(rec.id) !== dev.id || rec.name !== dev.name) throw new Error(`refusing: ${dev.id} is named ${JSON.stringify(rec.name)}`);
  return rec;
}
async function patch(dev, body, token = tok.id) {
  if (dev !== DEV.L && dev !== DEV.F) throw new Error("refusing: unknown device");
  if (!validBody(dev, body)) throw new Error(`refusing body ${JSON.stringify(body)}`);
  const n = bump(dev);
  const sent = Date.now();
  const r = await fetch(`${BASE}/IotSwitches/${dev.id}`, { method: "PATCH", headers: { Authorization: token, "Content-Type": "application/json" }, body: JSON.stringify(body) });
  const text = await r.text(); let j; try { j = JSON.parse(text); } catch { j = text.slice(0, 300); }
  const answered = Date.now();
  log({ kind: "patch", dev: dev.id, body, status: r.status, sent, answered, n, fake: token !== tok.id, reply: r.status === 200 ? { power: j.power, brightness: j.brightness, lastUpdated: j.lastUpdated } : j });
  return { status: r.status, body: j, sent, answered };
}
function diff(a, b) {
  const out = {};
  for (const k of new Set([...Object.keys(a), ...Object.keys(b)]))
    if (JSON.stringify(a[k]) !== JSON.stringify(b[k])) out[k] = [a[k], b[k]];
  return out;
}

// --- websocket ----------------------------------------------------------------------------------
const msgs = [];  // {t, m}
function openSocket(token, { subscribe = true, onReady } = {}) {
  const ws = new WebSocket("wss://socket.cloud.leviton.com");
  const state = { ws, ready: false, opened: null, readyAt: null, closed: null };
  ws.onopen = () => { state.opened = Date.now(); ws.send(JSON.stringify({ token })); };
  ws.onmessage = ev => {
    let m; try { m = JSON.parse(ev.data); } catch { m = { nonJson: String(ev.data).slice(0, 500) }; }
    const rec = { t: Date.now(), m }; msgs.push(rec); log({ kind: "ws", m });
    if (m.type === "status" && m.status === "ready" && !state.ready) {
      state.ready = true; state.readyAt = Date.now();
      if (subscribe) for (const d of [DEV.L, DEV.F]) ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: "IotSwitch", modelId: Number(d.id) } }));
      onReady?.();
    }
  };
  ws.onerror = e => log({ kind: "ws-error", e: String(e.message || e.type) });
  ws.onclose = e => { state.closed = Date.now(); log({ kind: "ws-close", code: e.code, reason: e.reason }); };
  return state;
}
const waitReady = async (s, ms = 8000) => { const end = Date.now() + ms; while (!s.ready && !s.closed && Date.now() < end) await sleep(20); return s.ready; };

// --- restore ------------------------------------------------------------------------------------
async function restore() {
  const orig = JSON.parse(fs.readFileSync(origPath));
  const lines = [];
  for (const key of ["L", "F"]) {
    const dev = DEV[key], want = orig[dev.id];
    let cur = await checkedGet(dev);
    if (cur.brightness !== want.brightness) { const r = await patch(dev, { brightness: want.brightness }); log({ kind: "restore", dev: dev.id, field: "brightness", status: r.status }); await sleep(1500); }
    cur = await checkedGet(dev);
    if (cur.power !== want.power) { const r = await patch(dev, { power: want.power }); log({ kind: "restore", dev: dev.id, field: "power", status: r.status }); await sleep(1500); }
    const end = await checkedGet(dev);
    const ok = end.power === want.power && end.brightness === want.brightness;
    lines.push(`${key} ${ok ? "RESTORED" : "NOT RESTORED"} now ${end.power}/${end.brightness} original ${want.power}/${want.brightness}`);
    log({ kind: "restored", dev: dev.id, ok, power: end.power, brightness: end.brightness });
  }
  console.log(ts(), lines.join(" | "));
}

// --- one step: before, PATCH, collect, after ------------------------------------------------------
async function step(key, body, wait) {
  const dev = DEV[key];
  const before = await checkedGet(dev);
  const from = msgs.length;
  const r = await patch(dev, body);
  await sleep(wait * 1000);
  const after = await get(dev);
  const arrived = msgs.slice(from).filter(x => x.m.type === "notification");
  const mine = arrived.filter(x => String(x.m.notification?.modelId) === dev.id);
  const summary = mine.map(x => {
    const d = x.m.notification.data || {};
    return { dt: x.t - r.sent, echo: "client_id" in d, keys: Object.keys(d).sort(), rssi: d.rssi, chgReason: d.chgReason, power: d.power, brightness: d.brightness, lastUpdated: d.lastUpdated };
  });
  const other = arrived.length - mine.length;
  const d = diff(before, after);
  log({ kind: "step", dev: dev.id, body, status: r.status, ms: r.answered - r.sent, before, after, diff: d, notifications: summary, otherDeviceNotifications: other });
  const dev_msgs = summary.filter(s => !s.echo).length, echoes = summary.filter(s => s.echo).length;
  console.log(ts(), key, JSON.stringify(body), "HTTP", r.status, `${r.answered - r.sent}ms`,
    `before ${before.power}/${before.brightness} after ${after.power}/${after.brightness}`,
    `echo ${echoes} device ${dev_msgs}`, summary.filter(s => !s.echo).map(s => `@${s.dt}ms rssi ${s.rssi} chg ${s.chgReason}`).join(" "),
    "diff", Object.keys(d).join(","));
  return { before, after, summary, status: r.status };
}

// --- modes --------------------------------------------------------------------------------------
async function main() {
  // Check both names and record the original state once (never overwritten).
  const recs = { [DEV.L.id]: await checkedGet(DEV.L), [DEV.F.id]: await checkedGet(DEV.F) };
  if (!fs.existsSync(origPath)) {
    fs.writeFileSync(origPath, JSON.stringify(Object.fromEntries(Object.entries(recs).map(([k, v]) => [k, { power: v.power, brightness: v.brightness }]))));
    fs.writeFileSync(path.join(outDir, "original-records.json"), JSON.stringify(recs, null, 1));
  }
  log({ kind: "start", mode, rest });
  if (mode === "observe") {
    const s = openSocket(tok); await waitReady(s);
    await sleep(Number(rest[0]) * 1000); s.ws.close(); return;
  }
  if (mode === "wsfake") {
    const fake = { ...tok, id: FAKE_TOKEN };  // same shape as a login response; only the token is fake
    delete fake.user;
    const s = openSocket(fake);
    await sleep(10000);
    console.log(ts(), "ready:", s.ready, "closed:", s.closed ? `after ${s.closed - s.opened}ms` : "no");
    for (const x of msgs) console.log("   ", JSON.stringify(x.m).slice(0, 300));
    if (!s.closed) s.ws.close();
    return;
  }
  if (mode === "restore") { await restore(); return; }
  let s;
  try {
    if (mode === "steps") {
      s = openSocket(tok); if (!(await waitReady(s))) throw new Error("websocket not ready");
      await sleep(1000);
      for (const st of JSON.parse(rest[0])) await step(st.dev, st.body, st.wait ?? 8);
    } else if (mode === "nowait") {
      for (const st of JSON.parse(rest[0])) {
        const dev = DEV[st.dev];
        await checkedGet(dev);
        const from = msgs.length;
        let fired;
        const done = new Promise(res => { fired = res; });
        let r;
        s = openSocket(tok, { onReady: () => { patch(dev, st.body).then(x => { r = x; fired(); }); } });
        const timedOut = await Promise.race([done.then(() => false), sleep(10000).then(() => true)]);
        if (timedOut) throw new Error("websocket not ready or PATCH not answered within 10 s");
        await sleep((st.wait ?? 8) * 1000);
        const after = await get(dev);
        const mine = msgs.slice(from).filter(x => x.m.type === "notification" && String(x.m.notification.modelId) === dev.id)
          .map(x => ({ dt: x.t - r.sent, echo: "client_id" in (x.m.notification.data || {}), rssi: x.m.notification.data?.rssi }));
        log({ kind: "nowait", dev: dev.id, body: st.body, status: r.status, readyToSend: r.sent - s.readyAt, notifications: mine, after: { power: after.power, brightness: after.brightness } });
        console.log(ts(), st.dev, JSON.stringify(st.body), "HTTP", r.status, `sent ${r.sent - s.readyAt}ms after ready`, JSON.stringify(mine));
        s.ws.close(); await sleep(500);
      }
    } else if (mode === "burst") {
      const [key, n, a, b] = rest; const dev = DEV[key];
      s = openSocket(tok); if (!(await waitReady(s))) throw new Error("websocket not ready");
      await sleep(1000);
      const start = Date.now(); const statuses = [];
      for (let i = 0; i < Number(n); i++) {
        await checkedGet(dev);
        const r = await patch(dev, { brightness: Number(i % 2 ? b : a) });
        statuses.push([r.status, r.answered - start]);
        if (r.status !== 200) { console.log(ts(), "stopped at", i + 1, "HTTP", r.status, JSON.stringify(r.body).slice(0, 300)); break; }
      }
      console.log(ts(), "burst", statuses.length, "PATCHes in", Date.now() - start, "ms; statuses", JSON.stringify(statuses));
      await sleep(10000);
      const after = await get(dev);
      const mine = msgs.filter(x => x.t >= start && x.m.type === "notification" && String(x.m.notification.modelId) === dev.id);
      console.log(ts(), "after burst", after.power, after.brightness, "notifications", mine.length, "device msgs", mine.filter(x => !("client_id" in (x.m.notification.data || {}))).length);
      log({ kind: "burst", statuses, after: { power: after.power, brightness: after.brightness } });
    } else if (mode === "faketoken") {
      const [key, bodyJson] = rest; const dev = DEV[key];
      s = openSocket(tok); if (!(await waitReady(s))) throw new Error("websocket not ready");
      await sleep(1000);
      const before = await checkedGet(dev);
      const r = await patch(dev, JSON.parse(bodyJson), FAKE_TOKEN);
      await sleep(6000);
      const after = await get(dev);
      const ws = msgs.filter(x => x.t >= r.sent && x.m.type === "notification");
      console.log(ts(), "fake token PATCH -> HTTP", r.status, JSON.stringify(r.body).slice(0, 300), "| record diff:", JSON.stringify(diff(before, after)), "| notifications:", ws.length);
      log({ kind: "faketoken", status: r.status, reply: r.body, diff: diff(before, after), notifications: ws.length });
    } else throw new Error("unknown mode " + mode);
  } finally {
    if (mode !== "observe" && mode !== "wsfake") {
      try { await restore(); } catch (e) { console.log(ts(), "RESTORE FAILED:", e.message); log({ kind: "restore-failed", e: e.message }); process.exitCode = 1; }
    }
    if (s && !s.closed) s.ws.close();
  }
}
main().catch(e => { console.log(ts(), "ERROR", e.message); log({ kind: "error", e: e.message }); process.exitCode = 1; })
  .finally(() => setTimeout(() => process.exit(), 300));
