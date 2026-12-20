# leviton-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant control
the lights, fans and appliances of one home, switch its metered circuits off and on,
and answer questions about it, through the My Leviton cloud: which devices there are
and in which room, what is on, how much electricity the home, a panel or a circuit
has used and what it cost, and how much the home is drawing now. Built on
[FastMCP](https://gofastmcp.com), like its sibling `subaru-mcp`.

- **Commands for lights, fans and appliances.** Turn on and off, set a light's
  brightness, set a fan's speed.
- **Circuit switching: run live on one circuit only.** Switch one named metered
  circuit off, or back on. Every switch-off that was sent carries a switch-off
  warning: power to everything on the circuit was cut (or may have been), the
  circuit still looks on at its handle in the panel, and it is not safe to work on.
  The result says whether the panel itself reported the new state. The two requests
  were confirmed by hand in a supervised live test on 2026-12-14, and the server's
  own circuit tools passed one supervised live check on 2026-12-20, on one two-pole
  circuit drawing nothing. Other kinds of circuit, and every outcome but `reported`
  and an already-off `not_sent`, have run against made-up data only (see
  [Circuit switching](#circuit-switching)).
- **History and occupancy.** The HTTP service (or the recorder) stays connected to
  the cloud and records each change it sees, and says when it was not watching.
  Assistants can read which rooms are occupied. **Run against the real service on
  2026-12-13 and 2026-12-14**: about 21 hours on one connection, with real changes
  recorded, then a reconnect and a token renewal.
- **Results say what is known.** A device command returns as soon as the cloud
  answers, and reports what the cloud accepted and now records, never that a device
  changed: nothing the cloud sends shows that. A circuit, unlike a device, gives a
  real sign: a circuit command waits up to about 25 seconds for the panel's own
  report and says whether it came.
- **Brand-neutral tools.** Tools talk about lights, fans, rooms, panels and
  circuits. All Leviton code sits behind one internal interface.
- **Only confirmed requests.** The server can send only the requests that were
  checked against the real service: one login POST, a fixed list of GETs, a PATCH of
  one device with exactly one of three bodies, and a PATCH of one circuit with exactly
  `{"remoteTrip": true}` or `{"remoteOn": true}`. Nothing is ever sent to a panel's
  hub.
- **Never open to the internet without sign-in.** Over HTTP, one GitHub account
  is allowed and nothing else.

> **Unofficial.** This project is not affiliated with or endorsed by Leviton.
> Leviton publishes no API: everything here was worked out from the My Leviton web
> app, so it can break without notice, and using it may be against the My Leviton
> terms. You use it at your own risk.

## Status

Build step 4 of 4: **circuit switching**, on top of step 1's reads, step 2's commands
and step 3's always-on connection (history and occupancy). All four steps are built.
The two circuit requests were confirmed once, by hand, in a live test the owner
supervised on 2026-12-14, and the server's own circuit tools passed live check LC1,
on one circuit, on 2026-12-20. The other circuit live checks are still to do
([issue #10](../../issues/10)).

| | |
|---|---|
| Run live | Every read tool, over stdio, against one real account. The commands, on 2026-12-12, against one dimmable light and one fan, through the research script with its guards: first the step 2 code, which still waited for each device's own message, then the current code, which reports cloud acceptance only ([issue #5](../../issues/5)). **The always-on connection, the recorder (`--transport record`), `history` and `occupancy`** ([issue #7](../../issues/7), [issue #8](../../issues/8)): on 2026-12-13 and 2026-12-14 the recorder ran for about 21 hours on one connection and recorded real changes, including two sent through the server's own tools; then the 90-second silence limit, a reconnect after the first backoff step, a renewed token and a clean stop each ran once (see the [live checks](#live-checks) below). The recorder's systemd unit, installed and started on 2026-12-20. |
| First run live | **`switch_off_circuit` and `switch_on_circuit`**, the circuit states in `list_panels`, and the research script's circuit mode: live check LC1 on 2026-12-20, one run on one two-pole circuit drawing nothing, which was switched off and back on (see [Live checks](#live-checks)). |
| First run live | **HTTP mode with real clients**, on 2026-12-20. Grok Bot signed in and called `list_panels` on a first address with a port of its own; Claude never contacted that address (see [Use it remotely](#use-it-remotely-http-mode)). After the move behind nginx, Claude and Grok Bot each signed in at the shared-name address and their requests were accepted. No tool has been called there yet, and no command has been sent over HTTP. |
| Not yet run live | Every other circuit case: a single-pole circuit, a circuit under load, a circuit off at its handle, tripped or locked, an offline panel, the pending, failed and unknown states, an invalid token ([issue #10](../../issues/10)). The later reconnect backoff steps. A command from the brand's own app while recording. The recorder's unit restarting after a failure, or starting at boot. `set_device_kind`. |
| Not yet | Two-factor sign-in (the server stops with an error). |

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

> **Run live on 2026-12-13 and 2026-12-14.** The command below ran against the real
> service for about 21 hours on one connection and recorded real changes; a reconnect,
> a renewed token and a clean stop each ran once (see [Live checks](#live-checks)).
> The systemd unit below was installed and started on 2026-12-20 and started first
> time; a restart after a failure and a start at boot have not been seen yet.

History is recorded only by a long-running process: the HTTP service, or this mode,
which keeps the live connection and records the history but serves no tools and
opens no listener. It needs only the sign-in secrets above.

```sh
uv run leviton-mcp --transport record     # Ctrl-C or SIGTERM stops it cleanly
```

[`deploy/leviton-mcp-recorder.service`](deploy/leviton-mcp-recorder.service) is a
systemd user unit for it, installed with the two `systemctl --user` commands in its
header (`link`, then `enable --now`; run on 2026-12-20). Only one process records at
a time: if the HTTP service and the recorder both run, whichever started first records
and the other reads the files, and takes over within a minute if the first stops. A
configuration error exits with status 2, as in the other modes.

### Use it remotely (HTTP mode)

```
MCP client ──https, port 443──> tunnel (Tailscale Funnel) ──http──> 127.0.0.1:8766 (this server)
                                                                     └─ sign-in ──> GitHub OAuth app
```

The server always listens on `127.0.0.1`; that is not configurable. It refuses to
start in HTTP mode unless the public URL, the allowed GitHub account and the OAuth
app secrets are all present. Its default port, 8766, differs from `subaru-mcp`'s
8765 so both can run on one machine.

**The public address must be on port 443.** Claude connects to a custom connector on
no other port: Anthropic's help article
[Get started with custom connectors using remote MCP](https://support.claude.com/en/articles/11175166-get-started-with-custom-connectors-using-remote-mcp)
says, under "Network requirements", that a URL naming another port cannot be reached
(read 2026-12-20). A Funnel port of its own (8443) was tried first on 2026-12-20: it
answered from the public internet, Grok Bot used it, and Claude never contacted it. It
was turned off again (`tailscale funnel --https=8443 off`): left on, it would be a
second public way in that bypasses nginx.

A Tailscale machine has one public name, so two servers on one machine have to share
it. See [Sharing one host name](#sharing-one-host-name) below; that is how the
owner's machine runs (`docs/adr/0005`).

**Who gets in.** One GitHub account, matched by numeric ID *and* login, checked at
sign-in and again on every request. A signed-in client can only be sent back to an
address on a fixed list (Claude's callback URLs and loopback ports by default).

Settings go in `~/.config/leviton-mcp/server.env`, copied from
[`deploy/server.env.example`](deploy/server.env.example). No secrets belong there.

| Variable | |
|---|---|
| `LEVITON_MCP_BASE_URL` | The public URL without the final `/mcp`: `https://<machine>.<tailnet>.ts.net`, or with a path prefix when a reverse proxy shares the name, `https://<machine>.<tailnet>.ts.net/leviton`. A prefix is plain segments of letters, digits, `-` and `_`. Refused at start: a URL ending in `/mcp`, a prefix that is one of the server's own addresses (`/auth`, `/token`, `/authorize`, `/register`, `/consent`, `/revoke`), a query, a fragment, credentials, and a host that is not a plain DNS name. A port is accepted, but Claude will not connect to one. |
| `LEVITON_MCP_PORT` | Loopback port. Default `8766`. |
| `LEVITON_MCP_GITHUB_LOGIN`, `LEVITON_MCP_GITHUB_USER_ID` | The allowed account. `gh api user --jq .id` prints the ID. |
| `LEVITON_MCP_ALLOW_GROKBOT` | `true` also accepts Grok Bot's sign-in callbacks. |
| `LEVITON_MCP_EXTRA_REDIRECT_URIS` | Exact callback URLs for other clients, comma-separated. Wildcards, credentials and non-local `http` are refused at start. |

Secrets (in `secrets.env`): `LEVITON_MCP_GITHUB_CLIENT_ID` and
`LEVITON_MCP_GITHUB_CLIENT_SECRET`. The key that signs this server's own tokens is
generated on first start in `~/.local/state/leviton-mcp/oauth_signing_key`.

Steps:

> **Run on 2026-12-20**, on the owner's machine, in the shared-name layout below: all
> four steps, and the checks listed under [Sharing one host name](#sharing-one-host-name).
> Claude signed in: the log shows it reading both discovery documents, the GitHub
> sign-in and approval in a browser, a token issued, and its requests accepted.
> **Not run:** the layout for a server alone on its host name
> (`tailscale funnel --bg 8766`); that command form is the one
> `tailscale funnel --help` documents.

1. **GitHub OAuth app.** This server needs its own, separate from `subaru-mcp`'s.
   github.com > Settings > Developer settings > OAuth apps > New OAuth App. Homepage
   URL: the base URL. Authorization callback URL: `<base URL>/auth/callback`, with the
   path prefix if the base URL has one.
2. **Service.** [`deploy/leviton-mcp.service`](deploy/leviton-mcp.service) is a
   systemd user unit. It assumes the repository is at `~/code/leviton-mcp` and that
   `op` is on the `PATH` it sets; edit both if yours differ.

   ```sh
   systemctl --user link ~/code/leviton-mcp/deploy/leviton-mcp.service
   systemctl --user enable --now leviton-mcp
   curl -i -X POST http://127.0.0.1:8766/mcp    # must answer 401
   ```

   Logs: `journalctl --user -u leviton-mcp -f`.
3. **Tunnel.** Do this step last: it makes the server reachable from the internet.
   Alone on its host name, `tailscale funnel --bg 8766` serves it on port 443 and the
   base URL is `https://<machine>.<tailnet>.ts.net`. When another server already has
   the name, follow [Sharing one host name](#sharing-one-host-name) instead.
4. **Client.** In Claude: the connectors page > Add > Add custom connector, URL
   `<base URL>/mcp`. Sign in with GitHub when prompted.

#### Sharing one host name

```
                                                     ┌─ /leviton/...    ──> 127.0.0.1:8766 (this server)
MCP client ──https, 443──> tunnel ──> 127.0.0.1:8764 ┤
                                       (nginx)       └─ everything else ──> 127.0.0.1:8765 (subaru-mcp)
```

[`deploy/mcp-proxy.nginx.conf`](deploy/mcp-proxy.nginx.conf) routes by path and
strips the prefix, and [`deploy/mcp-proxy.service`](deploy/mcp-proxy.service) runs it
as a systemd user unit. nginx comes from Homebrew, so nothing needs root. The other
server stays at the root, unchanged and unaware of the proxy.

```sh
brew install nginx
systemctl --user link ~/code/leviton-mcp/deploy/mcp-proxy.service
systemctl --user enable --now mcp-proxy
# in server.env: LEVITON_MCP_BASE_URL=https://<machine>.<tailnet>.ts.net/leviton
systemctl --user restart leviton-mcp
```

Three of this server's sign-in discovery addresses are *outside* its prefix, because
the standards put `.well-known` first: `/.well-known/oauth-protected-resource/leviton/mcp`,
`/.well-known/oauth-authorization-server/leviton`, and the OpenID alias of the second,
`/.well-known/openid-configuration/leviton`. The nginx file has a rule for each, and a
test checks those rules against the addresses the server really serves. Without them
the requests go to the other server, which cannot answer for this one; a client that
then falls back to the root addresses would be given the other server's sign-in
details.

The nginx file also refuses any address under the prefix that ends in a slash, and the
bare prefix. Asked for `/mcp/`, the server answers with a redirect that has lost the
prefix, which would send the client to the other server (seen on 2026-12-20, before
the rule was added).

Check it with the public host name in the `Host` header, before pointing the tunnel
at nginx. The first three answers must name this server, not the other one:

```sh
H=<machine>.<tailnet>.ts.net; P=http://127.0.0.1:8764
curl -si -X POST -H "Host: $H" $P/leviton/mcp | grep -i www-authenticate
curl -s -H "Host: $H" $P/.well-known/oauth-protected-resource/leviton/mcp
curl -s -H "Host: $H" $P/.well-known/oauth-authorization-server/leviton
curl -s -H "Host: $H" $P/.well-known/oauth-authorization-server    # the other server's
curl -si -X POST -H "Host: $H" $P/leviton/mcp/ | head -1           # 404
```

Then point the tunnel at nginx. This replaces what port 443 forwarded to before:

```sh
tailscale funnel --bg --https=443 8764
```

Seen on 2026-12-20: those five answers; the other server's discovery documents
byte-for-byte identical through nginx and directly; the same status codes both ways
for its endpoints; and, after the tunnel was pointed at nginx, both servers answering
`401` with their own sign-in details through Tailscale's public entry points.

Every public request to both servers now depends on nginx running, and nginx reads
its rules from this checkout: a branch without `deploy/mcp-proxy.nginx.conf` takes
both servers off the internet at the next restart. After editing the file,
`systemctl --user reload mcp-proxy` tests it first and keeps the old rules if it is
broken.

## Tools

Seven tools read (annotated read-only) and seven change things. Device, room, panel
and circuit names must match the lists exactly, case ignored. On a mismatch the
error lists the real names and nothing is substituted.

| Tool | |
|---|---|
| `list_devices` | Every device with its room, kind, kind source, online flag and state: on/off, brightness (dimmable lights that are on), speed (fans, also while off: the speed `turn_on` uses). Optional `room` and `kind` filters. Also returns the room names and any kind override that matches no device. |
| `what_is_on` | Only the devices that are on, in the home or one `room`, and how many devices are offline. |
| `list_panels` | The panels and their circuits by position, and which circuits are metered. Each metered circuit also shows its state (`on`, `remotely_off`, `off_at_panel`, `tripped`, `not_reporting`, `unknown`), its `handle`, its `remote` switch when it can be switched remotely, `trip_cause` when tripped, and `can_switch` (`off`, `on` or `null`) with `cannot_switch_reason` when it cannot be switched now. A `state_note` explains the states. |
| `usage` | kWh and cost for the whole home, one `panel` or one metered `circuit`, in a `view`: `day` (today by hour, up to now), `7_days`, `30_days` (the days before today), `12_months` (up to 12 months by month, ending with this month; whether that is the calendar year or the 12 months ending this month is not confirmed yet). Cost uses the rate saved in the My Leviton app; without one there are no cost figures. The result says what it covers at the top level: `covers` (`whole_home`, `panel` or `circuit`), and `panel` and `circuit` names when they apply. |
| `current_draw` | Watts now for the whole home (from the measurement where the supply enters the main panel) and each metered circuit, highest first; or one panel or circuit. Only as recent as each panel's last reported change. A two-pole circuit also shows each leg, and its total is marked unconfirmed. A circuit with no reported draw has no figure. |
| `turn_on`, `turn_off` | Turn a target on or off. A fan comes on at its last speed. Turning on an open-flame appliance returns a flame warning. |
| `set_brightness` | Set a `brightness` from 1 to 100 on a dimmable light or the lights of a target. A value outside a light's own range is set to the nearest allowed value, and the result says what was set. A light that is off is turned on. Lights that cannot dim are skipped (refused when named). |
| `set_speed` | Set a fan, or the fans of a target, to `low`, `medium`, `high` or `max`. A fan that is off is turned on at that speed. |
| `set_device_kind` | Set a device's kind override, or remove it with `no_override` (see [Kinds](#kinds)). |
| `switch_off_circuit` | Switch off one metered `circuit`, by name (with its `panel` when two panels share the name). Returns a switch-off warning whenever the request was sent. Annotated destructive. Run live once, on one circuit (live check LC1). |
| `switch_on_circuit` | Switch on one metered `circuit` that is remotely off. A circuit off at its handle or tripped is not sent anything: it has to be switched on or reset at the panel. Annotated destructive. Run live once, on one circuit (live check LC1). |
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

## Circuit switching

> **Run live on one circuit only.** The two requests below were confirmed once, by
> hand, in a live test the owner supervised on 2026-12-14, on one two-pole circuit
> drawing nothing (`research/API.md`, "Circuit switching"). On 2026-12-20 the server's
> own circuit tools passed live check LC1 on that same circuit, with the owner
> watching the panel: one switch-off and one switch-on, each `reported` after about
> 2 seconds of watching, and a second switch-off that sent nothing (`already_off`).
> Every other kind of circuit and every other outcome have run against made-up data
> and a fake panel only. The live checks still needed are listed under
> [Live checks](#live-checks).

`switch_off_circuit` and `switch_on_circuit` act on exactly one metered circuit, named
exactly (case ignored), with the panel named too when two panels have a circuit of
that name. There is no kind, room, panel-wide or home-wide target, and no tool takes a
list.

**The switch-off warning.** Every switch-off whose request was handed to the network
carries `switch_off_warning`, naming the circuit and its panel, whatever the outcome:

- Power to everything on that circuit was cut (`reported`), or may have been (any
  other outcome). The server cannot know what a circuit feeds.
- A circuit switched off this way **still looks on at its handle** in the panel: the
  handle does not move, only an indicator on the circuit shows it is off (seen in both
  live tests). It must not be treated as safe to work on.

The tool description and the server instructions add that switching off the circuit
that feeds the machine this server runs on, the home's internet connection or the
panel's own link to the cloud would cut the server off, so it could not switch the
circuit back on. This is a warning for the assistant to raise, not a refusal: the
server does not know what a circuit feeds and refuses nothing for that reason. A
`not_sent` result carries no warning, because nothing was cut.

**Which circuits.** Checked in this order after the name is found:

| Circuit | Result |
|---|---|
| Not metered | Error `NOT_METERED`, nothing sent. |
| Metered, but the panel does not offer it for remote switching | Error `UNSUPPORTED`, nothing sent. |
| Its panel is offline | `not_sent`, `panel_offline` (never tested). |
| Marked locked | `not_sent`, `locked` (what the mark means is not known). |
| Tripped, or off at its handle | `not_sent`, `tripped` or `off_at_panel`: a remote request cannot move a handle, so it has to be reset or switched on at the panel by a person. |
| The panel is not in contact with it, or its handle state is not understood | `not_sent`, `not_reporting` or `state_unknown`. |
| Its remote switch is still changing, reports a fault, or is not reported | `not_sent`, `remote_switch_busy`, `remote_switch_fault` or `remote_state_unknown`. |
| Already in the asked state | `not_sent`, `already_off` or `already_on`. |
| Handle on, remote switch on (switch-off) or off (switch-on) | One request is sent. |

Only the last row sends, and it is the case seen in the live tests. A single-pole
circuit, or one drawing power (or with no draw reading) for a switch-off, is switched
when asked and flagged `untested` with an `untested_note`.

**States.** `list_panels` and every circuit result describe a metered circuit as
`on`, `remotely_off` (switched off remotely; still looks on at its handle),
`off_at_panel` (its handle is off), `tripped` (with `trip_cause`: `overload`,
`short_circuit`, `ground_fault` or `other`), `not_reporting` or `unknown`, as the
panel last reported it to the cloud. A circuit carries power only when its handle and
its remote switch are both on.

**Each call, in order.** Check the arguments (no network); take the command lock
(shared with the device commands, so one command of either sort runs at a time);
check the cap (shared too); read the panels fresh; find the circuit; apply the checks
above. When it sends: get the token as its own step (10 s at most), run the client's
own check on the request, count the command, and hand exactly one request to the
network (10 s at most): `PATCH /ResidentialBreakers/<id>` with `{"remoteTrip": true}`
to switch off or `{"remoteOn": true}` to switch on. It is never sent twice: not after
a timeout, a server error, a 401 or a lost answer.

**The watch.** The answer to the request still shows the old state; the circuit's
record changes only when the panel reports back (about 1.5 to 2 seconds in the live
tests). So after a 200, after no answer, or after any status but a 4xx, the server
reads the circuit's own panel list (the same confirmed read `list_panels` uses) 1 s
after the answer and then 1 s after each read ends, for at most 25 s in all, each read
limited to 5 s. It stops as soon as the panel reports the requested state, or another
one (a failed, error or over-voltage remote switch, or a handle that is off, tripped or
not reporting). A read that times out, meets a passing server error, cannot be read,
or does not list the circuit is skipped, and the watch goes on. The watch ends at once
when a read meets any of these (after a 200, the outcome is then `accepted`,
`watch_failed`):

- a rate limit (on the read or on a sign-in);
- a rejected sign-in: the password, or a fresh token rejected straight after signing in;
- a request for a two-factor code;
- a locked account;
- an unexpected error.

That is at most about 25 reads per call; they are not counted by the cap, and they log
nothing but the existing status lines.

**Outcomes.**

| Outcome | |
|---|---|
| `reported` | The panel reported the requested state during the watch (see `after`). With a reason (`no_answer_from_cloud`, `cloud_error`, `answer_not_understood`) when the cloud did not answer the request properly but the panel then reported it. |
| `accepted` | The cloud answered 200, but `not_reported` (the panel had not reported the new state when the watch ended), `reported_other` (the panel reported another state) or `watch_failed` (the circuit could not be read afterwards). |
| `unknown` | The request got no answer, a server error, or a status this server does not understand, and the panel did not report the requested state. Still watched: `after` shows what was seen. |
| `failed` | The cloud refused the request: `cloud_refused` (with the status), `rate_limited`, `sign_in_rejected`. Not watched. |
| `not_sent` | Nothing was handed to the network: a state reason above, or `sign_in_failed`, `could_not_connect`, `not_sendable`. |

Each result also has `circuit` (name, panel, position, poles), `before` (the state
from the fresh read), `after` and `watched_seconds` when there was a watch, a `note`
telling the assistant how to word the outcome, and the `state_note`. An error always
means nothing was sent. Circuit switches are not written to the command journal or the
history, and nothing about them uses the live connection.

## History and occupancy

> **Run against the real service on 2026-12-13 and 2026-12-14.** The recorder ran for
> about 21 hours on one connection and recorded 119 real changes live on 16 devices,
> none twice, and no hourly read found a change the live connection had missed. A
> reconnect after a silence, a renewed token and a clean stop each ran once. Not yet
> seen live:
> a command from the brand's own app, the later reconnect backoff steps, and a change
> found in an hourly read. The live checks still to do are listed under
> [Live checks](#live-checks).

**What is recorded.** A *change* is one moment a device's state became different: on,
off, a new brightness, a new speed, or its room becoming occupied or empty (for the
devices that report occupancy). Signal strength, online and offline, and the cloud's
change reasons are not recorded. Repeats and housekeeping messages record nothing.

**Where a change came from.** Each change has a `source`, and `via` when it was seen
live:

| `source` | `via` | |
|---|---|---|
| `this_server` | `cloud_client` | This server (any of its processes, stdio included) asked the cloud for it moments before (a command request sent at most 10 s before, showing the requested value). It is what the cloud recorded, not proof the device acted. Seen live for two changes sent through this server's tools. |
| `elsewhere` | `cloud_client` | Another cloud client asked the cloud for it: the brand's app or another service. Not yet seen live. |
| `elsewhere` | `no_cloud_client` | Reported without a cloud client. Changes made at the device were recorded this way live, and so were two lights that came on seconds apart at a round time, which looked like a schedule: a schedule cannot be told apart from a change made at the device. |
| `unknown` | | Not seen live: found when the connection was made again (`found: at_reconnect`, seen live after a reconnect) or in the hourly read (`found: in_read`), with `between` instead of a time. |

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
has been monitoring without a gap since. In about 21 hours of live recording,
occupancy arrived together with an on or off change every time (36 of 36) and never
alone, so a room becoming occupied while its light is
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
  reaches the network. Two requests change anything. A PATCH of one device
  (`/IotSwitches/<number>`, no query) with exactly one of `{"power": "ON"}`,
  `{"power": "OFF"}` or `{"brightness": n}` with n a whole number from 1 to 100. And a
  PATCH of one circuit (`/ResidentialBreakers/<letters and digits>`, no query) with
  exactly `{"remoteTrip": true}` or `{"remoteOn": true}`: one field, its value the
  boolean true itself (`false`, `1`, `"true"`, two fields or any other field are
  refused). Each body is accepted only on its own path. Nothing can reach a panel's
  hub, a current transformer or the older hub's records, and panels are never put
  into live mode. No PUT, no DELETE, no POST but the login, and no direct read of one
  circuit.
- A circuit command sends at most one request, never resent, and only for the case
  seen in the live test (handle on, remote switch in the opposite state). It then reads
  its circuit's own panel list at most about 25 times in 25 seconds. Circuit commands
  share the lock and the cap with device commands, and never use the live connection.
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
  than leaving a window open without proof. Against the real service, the silence
  limit, a reconnect after the first backoff step (5 s) and a renewed token have each
  run once; the later backoff steps have not.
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
  line adds how many devices had each outcome, never names. A circuit command's
  outcome line adds only the outcome and reason words, for example
  `Tool switch_on_circuit: ok (not_sent, off_at_panel)`.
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

The fake cloud also holds invented circuits with the remote fields, and accepts only
the two circuit PATCHes, to a circuit the brand's app would offer the control for,
once between fresh reads of the home's panels; anything else is recorded as a problem.
Per circuit, a test scripts the PATCH's answer (any status, a lost answer, a hang, a
connection that cannot be made, an answer after applying it) and the panel's report
(`PanelReport`: after n reads of its list, never, pending first, another remote or
handle value, an unrecognised value, or the circuit missing from the list). Watch
timings are passed in when the brand is built and shortened in tests.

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
- The home was quiet during that first half hour, so no change was recorded in it.

**The always-on connection, 2026-12-13 and 2026-12-14** ([issue #8](../../issues/8)),
with the recorder left running:

- It ran for about 21 hours on one connection with no reconnect, sign-in, warning or
  error, and recorded 119 changes live on 16 devices: on, off, brightness, speed,
  occupied and empty.
- No change was recorded twice, and no device showed two "on" or two "off" changes in
  a row. None of the hourly home reads found a change the live connection had missed,
  and a fresh read of the cloud matched the recorder's view of every device.
- Changes made at the device were recorded `elsewhere` with no cloud client. Two
  changes sent through the server's own tools while the recorder listened were
  recorded `this_server` with a cloud client.
- Occupancy arrived together with an on or off change every time (36 of 36), never
  alone.
- Two lights that came on at a round time, seconds apart, looked like a schedule and
  were recorded like any change made at the device: a schedule cannot be told apart
  from a change made at the device.
- Devices also send messages carrying an energy-consumption figure on the live
  connection. They are not changes, and the recorder ignores them.
- A reconnect: the recorder process was frozen for about four minutes and resumed, and
  a light was switched on meanwhile. On resume the silence limit fired and the
  monitoring window ended at the time of the last message before the freeze. The
  recorder reconnected after the first backoff step (5 s), the home read met two
  passing HTTP 502 answers and each was retried once, a new window started, and the
  change made during the freeze was recorded as found at the reconnect, with a
  `between` interval and source `unknown`.
- A renewed token: with the sign-in secrets set up, the recorder was restarted with its
  cached token edited to come due a few minutes later. Within a minute of it coming
  due, the token check signed in (one login request), the cache was rewritten, the
  window ended with reason `token_renewed` at the last message, and the recorder
  reconnected at once with the new token.
- A clean stop on SIGTERM ended the window with reason `server_stopped`. A machine
  restart later stopped the recorder cleanly; when it was started again, it recorded
  the changes it had missed with a `between` interval spanning the gap.

**The recorder's systemd unit, 2026-12-20.** A recorder started by hand was stopped
with SIGTERM and ended its window cleanly. Then
[`deploy/leviton-mcp-recorder.service`](deploy/leviton-mcp-recorder.service) was
installed with the commands in its header and started first time: the service became
active, the recorder took the lock, the live connection was ready with every device
subscribed about a second later, and a monitoring window started. There was one
recorder process and no warning.

**Still to do for step 3** ([issue #8](../../issues/8)). Each check is read-only for
the server; those marked *owner* need someone in the home:

- L1: done: about 21 hours on one connection (above).
- L2 (owner): does a change from the brand's app carry the cloud client marker? Not
  yet seen. A change that looked like a schedule did not carry it (above).
- L3 (owner): is the marker's value the same for this server's commands and the
  brand's app on the same account, so that the two can be told apart only by timing?
- L4: partly done: a renewal ran live and the recorder reconnected at once on the new
  token (above). Whether a connection left open keeps delivering after a renewal was
  not checked.
- L5: the change reason values against known causes (not interpreted in code).
- L6: done: occupancy arrived with an on or off change 36 times out of 36, never alone.
- L7: does the cloud's occupancy record follow the pushed value within seconds?
- L8: done: changes made at the device were recorded `elsewhere`/`no_cloud_client`.
- L9: do "not ready", "challenge" or "deleted" ever arrive on a long-lived connection?
- L10: one day of recording in HTTP mode: windows, reconnect reasons, reconciliation
  findings, file sizes.
- L11: the later backoff steps (30 s and after), which have run against a fake
  connection only.
- L12: what `history` says from another process while the recorder's status is stale.
- L13: the recorder's unit restarting after a failure, and starting at boot.

**Circuit switching** ([issue #9](../../issues/9); follow-ups in
[issue #10](../../issues/10)). Each circuit command in a check needs the owner to name
the circuit and the time; results go in `research/API.md` without home data:

- LC1: done on 2026-12-20, with the owner watching the panel, in one run of the
  research script's circuit mode (`research/tools/server_live.py --circuit <name>`,
  usage at the top of the file) on the circuit tested on 2026-12-14: two-pole, on and
  drawing nothing. A dry run first sent nothing, as designed. In the real run,
  `switch_off_circuit` sent one request and returned `reported` after watching for
  about 2 seconds, with the circuit remotely off and its handle on; `list_panels`
  showed it `remotely_off`; a second `switch_off_circuit` sent nothing (`not_sent`,
  `already_off`) and repeated the note that the handle still shows on;
  `switch_on_circuit` sent one request and returned `reported` after about 2 seconds,
  with the circuit on; `list_panels` showed it `on`. The circuit was off for about
  4 seconds. The run log held exactly two requests, with the two confirmed bodies and
  status 200, and no refused request. The script's final 30-second re-read ended "as
  it started (on)". The owner saw the circuit's indicator show off and then on again,
  and the handle did not move.
- LC2: a single-pole circuit, off and on.
- LC3: a circuit drawing power, off and on: does the panel report the same way and as
  fast, and what does the stored draw show afterwards?
- LC4 (owner acts at the panel): a circuit switched off by hand: does the record show
  the handle off, and what remote state?
- LC5 (owner acts): after a remote off, the handle moved off and back on by hand: does
  the circuit come back on, and what does the remote state show?
- LC6 (owner acts, optional): a tripped circuit: what the record shows, and whether
  "software trip" ever appears.
- LC7: what the locked mark means, and whether the cloud accepts a request then.
- LC8: what the record shows while a panel is offline, and whether the cloud accepts a
  request then.
- LC9: when the pending, failed, error, over-voltage, unknown and not-reporting values
  appear in practice.
- LC10: how long the panel takes to report across LC1 to LC3, and whether 25 s is
  right. LC1: about 2 seconds each way.
- LC11: whether a read about once a second for 25 s ever draws a rate limit.
- LC12: the circuit request with an invalid token: 401, and nothing changes.
- LC13 (only if the owner wants it): whether the cloud refuses a request outside the
  app's conditions.
- LC14: whether the second pole's handle field is ever filled in.

**Still to do** (needs the owner; not needed before the current commands are used):
how current the online flag is when a device loses power and comes back (the offline
refusal relies on it). What the cloud records for a change made at the device is now
settled (step 3 above).

What the devices physically do with a brightness sent while off, or with a value at
the end of the range, needs someone watching; it is not required here.

## API notes

[`research/API.md`](research/API.md) records what is known about the My Leviton
cloud, with ✅ on what was confirmed against a real account.
[`research/endpoints.md`](research/endpoints.md) lists every endpoint the web app
knows.
