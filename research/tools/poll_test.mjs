// Read-only: poll hub CT and smart-breaker readings over REST and listen on the websocket, without changing bandwidth.
// usage: node poll_test.mjs [seconds] [intervalSeconds] [hub name]
import fs from "node:fs"; import os from "node:os"; import path from "node:path";
const secs = Number(process.argv[2] || 150), every = Number(process.argv[3] || 10);
const tok = JSON.parse(fs.readFileSync(path.join(os.homedir(), ".local/state/leviton-mcp/token.json")));
const BASE = "https://my.leviton.com/api";
const t0 = Date.now(), ts = () => ((Date.now() - t0) / 1000).toFixed(0).padStart(4) + "s";
const get = async p => (await fetch(BASE + p, { headers: { Authorization: tok.id } })).json();
const S = path.join(path.dirname(new URL(import.meta.url).pathname), "../samples");
const whems = JSON.parse(fs.readFileSync(path.join(S, fs.readdirSync(S).find(f => f.startsWith("whems_") && f.endsWith(".json"))))).data.map(w => ({ id: w.id, name: w.name }))
  .filter(w => !process.argv[4] || w.name === process.argv[4]);  // optional 3rd argument: only this hub
let wsCount = 0; const ws = new WebSocket("wss://socket.cloud.leviton.com");
ws.onopen = () => ws.send(JSON.stringify({ token: tok }));
ws.onmessage = async ev => {
  const m = JSON.parse(ev.data);
  if (m.type === "status" && m.status === "ready") for (const w of whems) {
    ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: "IotWhem", modelId: w.id } }));
    for (const c of await get(`/IotWhems/${w.id}/iotCts`)) ws.send(JSON.stringify({ type: "subscribe", subscription: { modelName: "IotCt", modelId: c.id } }));
  }
  if (m.type === "notification") { wsCount++; console.log(ts(), "  ws", m.notification.modelName, m.notification.modelId, Object.keys(m.notification.data || {}).join(",")); }
};
const last = {}; const changes = {};
while (Date.now() - t0 < secs * 1000) {
  const line = [];
  for (const w of whems) {
    const hub = await get(`/IotWhems/${w.id}`);
    const cts = (await get(`/IotWhems/${w.id}/iotCts`)).filter(c => c.usageType !== "NOT_USED" || c.activePower);
    const brs = (await get(`/IotWhems/${w.id}/residentialBreakers`)).filter(b => !String(b.model).startsWith("NONE"));
    const vals = { bw: hub.bandwidth };
    for (const c of cts) vals[`ct${c.channel}`] = `${c.activePower}+${c.activePower2}W`;
    for (const b of brs) vals[b.name.split(" ")[0]] = `${b.power}W/${b.rmsCurrent}A`;
    for (const [k, v] of Object.entries(vals)) { const key = w.name + "." + k; if (key in last && last[key] !== v) (changes[key] ||= []).push(Math.round((Date.now() - t0) / 1000)); last[key] = v; }
    line.push(w.name + " " + JSON.stringify(vals));
  }
  const text = line.join(" | "); if (text !== globalThis.prevLine) console.log(ts(), new Date().toISOString().slice(11, 19) + "Z", text); globalThis.prevLine = text;  // print only when something changed
  await new Promise(r => setTimeout(r, every * 1000));
}
console.log("seconds at which a stored value changed:", JSON.stringify(changes), "| websocket notifications:", wsCount);
ws.close();
