// Live-power test for ONE LWHEM hub: set bandwidth 1 (as the app does), listen, then restore the original bandwidth.
// usage: node hub_test.mjs <whemId> "<expected name>" [seconds]
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
const [id, expectName, secsArg] = process.argv.slice(2); const secs = Number(secsArg || 40);
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const BASE = "https://my.leviton.com/api";
const t0 = Date.now(), ts = () => ((Date.now() - t0) / 1000).toFixed(1).padStart(5) + "s";
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function api(method, p, body) {
  const r = await fetch(BASE + p, { method, headers: { Authorization: tok.id, "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  const text = await r.text(); let j; try { j = JSON.parse(text); } catch { j = text.slice(0, 200); }
  return { status: r.status, body: j };
}
const hub = await api("GET", `/IotWhems/${id}`);
if (hub.status !== 200 || hub.body.name !== expectName) { console.log("refusing: got", hub.status, hub.body?.name); process.exit(1); }
const orig = hub.body.bandwidth;
const breakers = (await api("GET", `/IotWhems/${id}/residentialBreakers`)).body;
const cts = (await api("GET", `/IotWhems/${id}/iotCts`)).body;
const names = { [`IotWhem:${id}`]: hub.body.name };
for (const b of breakers) names[`ResidentialBreaker:${b.id}`] = `breaker ${b.position} ${b.name}`;
for (const c of cts) names[`IotCt:${c.id}`] = `CT ch${c.channel} ${c.usageType}`;
console.log(ts(), `hub "${hub.body.name}" bandwidth=${orig} connected=${hub.body.connected}; ${breakers.length} breakers, ${cts.length} CTs`);

const KEEP = ["power", "power2", "rmsCurrent", "rmsCurrent2", "rmsVoltage", "rmsVoltage2", "activePower", "activePower2", "energyConsumption", "energyConsumption2", "bandwidth", "rmsVoltageA", "rmsVoltageB", "frequencyA", "currentState", "connected"];
const stats = {}; let shown = 0;
const WS_URL = process.env.WS_URL || "wss://socket.cloud.leviton.com";  // older SockJS server: wss://my.leviton.com/socket/websocket
console.log(ts(), "websocket:", WS_URL);
const ws = new WebSocket(WS_URL);
const readyTimer = setTimeout(() => { console.log("websocket never became ready; nothing was written"); process.exit(1); }, 15000);
await new Promise(res => {
  ws.onopen = () => ws.send(JSON.stringify({ token: tok }));
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "status" && m.status === "ready") {
      for (const k of Object.keys(names)) { const [modelName, modelId] = k.split(/:(.*)/); ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName, modelId: modelName === "IotCt" ? Number(modelId) : modelId } })); }
      clearTimeout(readyTimer); res();
    } else if (m.type === "notification") {
      const n = m.notification, k = `${n.modelName}:${n.modelId}`, d = n.data || {};
      const s = stats[k] ||= { count: 0, times: [], keys: new Set() };
      s.count++; s.times.push(Date.now()); Object.keys(d).forEach(x => s.keys.add(x));
      const kept = Object.fromEntries(KEEP.filter(x => x in d).map(x => [x, d[x]]));
      const rest = Object.fromEntries(Object.entries(d).filter(([x]) => !["client_id", "lastUpdated", "id"].includes(x)));
      const full = Object.keys(rest).some(x => !KEEP.includes(x));  // nested arrays or unexpected fields: show everything
      if (s.count <= 2 || shown < 45) { shown++; console.log(ts(), "  ws", (names[k] || k).padEnd(34), full ? JSON.stringify(rest).slice(0, 700) : JSON.stringify(kept)); }
    }
  };
});
await sleep(3000);
console.log(ts(), "notifications before raising bandwidth:", Object.values(stats).reduce((a, s) => a + s.count, 0));
try {
  const r = await api("PATCH", `/IotWhems/${id}`, { bandwidth: 1 });
  console.log(ts(), "PATCH {bandwidth:1} -> HTTP", r.status, "bandwidth now", r.body?.bandwidth);
  // Like the app: re-send bandwidth 1 every 50 s while "the panel screen is open", and poll the hub record meanwhile.
  const until = Date.now() + secs * 1000; let lastSend = Date.now();
  while (Date.now() < until) {
    await sleep(Math.min(20000, until - Date.now()));
    const h = (await api("GET", `/IotWhems/${id}`)).body;
    console.log(ts(), "  hub REST:", JSON.stringify({ bandwidth: h.bandwidth, connected: h.connected, rmsVoltageA: h.rmsVoltageA, rmsVoltageB: h.rmsVoltageB, lastUpdated: h.lastUpdated }));
    if (Date.now() - lastSend >= 50000 && Date.now() < until) { lastSend = Date.now(); const rr = await api("PATCH", `/IotWhems/${id}`, { bandwidth: 1 }); console.log(ts(), "re-sent {bandwidth:1} -> HTTP", rr.status); }
  }
  const live = (await api("GET", `/IotWhems/${id}/residentialBreakers`)).body.filter(b => !String(b.model).startsWith("NONE"));
  console.log(ts(), "REST during live mode:", JSON.stringify(live.map(b => ({ pos: b.position, name: b.name, power: b.power, power2: b.power2, amps: b.rmsCurrent, lastUpdated: b.lastUpdated }))));
  const liveCts = (await api("GET", `/IotWhems/${id}/iotCts`)).body;
  console.log(ts(), "REST CTs:", JSON.stringify(liveCts.map(c => ({ ch: c.channel, activePower: c.activePower, activePower2: c.activePower2, lastUpdated: c.lastUpdated }))));
} finally {
  const r = await api("PATCH", `/IotWhems/${id}`, { bandwidth: orig });
  console.log(ts(), `PATCH {bandwidth:${orig}} (restore) -> HTTP`, r.status);
  const before = Object.values(stats).reduce((a, s) => a + s.count, 0);
  await sleep(10000);
  const after = Object.values(stats).reduce((a, s) => a + s.count, 0);
  const end = await api("GET", `/IotWhems/${id}`);
  console.log(ts(), end.body.bandwidth === orig ? "RESTORED" : "NOT RESTORED", "bandwidth =", end.body.bandwidth, `| notifications in the 10 s after restore: ${after - before}`);
  // Before/after diff of everything on the hub, to show what the test changed besides readings.
  const after2 = { hub: end.body, breakers: (await api("GET", `/IotWhems/${id}/residentialBreakers`)).body, cts: (await api("GET", `/IotWhems/${id}/iotCts`)).body };
  const diffObj = (label, a, b) => { for (const k of Object.keys({ ...a, ...b })) if (JSON.stringify(a[k]) !== JSON.stringify(b[k])) console.log(`   changed ${label}.${k}: ${JSON.stringify(a[k])} -> ${JSON.stringify(b[k])}`); };
  console.log(ts(), "fields that differ from before the test:");
  diffObj("hub", hub.body, after2.hub);
  for (const b of breakers) diffObj(`breaker[${b.position} ${b.name}]`, b, after2.breakers.find(x => x.id === b.id) || {});
  for (const c of cts) diffObj(`ct[ch${c.channel}]`, c, after2.cts.find(x => x.id === c.id) || {});
  for (const [k, s] of Object.entries(stats)) {
    const gaps = s.times.slice(1).map((t, i) => (t - s.times[i]) / 1000);
    console.log("  ", (names[k] || k).padEnd(34), `count=${s.count}`, gaps.length ? `avg gap=${(gaps.reduce((a, b) => a + b, 0) / gaps.length).toFixed(1)}s` : "", "keys:", [...s.keys].filter(x => !["lastUpdated", "id"].includes(x)).join(","));
  }
  ws.close();
}
