// Write test for ONE switch: apply the given PATCH bodies in order, then restore the original power and brightness.
// Listens on the websocket meanwhile. Refuses to run if the switch's name does not match.
// usage: node switch_test.mjs <switchId> "<expected name>" '<json array of PATCH bodies>'
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
const [id, expectName, stepsJson] = process.argv.slice(2);
const steps = JSON.parse(stepsJson);
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const BASE = "https://my.leviton.com/api";
const NOISE = new Set(["timeZoneName", "dstStart", "dstEnd", "dstOffset", "timeZone", "lat", "long", "client_id", "canSetLevel"]);
const t0 = Date.now(), ts = () => ((Date.now() - t0) / 1000).toFixed(1).padStart(5) + "s";
const sleep = ms => new Promise(r => setTimeout(r, ms));
const pick = o => o && ({ power: o.power, brightness: o.brightness });
async function api(method, body) {
  const r = await fetch(`${BASE}/IotSwitches/${id}`, { method, headers: { Authorization: tok.id, "Content-Type": "application/json" }, body: body ? JSON.stringify(body) : undefined });
  const text = await r.text(); let j; try { j = JSON.parse(text); } catch { j = text.slice(0, 200); }
  return { status: r.status, body: j };
}
const before = await api("GET");
if (before.status !== 200 || before.body.name !== expectName) { console.log("refusing: got", before.status, before.body?.name); process.exit(1); }
const orig = pick(before.body);
console.log(ts(), "start", JSON.stringify(orig), "model", before.body.model, "min/max", before.body.minLevel, before.body.maxLevel);

const ws = new WebSocket("wss://socket.cloud.leviton.com");
await new Promise(res => {
  ws.onopen = () => ws.send(JSON.stringify({ token: tok }));
  ws.onmessage = ev => {
    const m = JSON.parse(ev.data);
    if (m.type === "status" && m.status === "ready") { ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: "IotSwitch", modelId: Number(id) } })); res(); }
    else if (m.type === "notification") {
      const d = Object.fromEntries(Object.entries(m.notification.data || {}).filter(([k]) => !NOISE.has(k)));
      console.log(ts(), "   ws", m.notification.event, JSON.stringify(d));
    }
  };
});
await sleep(1000);

async function step(label, body) {
  const r = await api("PATCH", body);
  console.log(ts(), `PATCH ${JSON.stringify(body)} ${label}-> HTTP ${r.status}`, r.status === 200 ? JSON.stringify(pick(r.body)) : JSON.stringify(r.body).slice(0, 300));
  await sleep(5000);
  const g = await api("GET"); console.log(ts(), "   GET ->", JSON.stringify(pick(g.body)));
}
try {
  for (const body of steps) await step("", body);
} finally {
  await step("(restore) ", { brightness: orig.brightness });
  await step("(restore) ", { power: orig.power });
  const end = pick((await api("GET")).body);
  console.log(ts(), end.power === orig.power && end.brightness === orig.brightness ? "RESTORED to original state" : "NOT RESTORED", JSON.stringify(end), "original", JSON.stringify(orig));
  ws.close();
}
