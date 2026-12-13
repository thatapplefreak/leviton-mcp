# leviton-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant control
the lights, fans and appliances of one home and answer questions about it, through
the My Leviton cloud: which devices there are and in which room, what is on, how
much electricity the home, a panel or a circuit has used and what it cost, and how
much the home is drawing now. Built on [FastMCP](https://gofastmcp.com), like its
sibling `subaru-mcp`.

- **Commands for lights, fans and appliances.** Turn on and off, set a light's
  brightness, set a fan's speed. No tool can switch a circuit or touch a panel.
- **History and occupancy.** The HTTP service (or the recorder) stays connected to
  the cloud and records each change it sees, and says when it was not watching.
  Assistants can read which rooms are occupied. **First run against the real
  service on 2026-12-13**, while the home was quiet: no real change has been
  recorded yet.
- **Results say what the cloud accepted.** A command returns as soon as the cloud
  answers, and reports what the cloud accepted and now records, never that a device
  changed: nothing the cloud sends shows that.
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

Build step 3 of 4: **the always-on connection** (history and occupancy), on top of
step 1's reads and step 2's commands. Circuit switching comes later.

| | |
|---|---|
| Run live | Every read tool, over stdio, against one real account. The commands, on 2026-12-12, against one dimmable light and one fan, through the research script with its guards: first the step 2 code, which still waited for each device's own message, then the current code, which reports cloud acceptance only ([issue #5](../../issues/5); see the [live checks](#live-checks) below). |
| First run live | **The always-on connection, the recorder (`--transport record`), `history` and `occupancy`** ([issue #7](../../issues/7)): on 2026-12-13 the recorder connected to the real service and was watched for about half an hour, and both tools answered from a separate process while it ran (see the [live checks](#live-checks) below). The home was quiet, so no real change has been recorded yet. |
| Not yet run live | Recording a real change, the hourly home read, a reconnect and its backoff, the 90-second silence limit, and a renewed token on an open connection: these have run against made-up data and a fake connection only. `set_device_kind`. |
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

### Record the history (record mode)

> **First run on 2026-12-13.** The command below was run against the real service
> and watched for about half an hour, during which the home was quiet, so no real
> change was recorded (see [Live checks](#live-checks)). The systemd example has
> never been installed or started.

History is recorded only by a long-running process: the HTTP service, or this mode,
which keeps the live connection and records the history but serves no tools and
opens no listener. It needs only the sign-in secrets above.

```sh
uv run leviton-mcp --transport record     # Ctrl-C or SIGTERM stops it cleanly
```

[`deploy/leviton-mcp-recorder.service`](deploy/leviton-mcp-recorder.service) is a
systemd user unit for it (not yet run). Only one process records at a time: if the
HTTP service and the recorder both run, whichever started first records and the other
reads the files, and takes over within a minute if the first stops. A configuration
error exits with status 2, as in the other modes.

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

Seven tools read (annotated read-only) and five change things. Device, room, panel
and circuit names must match the lists exactly, case ignored. On a mismatch the
error lists the real names and nothing is substituted.

| Tool | |
|---|---|
| `list_devices` | Every device with its room, kind, kind source, online flag and state: on/off, brightness (dimmable lights that are on), speed (fans, also while off: the speed `turn_on` uses). Optional `room` and `kind` filters. Also returns the room names and any kind override that matches no device. |
| `what_is_on` | Only the devices that are on, in the home or one `room`, and how many devices are offline. |
| `list_panels` | The panels and their circuits by position, and which circuits are metered. |
| `usage` | kWh and cost for the whole home, one `panel` or one metered `circuit`, in a `view`: `day` (today by hour, up to now), `7_days`, `30_days` (the days before today), `12_months` (up to 12 months by month, ending with this month; whether that is the calendar year or the 12 months ending this month is not confirmed yet). Cost uses the rate saved in the My Leviton app; without one there are no cost figures. The result says what it covers at the top level: `covers` (`whole_home`, `panel` or `circuit`), and `panel` and `circuit` names when they apply. |
| `current_draw` | Watts now for the whole home (from the measurement where the supply enters the main panel) and each metered circuit, highest first; or one panel or circuit. Only as recent as each panel's last reported change. A two-pole circuit also shows each leg, and its total is marked unconfirmed. A circuit with no reported draw has no figure. |
| `turn_on`, `turn_off` | Turn a target on or off. A fan comes on at its last speed. Turning on an open-flame appliance returns a flame warning. |
| `set_brightness` | Set a `brightness` from 1 to 100 on a dimmable light or the lights of a target. A value outside a light's own range is set to the nearest allowed value, and the result says what was set. A light that is off is turned on. Lights that cannot dim are skipped (refused when named). |
| `set_speed` | Set a fan, or the fans of a target, to `low`, `medium`, `high` or `max`. A fan that is off is turned on at that speed. |
| `set_device_kind` | Set a device's kind override, or remove it with `no_override` (see [Kinds](#kinds)). |
| `history` | The changes this machine recorded, newest first: on, off, a new brightness or speed, a room becoming occupied or empty, with where each came from. Filters: one `device`, a `room`, a `kind`, `changes` (`all`, `state`, `occupancy`), `since` and `until` (ISO 8601; without an offset, the home's local time; default the last 24 hours), `limit` (1 to 500, default 50). Also the monitoring windows and the gaps for the period. Reads files on this machine only, never the cloud (see [History and occupancy](#history-and-occupancy)). |
| `occupancy` | Each device that reports occupancy, by room: `occupied` or `empty` as the cloud last recorded it, its online flag, and `since` when the history shows it. Optional `room`. Says so when no device reports occupancy. |

State is what the cloud last recorded. Circuits that are not metered have no
figures, and the tools say so rather than estimate. Errors look like
`[CODE] message`.

The cloud sometimes answers a read with a passing 502, 503 or 504. Such a read is
sent once more after a second; if that is answered the same way, the tool fails
with `SERVICE_UNAVAILABLE` and says it usually passes within a minute or two. The
sign-in and command requests are never sent twice.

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
each device its requests one device at a time, and returns as soon as the cloud has
answered the last one. Nothing waits for the device: the cloud records a command as
soon as it accepts it, and nothing it sends shows whether the device itself acted on
it ([ADR 0004](docs/adr/0004-report-cloud-acceptance-without-waiting.md)). Nothing is
ever resent.

What is sent to each device:

- `turn_on` and `turn_off`: one request, power on or off.
- `set_brightness` and `set_speed`: the brightness or speed first. If the cloud's
  answer shows the device on, nothing more is sent: on the two models tested, that
  one request records a device that was off as on at the new brightness or speed. If
  the answer shows it off, or cannot be read, one "power on" request follows, so a
  model that behaves differently still gets it. Nothing follows a request the cloud
  did not accept.
- A command for the state the cloud already records is still sent, because the
  record can be out of date.

Each device in the result has one outcome:

| Outcome | |
|---|---|
| `accepted` | The cloud accepted every request sent for the device. `record_differs`: its answer records a different state from the one asked for. `record_not_readable`: its answer could not be read, or gave no whole-number brightness or speed. |
| `unknown` | A request was sent but the cloud did not answer it (`no_answer_from_cloud`), answered with an error of its own (`cloud_error`, with the HTTP status), or answered with another status this server does not understand, such as 202, 204 or a redirect (`answer_not_understood`, with the HTTP status). Whether it was applied is not known: read the device's state before sending another command. |
| `failed` | The cloud refused a request (`cloud_refused` with the HTTP status, `rate_limited`, `sign_in_rejected`), or accepted the brightness or speed and then refused the request to turn the device on (`power_on_refused`), or that request could not be sent (`turn_on_not_sent`). |
| `refused_offline` | The cloud shows the device offline; nothing was sent. |
| `skipped` | The command does not apply to this device in a kind target (`cannot_dim`, `no_speeds`); nothing was sent. |
| `not_sent` | Nothing was sent to this device: an earlier request was rate limited, rejected for its sign-in, unanswered, answered with a server error or answered in a way this server does not understand, so the rest were left alone; or the server could not sign in to send its request (`sign_in_failed`), could not connect to the cloud (`could_not_connect`: nothing changed, and the rest are left alone too), or refused to send it itself (`not_sendable`). |

Each device also shows `before`, its state as the fresh read recorded it, and, when
the cloud accepted a request for it, `recorded`: the state the cloud's answer
records (`null` when that answer could not be read). `same_state: true` marks a
device whose `before` already showed what was asked for. Notes in the result tell
the assistant how to word each outcome: "accepted by the cloud", never "done".

Turning on an open-flame appliance adds `flame_warning` to the result, whatever the
outcome, for the assistant to pass on. It never blocks the command, and turning one
off gives none.

A loose cap stops runaway loops: at most 30 commands in any minute, for the whole
server, where a command on many devices counts once. The 31st is refused with
`COMMAND_LIMIT`, sends nothing and says when the next can go. There is no daily cap
and no cooldown, and a restart clears it.

## History and occupancy

> **First run against the real service on 2026-12-13, while the home was quiet.**
> The connection, the monitoring window and both tools worked live, but no real change
> has been recorded yet: what is recorded for a change, where it came from, and the
> hourly read have run against made-up data and a fake live connection only. The live
> checks still to do are listed under [Live checks](#live-checks).

**What is recorded.** A *change* is one moment a device's state became different: on,
off, a new brightness, a new speed, or its room becoming occupied or empty (for the
devices that report occupancy). Signal strength, online and offline, and the cloud's
change reasons are not recorded. Repeats and housekeeping messages record nothing.

**Where a change came from.** Each change has a `source`, and `via` when it was seen
live:

| `source` | `via` | |
|---|---|---|
| `this_server` | `cloud_client` | This server (any of its processes, stdio included) asked the cloud for it moments before (a command request sent at most 10 s before, showing the requested value). It is what the cloud recorded, not proof the device acted. |
| `elsewhere` | `cloud_client` | Another cloud client asked the cloud for it: the brand's app, another service, possibly a schedule. |
| `elsewhere` | `no_cloud_client` | Reported without a cloud client, as changes made at the device look. Whether schedules look like this too is not known. |
| `unknown` | | Not seen live: found when the connection was made again (`found: at_reconnect`) or in the hourly read (`found: in_read`), with `between` instead of a time. |

To tell this server's commands apart, every command request is noted just before it
is sent in a short-lived private journal (`sent-commands.jsonl`: time, the device's
key and the requested value, kept 10 minutes). A journal that cannot be written never
changes a command.

**Monitoring windows and gaps.** A monitoring window starts when the connection is
ready and the home has been read, and ends at the last message received on that
connection. `history` lists the windows and the gaps for the period asked about, and
says `monitored`: `all`, `part` or `none`. Changes during a gap are missing, and the
result says so. When a device's state differs at reconnect from what was last
recorded, that change is listed with `between` the two windows. Every hour the home
is read again: new devices are picked up, and a state that differs from what the
connection showed (with no message for that device in 5 minutes) is recorded as found
in a read, and the connection is renewed.

**Which process records.** The HTTP service and the record mode record; a stdio
process never does and never opens a live connection. A lock file lets only one
process record at a time; another retries every minute. A process that is not
recording reads the same files read-only and reports `recorder`: `another_process`
(and whether it is monitoring now) or `none`. So on a machine where neither the HTTP
service nor the recorder runs, `history` says nothing has been recorded.

**Files**, all in `~/.local/state/leviton-mcp/`, mode `0600`, never in the repo and
never logged:

| File | |
|---|---|
| `history.jsonl` | The changes and the window starts and ends, one JSON line each, each written whole in one call. Device changes are kept 90 days, occupancy changes 7 days; older ones are removed at start-up and every hour, and never shown. A damaged line is skipped and counted (`unreadable_lines`); a last line still being written is ignored. Empty lines are the recorder proving the file writable before each connection attempt; readers skip them and pruning removes them. |
| `monitoring-status.json` | Rewritten every minute by the recording process: `state` (`connecting`, `monitoring`, `waiting_to_reconnect` with `next_attempt`, `sign_in_stopped`, `history_not_writable`, `stopped`), `window_started` and `confirmed_until` (the last time the connection was known to work, and never later than the history holds), `updated`, `devices_not_monitored` (devices whose key cannot be subscribed, when there are any) and `problem` (why it is not recording, in general terms, when it is not). Another process takes it as monitoring only while `updated` is at most 3 minutes old; otherwise `history` adds a `status_note`. After a crash, the open window is ended at `confirmed_until`. |
| `recorder.lock` | Held by the recording process. |
| `sent-commands.jsonl` | The command journal above. |

A history, status or lock file others can read is refused (`CONFIG_INVALID`, and
nothing is recorded) until it is made private. If the history cannot be written (a
full disk, an exceeded quota), the window ends at the last moment the history took a
write and no connection is attempted until a real write proves it writable again,
retried with the same backoff as reconnects; recording then resumes by itself. While
the recorder is connected and its status is fresh, the time since the last message is
monitored (a change then would arrive as a newer message): `history` gives it as
`confirmed_until` with a `confirmed_note`, not as a gap. A window that is not confirmed
(a stale status, a recorder that stopped) ends at its last proven moment, and the rest
is a gap. When recording has stopped,
`history` says why (`problem`), in general terms; details are in the server log, and the
record mode exits with status 1 so that its service restarts it.

**Occupancy.** `occupancy` reads the cloud fresh, like `list_devices`. It gives
`since` only when the history shows the latest change to that occupancy and the server
has been monitoring without a gap since. Occupancy has so far only been seen reported
together with an on or off change, so a room becoming occupied while its light is
already on may not be recorded.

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
- The live connection (a websocket) is opened only by the recording process (the HTTP
  service or the record mode), never by stdio, and only to
  `wss://socket.cloud.leviton.com`. A guard lets through only the two confirmed
  messages: the sign-in, once and first, and after "ready" a subscription to one
  device of the latest home read, at most once per connection. No unsubscribe, no
  other model (nothing about panels, breakers or circuits), no answers to anything
  the service sends, and no client pings: the library's automatic ping is off. A
  message the guard refuses is not sent, and the connection is closed. Commands never
  use the live connection.
- Every wait on the live connection is bounded: 60 s for a home read, 15 s to open,
  15 s to "ready", 90 s of silence, 2 s to close. Reconnects back off 5 s, 30 s,
  2 min, 5 min, then every 15 min, and start over only after a connection stayed
  ready for 10 minutes; two attempts are never within 5 s. A renewed token reconnects
  at once, at most once in 10 minutes. A refused sign-in on the socket keeps the token
  and backs off. After any failed sign-in the recorder causes no other for 15 minutes.
  Intervals use a monotonic clock, so a step of the wall clock cannot stretch or
  shrink them. A message the connection cannot handle ends it (and the window) rather
  than leaving a window open without proof. Only the first connection has run against
  the real service: the reconnects, their backoff, the silence limit and a renewed
  token have not.
- Worst cases per hour, from these rules: at most 4 login requests from the recorder
  while sign-in keeps failing (5 in a closed 60-minute span); while connections keep
  failing, 8 attempts in the first hour and 4 an hour after that; in the worst mix (a
  connection that lasts exactly 10 minutes, then two failures, over and over) about 15
  connection attempts, so at most 15 sign-ins on the socket and about 31 home reads.
- Nothing is resent: no request goes twice to a device, and no command is repeated
  by the server. Commands are limited by the cap above.
- Tool results are built from brand-neutral fields only, and a scrubber drops
  identifier keys (IDs, serials, MAC and IP addresses, addresses, coordinates,
  tokens) at any depth as a backstop.
- The password, email, token (also in energy request URLs) and GitHub client
  secret are scrubbed from every log line and result. The HTTP libraries' loggers
  are held at WARNING because they log full URLs; so is the websocket library's,
  because the live connection's sign-in carries the token. The recorder logs counts,
  reason words, delays and close codes only: never a message, a name, a key or the
  cloud client marker.
- The history holds device and room names and when rooms were occupied: private files
  only, never logged.
- Library exception text is never forwarded. Clients get a fixed message per code.
- Each tool call and its outcome is logged without arguments. A command's outcome
  line adds how many devices had each outcome, never names.
- Every file the server writes is mode `0600` in a `0700` directory, written
  atomically. A state file others can read is refused.

## Development

```sh
uv run leviton-mcp                     # stdio
uv run leviton-mcp --transport http    # loopback HTTP; needs the settings above
uv run leviton-mcp --transport record  # the recorder only
uv run pytest        # mocks only; a fixture blocks real network connections
uv run ruff check . && uv run ruff format --check .
```

Tests drive the real MCP tools through FastMCP's in-memory client, with My
Leviton's HTTP replaced by canned, invented replies. The fake records any request
outside the confirmed list, and any request sent twice to one device in a command,
and the test fails at teardown even when the server turned it into an error result.
A fixture replaces socket connections, host name lookups and the websocket library's
connect functions for every test: each attempt fails at once and is recorded, and
any recorded attempt fails the test at teardown, so one the code swallows is still
caught. A connect function imported before the fixture runs is not replaced, but it
cannot reach a host without a lookup or a socket, which are.

The live connection is tested through a fake one (`tests/live.py`), handed to the
brand as its socket opener and scriptable per connection (ready, refused, never ready,
late, drops, silence, any message). It records a problem for any frame outside the
confirmed protocol (another URL, a first frame other than the sign-in with the cached
login, a second sign-in, a subscription before "ready", to another model, with extra
keys, an id not in the home or a repeat, `unsubscribe`, any other frame, a client
ping), which fails the test at teardown. The injectable clock and an injected sleep
drive windows, retention and the backoff without waiting. Never put a real
device, room, panel or circuit name, an ID, a reading, a login or a token in an
issue, a pull request or a test.

## Live checks

What has been checked against the real home and what remains, from the spec in
[issue #5](../../issues/5). Results go in `research/API.md`, without home data.

**Settled on 2026-12-12** (one dimmable light and one fan):

- The device's own message arrives only when its signal-strength reading changes, so
  it cannot show that a command was applied. This led to
  [ADR 0004](docs/adr/0004-report-cloud-acceptance-without-waiting.md).
- A brightness to a dimmable light that is off, and a speed to a fan that is off: the
  cloud records it on at the new brightness or speed from that one request. What the light or fan
  physically did was not watched.
- A brightness at either end of a light's range is accepted and stored (not watched).
- A request matching the current state is answered 200, with no device message.
- Subscription timing, and the websocket sign-in with the server's own token: moot,
  since the server opens no websocket.
- Ten commands in about 4 seconds drew no rate limit.
- A command with an invalid token is refused with 401, and nothing changes.

**The current command results, checked on 2026-12-12** after the code review, on the
same two devices (no other device), with the research script
`research/tools/server_live.py` and its guards (usage at the top of the file; its log
stays in the git-ignored `research/samples/`):

- The server's command tools were run once: nine commands, and every call was
  reported `accepted`.
- A brightness to the light while it was off, and a speed to the fan while it was
  off, each sent exactly one request. The cloud's reply recorded the device on, so no
  power-on request followed.
- A brightness below the light's minimum was set to the nearest allowed value, with a
  note saying so.
- A `turn_on` of the light while it was already on was sent and reported `accepted`
  with `same_state` true.
- Every `recorded` state matched a direct read of the record taken after the call.
- Each call took about a quarter to a third of a second. There were no errors, no
  retries and no websocket attempts.
- The research script restored both devices. The fan needed its second restore pass:
  the read straight after the first pass showed a value other than the one just sent
  (cause not established).

**The always-on connection, first run on 2026-12-13** ([issue #7](../../issues/7)):
the recorder (`--transport record`) was started against the real service, watched for
about half an hour, then left running.

- It made one connection, which was ready in under a second with every device
  subscribed. It reused the cached token and sent no login request. There were no
  reconnects, warnings or errors.
- The cloud sent a message about once a minute, and the time monitoring is confirmed
  until advanced with it.
- Every file it wrote was private to the owner, and the token appeared in none of them.
- From a separate process, `history` and `occupancy` both answered while the recorder
  ran, said that another process was recording, and did not disturb it.
- The home was quiet during the watch, so no change of any kind was recorded.

**Still to do for step 3.** Recording a real change, the hourly home read, a
reconnect and its backoff, the 90-second silence limit, and what happens when the
token is renewed have still only run against made-up data. Each check is read-only
for the server; those marked *owner* need someone in the home:

- L1: leave the recorder connected for a day. Half an hour is done: a message about
  once a minute, and the idle connection stayed open (the silence limit is 90 s). A
  full day is not.
- L2 (owner): does a change from the brand's app, and one from a schedule, carry the
  cloud client marker?
- L3 (owner): is the marker's value the same for this server's commands and the
  brand's app on the same account?
- L4: renew the token while a connection is open: does it keep delivering, get closed,
  or go quiet?
- L5: the change reason values against known causes (not interpreted in code).
- L6 (owner): is occupancy ever sent without an on or off change?
- L7: does the cloud's occupancy record follow the pushed value within seconds?
- L8 (owner): a wall-control press, observed: recorded `elsewhere`/`no_cloud_client`?
- L9: do "not ready", "challenge" or "deleted" ever arrive on a long-lived connection?
- L10: one day of recording in HTTP mode: windows, reconnect reasons, reconciliation
  findings, file sizes.

**Still to do** (each needs the owner; not needed before the current commands are
used):

1. A press of the wall control: what the cloud records and sends (needed by step 3).
2. How current the online flag is when a device loses power and comes back (the
   offline refusal relies on it).

What the devices physically do with a brightness sent while off, or with a value at
the end of the range, needs someone watching; it is not required here.

## API notes

[`research/API.md`](research/API.md) records what is known about the My Leviton
cloud, with ✅ on what was confirmed against a real account.
[`research/endpoints.md`](research/endpoints.md) lists every endpoint the web app
knows.
