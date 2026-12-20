# Live checks

What has been checked against the real My Leviton service and one real home, and what
remains. This is the project's test log: the README says what the server does, this
file says how much of it has been seen working outside the unit tests. Results that
describe the API itself are in [`research/API.md`](../research/API.md). Nothing here
names a device, a room, a circuit or a reading from the home.

The device-command checks come from the spec in
[issue #5](../../../issues/5).

**Settled on 2026-12-12** (one dimmable light and one fan):

- The device's own message arrives only when its signal-strength reading changes, so
  it cannot show that a command was applied. This led to
  [ADR 0004](adr/0004-report-cloud-acceptance-without-waiting.md).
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

**The always-on connection, first run on 2026-12-13** ([issue #7](../../../issues/7)):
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

**The always-on connection, 2026-12-13 and 2026-12-14** ([issue #8](../../../issues/8)),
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
[`deploy/leviton-mcp-recorder.service`](../deploy/leviton-mcp-recorder.service) was
installed with the commands in its header and started first time: the service became
active, the recorder took the lock, the live connection was ready with every device
subscribed about a second later, and a monitoring window started. There was one
recorder process and no warning.

**HTTP mode with real clients, 2026-12-20.** The set-up steps in the README were run
in the shared-name layout (nginx in front of two servers on one host name; its rules
were then in this repository's `deploy/`, and the README now gives the same rules as an
example), with the checks listed in the README under "Sharing one host name".

- Seen through nginx: the five answers of those checks; the other server's discovery
  documents byte-for-byte identical through nginx and directly; the same status codes
  both ways for its endpoints. After the tunnel was pointed at nginx, both servers
  answered `401` with their own sign-in details through Tailscale's public entry
  points.
- Before the slash rule was added, the server answered `/leviton/mcp/` with a redirect
  that had lost the prefix.
- A tunnel port of its own (8443) was tried first: it answered from the public
  internet, Grok Bot signed in there and called `list_panels`, and Claude never
  contacted it. It was turned off again (`tailscale funnel --https=8443 off`).
- After the move behind nginx, Claude signed in at the shared-name address: the log
  showed both discovery documents read, the GitHub sign-in and approval in a browser,
  a token issued, and its requests accepted. Grok Bot signed in there too and its
  requests were accepted.
- Not run: the layout for a server alone on its host name
  (`tailscale funnel --bg 8766`). No tool had been called at the shared-name address,
  and no command had been sent over HTTP, when this was written.

**Still to do for step 3** ([issue #8](../../../issues/8)). Each check is read-only for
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

**Circuit switching** ([issue #9](../../../issues/9); follow-ups in
[issue #10](../../../issues/10)). Each circuit command in a check needs the owner to name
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
