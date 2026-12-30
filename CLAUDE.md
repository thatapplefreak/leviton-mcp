# leviton-mcp

An MCP server that lets the owner's AI assistants control the lights, fans and appliances in one home, read its energy use, and switch its metered circuits. It talks to the My Leviton cloud; Leviton is the first brand, and the tools are brand-neutral so others can be added. Sibling project to `subaru-mcp`.

This file is the standing brief for AI coding assistants working in this repository. The rules below are not suggestions. Use the words in `GLOSSARY.md`; decision records are in `docs/adr/`.

**Status:** all four steps are implemented. Device commands were checked against two real devices on 2026-12-12. The always-on connection has recorded real changes, and a reconnect and a token renewal were exercised live (2026-12-13 and 2026-12-14). The circuit requests were confirmed by hand on 2026-12-14, and the server's own circuit tools passed live check LC1 on one circuit on 2026-12-20. Remote access went live on 2026-12-20: Claude signed in through the shared host name. The log of live checks, done and remaining, is `docs/live-checks.md`; the open issues are #6, #8 and #10.

## Scope and build order

Each step is usable on its own before the next starts.

1. **Reads:** list devices with their rooms and kinds; what is on; usage and cost; current draw.
2. **Commands** for lights, fans and appliances.
3. **The always-on connection:** history and occupancy.
4. **Circuit switching**, only after a live test the owner supervises.

Not in scope: rules that run on their own inside the server, Leviton scenes and schedules, device setup or renaming, a second brand, more than one home or account, and Leviton hardware the owner does not have (the older panel hub, EV chargers, the no-neutral bridge).

## Shape

- Standalone service built like `subaru-mcp`: Python with `uv`, FastMCP over streamable HTTP plus a stdio entry point, a systemd user service bound to localhost, GitHub sign-in limited to the owner's account, a Tailscale Funnel, 1Password for secrets. A container image and Compose file are a second way to run the same HTTP server and recorder; the systemd units stay.
- Copy `subaru-mcp`'s generic parts (sign-in, secrets loading, log scrubbing, limits, CI). Do not change `subaru-mcp` and do not create a shared library.
- Clients: the Claude connector and Grok Bot over HTTPS, and Claude Code locally.
- Public address: Claude connects on port 443 only, and the machine has one public name, which `subaru-mcp` already uses. So a reverse proxy (nginx) on loopback sits in front of both servers and this one is served under the path `/leviton` (`docs/adr/0005`). The proxy's own files are not in this repository (owner, 2026-12-20): do not add them back. The base URL carries that prefix; the address clients use is the base URL plus `/mcp`. Since 2026-12-20 (owner) `subaru-mcp` is served under `/subaru` on the same proxy, and the root answers 404. Do not change `subaru-mcp` from this repository.
- Tools and wording are brand-neutral. All Leviton code sits behind one internal interface. No plugin system and no multi-brand settings (`docs/adr/0001`).
- The server signs in with the owner's own My Leviton login for now.

## Devices and commands

- A device's kind comes from the icon chosen in the My Leviton app. A kind override, kept on the host, can correct it, and assistants can change it through a tool.
- A command targets one named device, one kind in a room, or one kind across the home. A target never mixes kinds.
- A target of appliances includes open-flame appliances; a target of lights never includes an appliance (owner, 2026-12-11).
- Names must match the server's list exactly (case ignored). On a mismatch, change nothing and return the real names. Never pick a substitute.
- Commands are always available: there is no enable setting. A loose cap stops runaway loops only: 30 commands a minute (the figure the owner accepted as the example), where a command with a kind target counts once. No daily cap and no cooldown.
- Brightness outside a light's range goes to the nearest allowed value, and the result says what was set. Setting a brightness turns the light on.
- Fan speeds are low, medium, high and max. Turning a fan on without a speed uses its last speed.
- Turning on an open-flame appliance returns a flame warning for the assistant to pass on. Nothing is blocked, and turning one off gives no warning.
- A command returns as soon as the cloud answers. Its result says the cloud accepted the command and what the cloud now records; it never says the device changed (`docs/adr/0004`, which replaces 0003). Refuse when the cloud shows the device offline. Never resend.

## Energy

- Usage and cost for the whole home, each panel and each metered circuit, in the four views Leviton provides: a day by hour, 7 days, 30 days, 12 months. Cost uses the rate saved in My Leviton.
- Current draw is a plain read of the stored readings. Never switch a panel into live mode.
- Circuits that are not metered have no figures; say so rather than estimating.

## History and occupancy

- The server stays connected and records every change it sees, noting whether it came from this server or from elsewhere.
- Keep device changes for 90 days and occupancy changes for 7 days.
- Changes outside a monitoring window are missing: say so rather than claiming nothing happened.
- Assistants can read current occupancy for the devices that report it.

## Circuit switching

- Off and on, one named circuit per command. No group or whole-panel command.
- Every switch-off result carries a switch-off warning naming the circuit. Nothing is refused.
- The two requests (off and on) were confirmed in a live test the owner supervised on 2026-12-14, on one two-pole breaker on the newer hub: see `research/API.md`, "Circuit switching". Send exactly those two requests and nothing else to a circuit or panel. A circuit, unlike a device, gives a real sign that the panel acted: its record's `remoteState` changes only when the hub reports back.

## What is known about the API

- Leviton publishes no API. Everything was reverse engineered from the My Leviton web app and checked against one real account (`docs/adr/0002`).
- `research/API.md` records it; ✅ marks what was confirmed live. `research/endpoints.md` lists every endpoint the web app knows.
- The cloud does not validate values. The client must keep dimmers within their limits and snap fan speeds itself.
- Do not send a request whose format has not been verified. Sending a guessed body to a real home is not acceptable.
- If Leviton asks for a two-factor code, stop with a clear error. The owner signs in through a separate interactive script, never inside a tool call.

## Open items

- No reliable sign exists that a device applied a command: a live test on 2026-12-12 showed the device's own message arrives only when its signal-strength reading changes. Results report cloud acceptance only (`docs/adr/0004`).
- How accurate the stored draw readings are has not been checked.
- A separate, limited My Leviton account for the server: revisit after testing one against the real service.

## Rules

- Never put secrets, tokens, or anything that identifies the owner's home in the repo: residence and device IDs, device and room names, IP addresses, coordinates, real readings. `research/samples/` and `research/site/` are git-ignored for this reason. Test data is made up.
- Secrets come from the 1Password CLI. Machine-specific settings live in `~/.config/leviton-mcp/`, state (including the history) in `~/.local/state/leviton-mcp/`, readable only by the owner, never in the repo.
- Unit tests use mocks only. No live network in CI.
- Live checks against the real home are read-only unless the owner has agreed to a write for that specific device or circuit.

## Working with the owner

- Direct, short answers; bulleted lists; no long preambles.
- Ask questions one at a time, with the question tool.
- Ask before anything that changes a real device.
- Keep the owner's decisions separate from your own recommendations. Do not record a suggestion as decided.

## Agent skills

### Issue tracker

Issues live in this repo's GitHub Issues, managed with the `gh` CLI. See `docs/agents/issue-tracker.md`.

### Triage labels

The five default triage labels: `needs-triage`, `needs-info`, `ready-for-agent`, `ready-for-human`, `wontfix`. See `docs/agents/triage-labels.md`.

### Domain docs

Single-context: one `GLOSSARY.md` at the repo root, and decision records in `docs/adr/`. See `docs/agents/domain.md`.
