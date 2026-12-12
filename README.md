# leviton-mcp

An [MCP](https://modelcontextprotocol.io) server that lets an AI assistant answer
questions about one home through the My Leviton cloud: which lights, fans and
appliances there are and in which room, what is on, how much electricity the home,
a panel or a circuit has used and what it cost, and how much the home is drawing
now. Built on [FastMCP](https://gofastmcp.com), like its sibling `subaru-mcp`.

- **Reads only, for now.** No tool can change a device, a circuit or a panel.
- **Brand-neutral tools.** Tools talk about lights, fans, rooms, panels and
  circuits. All Leviton code sits behind one internal interface.
- **Only confirmed requests.** The server can send only the requests that were
  checked against the real service: one login POST and a fixed list of GETs.
- **Never open to the internet without sign-in.** Over HTTP, one GitHub account
  is allowed and nothing else.

> **Unofficial.** This project is not affiliated with or endorsed by Leviton.
> Leviton publishes no API: everything here was worked out from the My Leviton web
> app, so it can break without notice, and using it may be against the My Leviton
> terms. You use it at your own risk.

## Status

Build step 1 of 4: **reads**. Commands for lights, fans and appliances, the
always-on connection (history and occupancy) and circuit switching come later.

| | |
|---|---|
| Run live | Every read tool, over stdio, against one real account. |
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
  rejects straight after signing in (`AUTH_FAILURE`).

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

All five are reads, annotated read-only. Room, panel and circuit names must match
the lists exactly, case ignored. On a mismatch the error lists the real names and
nothing is substituted.

| Tool | |
|---|---|
| `list_devices` | Every device with its room, kind, kind source, online flag and state: on/off, brightness (dimmers that are on), speed (fans that are on). Optional `room` and `kind` filters. Also returns the room names and any kind override that matches no device. |
| `what_is_on` | Only the devices that are on, in the home or one `room`, and how many devices are offline. |
| `list_panels` | The panels and their circuits by position, and which circuits are metered. |
| `usage` | kWh and cost for the whole home, one `panel` or one metered `circuit`, in a `view`: `day` (today by hour, up to now), `7_days`, `30_days` (the days before today), `12_months` (up to 12 months by month, ending with this month; whether that is the calendar year or the 12 months ending this month is not confirmed yet). Cost uses the rate saved in the My Leviton app; without one there are no cost figures. |
| `current_draw` | Watts now for the whole home (from the measurement where the supply enters the main panel) and each metered circuit, highest first; or one panel or circuit. Only as recent as each panel's last reported change. A two-pole circuit also shows each leg, and its total is marked unconfirmed. A circuit with no reported draw has no figure. |

State is what the cloud last recorded. Circuits that are not metered have no
figures, and the tools say so rather than estimate. Errors look like
`[CODE] message`.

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
`CONFIG_INVALID`. No tool changes this file yet.

## Safety properties

- No PATCH, PUT or DELETE can be sent: the HTTP client refuses any request that is
  not on its confirmed list before it reaches the network. Panels are never put
  into live mode.
- Tool results are built from brand-neutral fields only, and a scrubber drops
  identifier keys (IDs, serials, MAC and IP addresses, addresses, coordinates,
  tokens) at any depth as a backstop.
- The password, email, token (also in energy request URLs) and GitHub client
  secret are scrubbed from every log line and result. The HTTP library's loggers
  are held at WARNING because they log full URLs.
- Library exception text is never forwarded. Clients get a fixed message per code.
- Each tool call and its outcome is logged without arguments.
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
Leviton's HTTP replaced by canned, invented replies. The canned transport records
any request outside the confirmed list, and the test fails at teardown even when the
server turned that request into an error result. Never put a real device,
room, panel or circuit name, an ID, a reading, a login or a token in an issue, a
pull request or a test.

## API notes

[`research/API.md`](research/API.md) records what is known about the My Leviton
cloud, with ✅ on what was confirmed against a real account.
[`research/endpoints.md`](research/endpoints.md) lists every endpoint the web app
knows.
