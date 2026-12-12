// Read-only websocket probe: authenticate, subscribe, print what arrives. Sends no device commands.
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const S = path.join(path.dirname(new URL(import.meta.url).pathname), "../samples");
const load = n => JSON.parse(fs.readFileSync(path.join(S, n))).data;
const sample = prefix => fs.readdirSync(S).find(f => f.startsWith(prefix) && f.endsWith(".json"));  // written by probe.py
const subs = [];
for (const s of load(sample("switches_"))) subs.push(["IotSwitch", s.id]);
for (const w of load(sample("whems_"))) {
  subs.push(["IotWhem", w.id]);
  for (const b of load(`whem_breakers_${w.id}.json`)) if (!String(b.model).startsWith("NONE")) subs.push(["ResidentialBreaker", b.id]);
  for (const c of load(`whem_cts_${w.id}.json`)) subs.push(["IotCt", c.id]);
}
const secs = Number(process.argv[2] || 25);
const ws = new WebSocket("wss://socket.cloud.leviton.com");
const seen = {}; let ready = false;
ws.onopen = () => { console.log("open; sending token"); ws.send(JSON.stringify({ token: tok })); };
ws.onmessage = ev => {
  let m; try { m = JSON.parse(ev.data); } catch { console.log("non-JSON:", String(ev.data).slice(0, 120)); return; }
  if (m.type === "notification") {
    const n = m.notification, k = `${n.modelName}:${n.modelId}`;
    seen[k] = (seen[k] || 0) + 1;
    if (seen[k] <= 2) console.log("notification", k, n.type, JSON.stringify(n.data).slice(0, 260));
    return;
  }
  console.log("message:", JSON.stringify(m).slice(0, 200));
  if (m.type === "status" && m.status === "ready" && !ready) {
    ready = true;
    for (const [modelName, modelId] of subs) ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName, modelId } }));
    console.log(`subscribed to ${subs.length} models`);
  }
};
ws.onerror = e => console.log("error:", e.message || e.type);
ws.onclose = e => console.log("closed:", e.code, e.reason);
setTimeout(() => { console.log("notification counts:", JSON.stringify(seen)); ws.close(); }, secs * 1000);
