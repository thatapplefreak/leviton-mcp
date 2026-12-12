# leviton-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant control
the lights, fans and appliances of one home and answer questions about it, through
the My Leviton cloud: which devices there are and in which room, what is on, how
much electricity the home, a panel or a circuit has used and what it cost, and how
much the home is drawing now. Built on [FastMCP](https://gofastmcp.com), like its
sibling `subaru-mcp`.

- **Commands for lights, fans and appliances.** Turn on and off, set a light's
  brightness, set a fan's speed. No tool can switch a circuit or touch a panel.
- **Never run against a real device.** This server has never sent a command to a
  real device. See [Live checks](#live-checks-not-yet-run) before relying on it.
- **Brand-neutral tools.** Tools talk about lights, fans, rooms, panels and
  circuits. All Leviton code sits behind one internal interface.
- **Only confirmed requests.** The server can send only the requests that were
  checked against the real service: one login POST, a fixed list of GETs, and one
  request for commands, a PATCH of one device with exactly one of three bodies.
- **Never open to the internet without sign-in.** Over HTTP, one GitHub account
  is allowed and nothing else.

> **Unofficial.** This project is not affiliated with or endorsed by Leviton.
> Leviton publishes no API: everything here was worked out from the My Leviton web
> app, so it can break without notice, and using it may be against the My Leviton
> terms. You use it at your own risk.

## Status

Build step 2 of 4: **commands** for lights, fans and appliances, on top of step 1's
reads. The always-on connection (history and occupancy) and circuit switching come
later.

| | |
|---|---|
| Run live | Every read tool, over stdio, against one real account. |
| Never run live | Every command, and `set_device_kind`. **No command has been sent to a real device by this server.** They were built and tested against made-up data only, using request formats that were confirmed separately during research. The [live checks](#live-checks-not-yet-run) below must be run, on a device the owner names, before these commands are relied on. |
| Not yet | HTTP mode against real clients. Two-factor sign-in (the server stops with an error). |

An account with more than one home is refused: no tool takes or returns a brand ID.

## Requirements

- Linux (or WSL) with Python 3.14 and [`uv`](https://docs.astral.sh/uv/).
- A My Leviton account with one home and no two-factor sign-in.
- Optional: the [1Password CLI](https://developer.1password.com/docs/cli/) for
  secrets. For HTTP mode: a GitHub account and a tunnel that provides public HTTPS,
  such as Tailscale Funnel.

## Setup

```sh
git clone <this repository> leviton-mcp
cd leviton-mcp
uv sync
```

### Secrets

The server needs `LEVITON_EMAIL` and `LEVITON_PASSWORD` only when it has to sign
in. Copy [`deploy/secrets.env.example`](deploy/secrets.env.example) to
`~/.config/leviton-mcp/secrets.env` (or the path in `LEVITON_MCP_ENV_FILE`). It
holds a 1Password service account token and `op://` references:

```sh
OP_SERVICE_ACCOUNT_TOKEN=ops_...
LEVITON_EMAIL=op://<vault>/<item>/username
LEVITON_PASSWORD=op://<vault>/<item>/password
```

The file must be mode `0600`, owned by you, and outside any git repository, or the
server refuses to read it. Values already in the process environment win over the
file, and plain values work too, without 1Password.

### Sign-in and the token cache

The server signs in on first use, not at start-up, and keeps the whole login
response in `~/.local/state/leviton-mcp/token.json` (mode `0600`). The token
lasts 60 days; the server uses it until an hour before it expires, and signs in
again by itself when Leviton rejects it.

- A rejected password stops sign-in until the server restarts, to avoid locking
  the account. So does a locked account.
- If Leviton asks for a two-factor code, the server stops with
  `TWO_FACTOR_REQUIRED` and sends no code. A separate interactive sign-in step is
  planned but not built.
- A rate limit stops sign-in for 15 minutes. So does a fresh token that Leviton
  rejects straight after signing in (`AUTH_FAILURE`): the fresh token is kept, so
  the requests it works for go on working, and a request it is rejected for fails
  on its own, without signing in again, until the 15 minutes are over.

The home's ID, time zone and electricity rate are read once per process: restart
the server after changing the rate in the My Leviton app.

### Use it locally (stdio)

`.mcp.json` registers the stdio server as `leviton` for Claude Code: start Claude
Code in this directory and approve the server. Any MCP client that launches a
command can run `uv run leviton-mcp` the same way.

### Use it remotely (HTTP mode)

```
MCP client ──https──> tunnel (Tailscale Funnel, own port) ──http──> 127.0.0.1:8766 (this server)
                                                                     └─ sign-in ──> GitHub OAuth app
```

The server always listens on `127.0.0.1`; that is not configurable. It refuses to
start in HTTP mode unless the public URL, the allowed GitHub account and the OAuth
app secrets are all present. Its default port, 8766, differs from `subaru-mcp`'s
8765 so both can run on one machine.

**Who gets in.** One GitHub account, matched by numeric ID *and* login, checked at
sign-in and again on every request. A signed-in client can only be sent back to an
address on a fixed list (Claude's callback URLs and loopback ports by default).

Settings go in `~/.config/leviton-mcp/server.env`, copied from
[`deploy/server.env.example`](deploy/server.env.example). No secrets belong there.

| Variable | |
|---|---|
| `LEVITON_MCP_BASE_URL` | The tunnel's public URL, e.g. `https://<machine>.<tailnet>.ts.net:8443`. A port is allowed; a path is not. |
| `LEVITON_MCP_PORT` | Loopback port. Default `8766`. |
| `LEVITON_MCP_GITHUB_LOGIN`, `LEVITON_MCP_GITHUB_USER_ID` | The allowed account. `gh api user --jq .id` prints the ID. |
| `LEVITON_MCP_ALLOW_GROKBOT` | `true` also accepts Grok Bot's sign-in callbacks. |
| `LEVITON_MCP_EXTRA_REDIRECT_URIS` | Exact callback URLs for other clients, comma-separated. Wildcards, credentials and non-local `http` are refused at start. |

Secrets (in `secrets.env`): `LEVITON_MCP_GITHUB_CLIENT_ID` and
`LEVITON_MCP_GITHUB_CLIENT_SECRET`. The key that signs this server's own tokens is
generated on first start in `~/.local/state/leviton-mcp/oauth_signing_key`.

Steps:

> **Not yet run.** Steps 2 and 3 have not been carried out for this server: the
> `systemctl` commands, the `curl` 401 check, the `tailscale funnel` command and the
> port-8443 base URL were written for this README, and the funnel syntax in
> particular was written from memory. Check each against the tool's own help
> (`systemctl --help`, `tailscale funnel --help`) before relying on it.

1. **GitHub OAuth app.** This server needs its own, separate from `subaru-mcp`'s.
   github.com > Settings > Developer settings > OAuth Apps > New. Homepage URL:
   the base URL. Authorization callback URL: `<base URL>/auth/callback`.
2. **Service.** [`deploy/leviton-mcp.service`](deploy/leviton-mcp.service) is a
   systemd user unit. It assumes the repository is at `~/code/leviton-mcp` and that
   `op` is on the `PATH` it sets; edit both if yours differ.

   ```sh
   systemctl --user link ~/code/leviton-mcp/deploy/leviton-mcp.service
   systemctl --user enable --now leviton-mcp
   curl -i -X POST http://127.0.0.1:8766/mcp    # must answer 401
   ```

   Logs: `journalctl --user -u leviton-mcp -f`.
3. **Tunnel.** A Funnel serves one port per public port, and `subaru-mcp` already
   uses 443. Give this server another Funnel port, for example 8443, with something
   like `tailscale funnel --bg --https=8443 8766` (not yet run: check the syntax
   with `tailscale funnel --help`), and use
   `https://<machine>.<tailnet>.ts.net:8443` as the base URL. A path-based address
   on the shared port is refused by the settings check. Do this step last: it makes
   the server reachable from the internet.
4. **Client.** In Claude: Settings > Connectors > Add custom connector, URL
   `<base URL>/mcp`. Sign in with GitHub when prompted.

## Tools

Five tools read (annotated read-only) and five change things. Device, room, panel
and circuit names must match the lists exactly, case ignored. On a mismatch the
error lists the real names and nothing is substituted.

| Tool | |
|---|---|
| `list_devices` | Every device with its room, kind, kind source, online flag and state: on/off, brightness (dimmable lights that are on), speed (fans that are on). Optional `room` and `kind` filters. Also returns the room names and any kind override that matches no device. |
| `what_is_on` | Only the devices that are on, in the home or one `room`, and how many devices are offline. |
| `list_panels` | The panels and their circuits by position, and which circuits are metered. |
| `usage` | kWh and cost for the whole home, one `panel` or one metered `circuit`, in a `view`: `day` (today by hour, up to now), `7_days`, `30_days` (the days before today), `12_months` (up to 12 months by month, ending with this month; whether that is the calendar year or the 12 months ending this month is not confirmed yet). Cost uses the rate saved in the My Leviton app; without one there are no cost figures. The result says what it covers at the top level: `covers` (`whole_home`, `panel` or `circuit`), and `panel` and `circuit` names when they apply. |
| `current_draw` | Watts now for the whole home (from the measurement where the supply enters the main panel) and each metered circuit, highest first; or one panel or circuit. Only as recent as each panel's last reported change. A two-pole circuit also shows each leg, and its total is marked unconfirmed. A circuit with no reported draw has no figure. |
| `turn_on`, `turn_off` | Turn a target on or off. A fan comes on at its last speed. Turning on an open-flame appliance returns a flame warning. |
| `set_brightness` | Set a `brightness` from 1 to 100 on a dimmable light or the lights of a target. A value outside a light's own range is set to the nearest allowed value, and the result says what was set. A light that is off is turned on. Lights that cannot dim are skipped (refused when named). |
| `set_speed` | Set a fan, or the fans of a target, to `low`, `medium`, `high` or `max`. A fan that is off is turned on at that speed. |
| `set_device_kind` | Set a device's kind override, or remove it with `no_override` (see [Kinds](#kinds)). |

State is what the cloud last recorded. Circuits that are not metered have no
figures, and the tools say so rather than estimate. Errors look like
`[CODE] message`.

### Commands

A command's target is one of:

| Inputs | Target |
|---|---|
| `device` | The one device with that name. |
| `device` and `room` | The one device with that name in that room, to tell apart two devices with the same name. |
| `kind` and `room` | Every device of that kind in that room. |
| `kind` | Every device of that kind in the home. |

`kind` is `light`, `fan`, `appliance` or `open_flame_appliance` (`set_brightness`
takes only `light`, `set_speed` only `fan`). `appliance` includes open-flame
appliances; `light` never includes an appliance. A target never mixes kinds, and
there is no whole-home target without a kind.

Every command reads the home fresh, refuses devices the cloud shows offline, sends
each device its requests, then waits up to 5 seconds for the device's own message.
Nothing is ever resent. Each device in the result has one outcome:

| Outcome | |
|---|---|
| `confirmed` | The cloud accepted every request, and the device's own message arrived. |
| `unconfirmed` | Sent, but the device did not confirm. `no_device_message`: its message did not arrive within 5 seconds. `no_live_connection`: the live connection could not be opened. `live_connection_lost`: it closed during the command, before this device's wait ended. `no_answer_from_cloud`: the request reached the network but the cloud did not answer, so whether it was applied is not known; read the device's state before sending another command. `device_reported_different_state`: the device's message contradicted the command. For `no_device_message`, `no_live_connection` and `live_connection_lost` the cloud accepted the command; in testing the device's message was missing for about a third of commands that did work. |
| `refused_offline` | The cloud shows the device offline; nothing was sent. |
| `skipped` | The command does not apply to this device in a kind target (`cannot_dim`, `no_speeds`); nothing was sent. |
| `failed` | The cloud refused a request (`cloud_refused` with the HTTP status, `rate_limited`, `sign_in_rejected`, or `turned_on_refused` when a brightness or speed was stored but turning on was refused), or a brightness or speed was stored but the request to turn the device on could not be sent (`turn_on_not_sent`). |
| `not_sent` | Nothing was sent to this device: an earlier device hit a rate limit, a rejected sign-in or no answer, so the rest were left alone; or the server could not sign in to send its request (`sign_in_failed`), or could not connect to the cloud at all (`could_not_connect`: nothing was written to the network, so nothing changed, and the rest are left alone too). |

Turning on an open-flame appliance adds `flame_warning` to the result, whatever the
outcome, for the assistant to pass on. It never blocks the command, and turning one
off gives none.

A loose cap stops runaway loops: at most 30 commands in any minute, for the whole
server, where a command on many devices counts once. The 31st is refused with
`COMMAND_LIMIT`, sends nothing and says when the next can go. There is no daily cap
and no cooldown, and a restart clears it.

## Kinds

Every device has one kind: `light`, `fan`, `appliance` or `open_flame_appliance`.
It comes from the icon picked for the device in the My Leviton app:

| Kind | Icons |
|---|---|
| Fan | `ceiling-fan` |
| Open-flame appliance | `fireplace` |
| Appliance | `exhaust-fan`, `coffee`, `fountain`, `garage`, `gate`, `gfci-outlet`, `outdoor-plugin`, `plugin`, `receptacle`, `pool`, `straightener`, `schlage-lock`, `evse-charger`, `battery-circuit`, `breaker`, `bridge`, `load-center`, `ldata`, `lwhem` |
| Light | `architect-lamp`, `bulb`, `led-bulb`, `cabinet`, `chandelier`, `christmas-lights`, `entryway-light`, `eyeball-light`, `flood-double`, `flood-single`, `floor-lamp`, `flush-mount`, `outdoor-lamp`, `pendant`, `recessed`, `recessed-group`, `sconce-indoor`, `sconce-outdoor`, `string-lights`, `table-lamp`, `torchiere-lamp`, `track-lights`, `tree`, `uplight`, `vanity`, `walkway-lights` |

Generic icons that describe the control rather than what it powers (`default`,
`switch`, `dimmer`, `motion-sensor`, `modular-dimmer`, `modular-switch`,
`voice-dimmer`, `scene-controller-switch`, `scene-controller-switch-no-load`) and
a missing icon give Light, or Fan on a fan-speed controller. Any other icon gives
Appliance (or Fan on a fan-speed controller), so an unknown device is never one of
"the lights". These cases report `kind_source: default`.

The `kind` filter `appliance` includes open-flame appliances;
`open_flame_appliance` narrows to those alone.

### Kind override file

Corrections live in `~/.config/leviton-mcp/kind-overrides.json`, mode `0600`:

```json
{
  "version": 1,
  "overrides": {
    "Den Hearth": "open_flame_appliance",
    "Bath Fan": "appliance"
  }
}
```

Names match device names with case ignored. The file is read again on every call,
so edits apply without a restart. Overridden devices report
`kind_source: override`, and `list_devices` lists names that match no device. A
file that is not valid JSON, has the wrong version, names an unknown kind, repeats
a name (also differing only in case), or is readable by others is refused with
`CONFIG_INVALID`.

`set_device_kind` changes the file for one device name, or removes its entry with
`no_override` (also for an entry that matches no device any more). It keeps every
other entry, rewrites the file sorted by name, and refuses to touch a file that does
not load, so hand edits are never overwritten. The file stays hand-editable; only
its formatting is not kept.

## Safety properties

- The HTTP client refuses any request that is not on its confirmed list before it
  reaches the network. Its one request that changes anything is a PATCH of one
  device (`/IotSwitches/<number>`, no query) with exactly one of `{"power": "ON"}`, `{"power": "OFF"}` or
  `{"brightness": n}` with n a whole number from 1 to 100. Nothing can reach a panel,
  breaker or circuit, and panels are never put into live mode. No PUT, no DELETE.
- The live connection (the websocket that carries each device's own message) is
  opened only while a command runs and closed when it ends. It may send only the
  sign-in and subscriptions to the devices being sent to; anything else is refused before it is sent.
- Nothing is resent: no request goes twice to a device, and no command is repeated
  by the server. Commands are limited by the cap above.
- Tool results are built from brand-neutral fields only, and a scrubber drops
  identifier keys (IDs, serials, MAC and IP addresses, addresses, coordinates,
  tokens) at any depth as a backstop.
- The password, email, token (also in energy request URLs) and GitHub client
  secret are scrubbed from every log line and result. The HTTP and websocket
  libraries' loggers are held at WARNING: they log full URLs and frames, and the
  live connection's sign-in frame holds the token and the email.
- Library exception text is never forwarded. Clients get a fixed message per code.
- Each tool call and its outcome is logged without arguments. A command's outcome
  line adds how many devices had each outcome and whether the live connection
  opened, never names.
- Every file the server writes is mode `0600` in a `0700` directory, written
  atomically. A state file others can read is refused.

## Development

```sh
uv run leviton-mcp                     # stdio
uv run leviton-mcp --transport http    # loopback HTTP; needs the settings above
uv run pytest        # mocks only; a fixture blocks real network connections
uv run ruff check . && uv run ruff format --check .
```

Tests drive the real MCP tools through FastMCP's in-memory client, with My
Leviton's HTTP replaced by canned, invented replies and the live connection by a
fake linked to them. Both record any request or message outside the confirmed list,
and the test fails at teardown even when the server turned it into an error result. Never put a real device,
room, panel or circuit name, an ID, a reading, a login or a token in an issue, a
pull request or a test.

## Live checks (not yet run)

None of these has been run. Each sends a command to a real device, so each waits
until the owner names the device and the time. Suggested: one dimmable light, one
light that only turns on and off, and one fan, not an open-flame appliance unless
the owner chooses to. Results go in `research/API.md`, without home data. The full
list, with what each check decides, is in the step 2 spec (issue #3).

1. **The device's own message.** About ten times per command on each device: does a
   message without `client_id` arrive within 5 seconds, and how often? Does the
   cloud's echo always carry `client_id`, and the device's report never?
2. **A brightness to a dimmable light that is off.** Does it come on, stay off with
   the value stored, or ignore it? Then turning it on: does it come on at that
   brightness without a flash at the old one?
3. **A speed to a fan that is off.** The same questions.
4. **Brightness at the ends of a light's range.** Does it respond sensibly?
5. **A command matching the current state** (on to a device already on): accepted,
   and does the device send its own message?
6. **A press of the wall control** while subscribed: can its message be told apart
   from the device's report after a command?
7. **How current the online flag is** after a device loses power, and after it is back.
8. **Subscription timing:** without the 1-second pause, is the device's report missed?
9. **Several commands in quick succession:** any rate limit or refusal?
10. **The live connection's sign-in with a token this server obtained**, and what a
    rejected token looks like there.
11. **A command with an invalid token:** refused with 401, and nothing changes?

## API notes

[`research/API.md`](research/API.md) records what is known about the My Leviton
cloud, with ✅ on what was confirmed against a real account.
[`research/endpoints.md`](research/endpoints.md) lists every endpoint the web app
knows.
