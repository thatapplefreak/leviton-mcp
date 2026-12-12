// Stale-reading test for ONE LWHEM hub. Question: after a load changes while live mode is OFF, does the hub
// correct the stored reading when live mode is turned on, or does the stored value stay wrong until the next change?
//
//   node stale_test.mjs <whemId> "<expected name>" idle <minutes>    read-only: poll stored readings at the normal setting
//   node stale_test.mjs <whemId> "<expected name>" live <seconds>    set bandwidth 1 (as the app does), listen, restore 0
//   node stale_test.mjs <whemId> "<expected name>" restore           set bandwidth 0 and verify (recovery only)
//
// The only write this script can make is {bandwidth: 0|1} on the named hub. It refuses to run if the hub's name
// does not match. Everything is also appended to ../samples/stale_test_<whemId>.log.
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
const [id, expectName, mode, amountArg] = process.argv.slice(2);
const amount = Number(amountArg || 0);
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const BASE = "https://my.leviton.com/api";
const LOG = path.join(path.dirname(new URL(import.meta.url).pathname), "../samples", `stale_test_${id}.log`);
const sleep = ms => new Promise(r => setTimeout(r, ms));
function log(...a) {
  const line = new Date().toISOString().slice(11, 19) + "Z " + a.map(x => (typeof x === "string" ? x : JSON.stringify(x))).join(" ");
  console.log(line); fs.appendFileSync(LOG, line + "\n");
}
async function api(method, p, body) {
  const r = await fetch(BASE + p, { method, headers: { Authorization: tok.id, "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  const text = await r.text(); let j; try { j = JSON.parse(text); } catch { j = text.slice(0, 200); }
  return { status: r.status, body: j };
}
async function setBandwidth(n) {  // the single write this script performs
  if (n !== 0 && n !== 1) throw new Error("bandwidth must be 0 or 1");
  return api("PATCH", `/IotWhems/${id}`, { bandwidth: n });
}
async function readStored() {
  const out = {};
  for (const b of (await api("GET", `/IotWhems/${id}/residentialBreakers`)).body)
    if (!String(b.model).startsWith("NONE")) out[`breaker ${b.position} ${b.name}`] = { model: "ResidentialBreaker", id: b.id, power: b.power, power2: b.power2, rmsCurrent: b.rmsCurrent };
  for (const c of (await api("GET", `/IotWhems/${id}/iotCts`)).body)
    out[`CT ch${c.channel} ${c.usageType}`] = { model: "IotCt", id: c.id, activePower: c.activePower, activePower2: c.activePower2 };
  return out;
}
const vals = s => Object.fromEntries(Object.entries(s).map(([k, v]) => [k, v.model === "IotCt" ? `${v.activePower}+${v.activePower2}W` : `${v.power}W`]));

const hub = await api("GET", `/IotWhems/${id}`);
if (hub.status !== 200 || hub.body.name !== expectName) { console.log("REFUSING: hub lookup gave", hub.status, hub.body?.name, "- nothing was written"); process.exit(1); }
log(`=== ${mode} ${amountArg || ""} on "${hub.body.name}" (bandwidth=${hub.body.bandwidth}, connected=${hub.body.connected})`);

if (mode === "restore") {
  const r = await setBandwidth(0); await sleep(5000);
  const end = await api("GET", `/IotWhems/${id}`);
  log(`PATCH {bandwidth:0} -> HTTP ${r.status};`, end.body.bandwidth === 0 ? "RESTORED: bandwidth is 0" : `NOT RESTORED: bandwidth is ${end.body.bandwidth}`);
  process.exit(end.body.bandwidth === 0 ? 0 : 1);
}

if (mode === "idle") {
  if (hub.body.bandwidth !== 0) log(`WARNING: bandwidth is ${hub.body.bandwidth}, expected 0 (idle mode never changes it)`);
  let prev = await readStored(); log("stored readings at start:", vals(prev));
  const changes = []; const until = Date.now() + amount * 60000;
  while (Date.now() < until) {
    await sleep(Math.min(30000, Math.max(0, until - Date.now())));
    const cur = await readStored();
    for (const k of Object.keys(cur)) if (JSON.stringify(cur[k]) !== JSON.stringify(prev[k])) { changes.push(k); log("stored reading changed on its own:", k, vals({ [k]: prev[k] })[k], "->", vals({ [k]: cur[k] })[k]); }
    prev = cur;
  }
  log("stored readings at end:", vals(prev));
  log(`RESULT idle: ${changes.length ? "STORED READINGS CHANGED ON THEIR OWN (" + [...new Set(changes)].join("; ") + ")" : "no stored reading changed"} during ${amount} min at the normal setting`);
  process.exit(0);
}

if (mode !== "live") { console.log("unknown mode", mode); process.exit(1); }
if (hub.body.bandwidth !== 0) { log(`REFUSING: bandwidth is ${hub.body.bandwidth}, not 0 (another live session may be active) - nothing was written`); process.exit(1); }
const stored = await readStored(); log("stored readings before live mode:", vals(stored));
const byKey = {}; for (const [k, v] of Object.entries(stored)) byKey[`${v.model}:${v.id}`] = k;
const events = []; let liveStart = null;
const ws = new WebSocket("wss://socket.cloud.leviton.com");
const readyTimer = setTimeout(() => { log("websocket never became ready - nothing was written"); process.exit(1); }, 15000);
await new Promise(res => {
  ws.onopen = () => ws.send(JSON.stringify({ token: tok }));
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "status" && m.status === "ready") {
      ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: "IotWhem", modelId: id } }));
      for (const v of Object.values(stored)) ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: v.model, modelId: v.id } }));
      clearTimeout(readyTimer); res();
    } else if (m.type === "notification") {
      const n = m.notification, key = byKey[`${n.modelName}:${n.modelId}`];
      if (!key) return;  // hub-level messages (bandwidth echo, nested CT copy) are not needed here
      const d = Object.fromEntries(["power", "power2", "rmsCurrent", "rmsCurrent2", "activePower", "activePower2"].filter(x => x in (n.data || {})).map(x => [x, n.data[x]]));
      const t = liveStart ? Math.round((Date.now() - liveStart) / 100) / 10 : -1;
      events.push({ t, key, d }); log(`  live report at +${t}s:`, key, d);
    }
  };
});
await sleep(2000);
let refresh = null, ok = false;
try {
  const r = await setBandwidth(1); liveStart = Date.now();
  log(`PATCH {bandwidth:1} -> HTTP ${r.status} (live mode on; re-sent every 50 s like the app)`);
  if (r.status !== 200) throw new Error("could not enter live mode");
  refresh = setInterval(() => setBandwidth(1).catch(() => {}), 50000);
  await sleep(Math.min(15000, amount * 1000));
  log("stored readings 15 s into live mode:", vals(await readStored()));
  await sleep(Math.max(0, amount * 1000 - 15000));
  log("stored readings at end of live mode:", vals(await readStored()));
  ok = true;
} finally {
  clearInterval(refresh);
  const r = await setBandwidth(0); await sleep(6000);
  const end = await api("GET", `/IotWhems/${id}`);
  log(`PATCH {bandwidth:0} -> HTTP ${r.status};`, end.body.bandwidth === 0 ? "RESTORED: bandwidth is 0" : `NOT RESTORED: bandwidth is ${end.body.bandwidth}`);
  ws.close();
}
// Verdict per smart breaker, from its stored watts (S) before live mode and its live reports.
const verdicts = {};
for (const [k, v] of Object.entries(stored)) {
  if (v.model !== "ResidentialBreaker") continue;
  const evs = events.filter(e => e.key === k && "power" in e.d), S = v.power ?? 0, tol = Math.max(15, 0.2 * Math.abs(S));
  if (!evs.length) { verdicts[k] = "NO_REPORT"; continue; }
  const first = evs[0], settled = evs.filter(e => e.t <= first.t + 15).at(-1).d.power;
  if (first.t <= 20) verdicts[k] = Math.abs(settled - S) > tol ? `CORRECTED_ON_ENTRY (stored ${S} W -> ${settled} W at +${first.t}s)` : `REPORT_ON_ENTRY_SAME_VALUE (${S} W)`;
  else verdicts[k] = Math.abs(settled - S) <= tol ? `STALE_NOT_CORRECTED (stored ${S} W was not corrected on entry; a later change at +${first.t}s settled back at ${settled} W)` : `CHANGED_DURING_LIVE (stored ${S} W -> ${settled} W at +${first.t}s; stored value was probably right)`;
}
const all = Object.values(verdicts).join(" | ");
const overall = all.includes("CORRECTED_ON_ENTRY") ? "YES" : all.includes("STALE_NOT_CORRECTED") ? "NO" : "INCONCLUSIVE";
for (const [k, v] of Object.entries(verdicts)) log("  verdict:", k, "=", v);
const ctFirst = events.find(e => e.key.startsWith("CT"));
log("  CT first report:", ctFirst ? `+${ctFirst.t}s ${JSON.stringify(ctFirst.d)} (stored was ${vals({ x: stored[ctFirst.key] }).x})` : "none");
log(`RESULT live: ${overall} (does the hub correct stale stored readings when live mode starts?) - ${events.length} live reports in ${amount} s`);
process.exit(ok ? 0 : 1);
