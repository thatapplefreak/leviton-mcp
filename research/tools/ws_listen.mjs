// Read-only: listen on the My Leviton websocket for every switch in the home and save each message.
// Sends only the sign-in and subscriptions; no command of any kind.
// usage: node research/tools/ws_listen.mjs <seconds> <output.jsonl inside research/samples/>
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
const secs = Number(process.argv[2] || 900);
const out = path.resolve(process.argv[3] || "");
const samples = path.resolve(path.dirname(new URL(import.meta.url).pathname), "../samples");
if (!out.startsWith(samples + path.sep)) { console.log("output must be inside research/samples/"); process.exit(1); }
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const file = fs.readdirSync(samples).find(f => f.startsWith("switches_") && f.endsWith(".json"));
const ids = JSON.parse(fs.readFileSync(path.join(samples, file))).data.map(s => s.id);
const scrub = s => s.split(tok.id).join("<token>");
const t0 = Date.now(); const keys = {}; let n = 0;
const ws = new WebSocket("wss://socket.cloud.leviton.com");
ws.onopen = () => ws.send(JSON.stringify({ token: tok }));
ws.onmessage = ev => {
  let m; try { m = JSON.parse(ev.data); } catch { return; }
  if (m.type === "keepalive") return;
  if (m.type === "status" && m.status === "ready")
    for (const id of ids) ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: "IotSwitch", modelId: id } }));
  fs.appendFileSync(out, scrub(JSON.stringify({ t: new Date().toISOString(), m })) + "\n");
  if (m.type === "notification") {
    n++;
    for (const k of Object.keys(m.notification.data || {})) keys[k] = (keys[k] || 0) + 1;
  }
};
ws.onclose = e => console.log("closed", e.code);
setTimeout(() => {
  const interesting = ["power", "brightness", "motionOccupied", "chgReason", "client_id", "rssi", "connected"];
  console.log(`listened ${Math.round((Date.now() - t0) / 1000)} s to ${ids.length} devices; notifications: ${n}`);
  console.log("notifications carrying each field:", JSON.stringify(Object.fromEntries(interesting.map(k => [k, keys[k] || 0]))));
  console.log("other fields seen:", Object.keys(keys).filter(k => !interesting.includes(k)).join(", "));
  ws.close(); setTimeout(() => process.exit(0), 500);
}, secs * 1000);
