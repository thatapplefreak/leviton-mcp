# My Leviton cloud API — reverse-engineering notes

Source: static analysis of the web app at `https://myapp.leviton.com` (Angular/Ionic, 1,164 JS chunks,
downloaded 2026-12-11), then read-only calls against a real account on the same day.
Items marked ✅ were confirmed live; everything else comes from the app's code only.

The full endpoint list (1,225 endpoints, 36 models) is in [endpoints.md](endpoints.md).
Raw responses from the probe are in `samples/` (git-ignored; they contain real home data).

## Basics

- ✅ Base URL: `https://my.leviton.com/api` (LoopBack 3 style REST). Dev/QA: `mydev.leviton.com`, `myqa.leviton.com`.
- ✅ Online check: `GET https://my.leviton.com/apiversion` → `1.71.0`, no auth.
- ✅ Auth header: `Authorization: <token id>` (the raw token, no `Bearer`). An invalid token answers HTTP 401 with
  `{"error": {…, "code": "AUTHORIZATION_REQUIRED"}}` (checked 2026-12-11).
- LoopBack `filter` and `where` are sent by the app as **headers** `Filter:` and `Where:` (JSON strings), not query parameters.
- ✅ Exception: `/Residences/getAllEnergyConsumptionFor*` take the token as `?access_token=`.
- ✅ Errors: `{"error": {"statusCode", "name", "message", "code"}}`, e.g. `LoginFailureError`, `AUTHORIZATION_REQUIRED`.

## Login

✅ `POST /Person/login?include=user` with `{"email", "password"}` (plus `"code"` for two-factor).

✅ Response: `{id, userId, ttl, created, user}`. `id` is the token; `userId` is a UUID. `ttl` was 5,184,000 s (60 days).
The test account had no two-factor, so the code path is unverified.

Error statuses used by the app: 400 two-factor required, ✅ 401 login failed, 403 account locked,
406 two-factor required (code sent), 408 two-factor error, 429 rate limited.

Also: `POST /Person/logout`, `POST /Person/loginWithCode`.

## Finding devices (all ✅)

1. `GET /Person/{userId}/residentialPermissions` → each has `residentialAccountId`
2. `GET /ResidentialAccounts/{accountId}/residences` → residences. Useful fields: `id, name, timezone {id, name},
   energyCost ($/kWh), billingDay`
3. Per residence:
   - `GET /Residences/{id}/iotSwitches` — Decora Smart switches, dimmers, fan controllers (126 fields each)
   - `GET /Residences/{id}/residentialRooms` — `id, name`; switches point at rooms with `residentialRoomId`
   - `GET /Residences/{id}/iotWhems` — LWHEM hubs (second-generation panel hub)
   - `GET /Residences/{id}/residentialBreakerPanels` — LDATA hubs (first generation; empty on the test account)
4. Per LWHEM: `GET /IotWhems/{whemId}/residentialBreakers` and `GET /IotWhems/{whemId}/iotCts`
   (LDATA: `GET /ResidentialBreakerPanels/{panelId}/residentialBreakers`, unverified)

## Switches (`IotSwitch`)

Control: `PATCH /IotSwitches/{id}` with a partial body.

- ✅ `{"power": "ON" | "OFF"}`
- ✅ `{"brightness": n}` (tested on a D26HD dimmer; a value above the dimmer's `maxLevel` was accepted)
- ✅ Fan controller (D24SF): `power` turns it on at the stored speed; `brightness` 25, 50, 75 and 100 set the speed.
- ⚠️ ✅ The cloud does **not** validate or clamp `brightness`. A fan accepted 60 (between speeds) and 10 (below its
  `minLevel` of 25) and stored them verbatim. A client must snap fan speeds to 25/50/75/100 and keep dimmers within
  `minLevel`..`maxLevel` itself. What the hardware does with an odd value was not observed.
- ✅ (2026-12-12, one D26HD dimmer and one D24SF fan) **A `brightness` request to a switch that is off turns it on in
  the cloud**: the PATCH reply and the cloud's echo carry `power: "ON"` with the new `brightness`, and the record reads on
  at the new value. A dimmer and a fan both did this. So "set a brightness or speed, then turn on" needs only the first
  request; the second is a same-state request. Nothing in the data showed the switch on at its old brightness first.
  Corollary: a client cannot store a new brightness on a switch that is off without turning it on.
- ✅ `brightness` at a dimmer's `minLevel` and at its `maxLevel` was accepted and stored, and the device reported back
  after each. What the light looked like was not observed (no one watched).
- ✅ A request matching the current state (`ON` to a switch already on, `OFF` to one off, the same `brightness`) answers
  200 and is echoed; `lastUpdated` moves; `prevLastUpdated` does not. No device report followed (0 of 6).
- ✅ (2026-12-12, the server's own command tools on the same dimmer and fan, nine commands, all reported `accepted`)
  A brightness or speed sent to a switch that was off went as exactly one PATCH; its reply carried `power: "ON"`, so
  no power-on request followed. A brightness below the dimmer's `minLevel` was sent as the nearest allowed value, with
  a note saying so. An `ON` to a switch already on was sent, answered 200 and reported with `same_state` true. The
  `power` and `brightness` in every PATCH reply matched a `GET` of the switch made after the call. Each call took
  about 0.25 to 0.33 s; there were no errors and no retries, and no websocket was opened.
- ✅ (2026-12-12, restoring the fan afterwards) A `GET` straight after a `brightness` PATCH once showed a `brightness`
  other than the one just sent; a second restore pass set it. The cause was not established (possibly the record
  lagging), so a single read after a PATCH may not always show the value just stored.
- ✅ A PATCH with an invalid token answers HTTP 401 with JSON `{"error": {"statusCode": 401, "name": "Error",
  "message": "Authorization Required", "code": "AUTHORIZATION_REQUIRED"}}`. The switch's record did not change at all
  (`lastUpdated` included) and no notification was sent.
- ✅ No rate limit was hit: 10 brightness PATCHes to one switch, each preceded by a GET of that switch (20 requests),
  in about 4 s all answered 200 (2026-12-12). Higher rates were not tried.
- ✅ The cloud has passing failures: for a minute or two on 2026-12-12, `GET /IotSwitches/{id}` sometimes answered 502
  with an HTML body, one PATCH took 2.7 s, and one websocket sent "not ready" but no "ready" within 5 s. Retried GETs
  worked a few seconds later.
- `{"identify": 3}` blinks the device (untested)

✅ The response is HTTP 200 with the whole updated switch object, usually in 0.1 to 0.4 s. That is the cloud accepting
the command. The device's report, when it comes, arrives about 1.2 to 2.7 s after the request as a websocket
notification (see below), and `lastUpdated` moves again when it does. `lastUpdated` in the REST record is whole seconds.

✅ Read fields: `id, name, model, serial, mac, localIP, connected, power ("ON"/"OFF"), brightness, minLevel, maxLevel,
canSetLevel, customType, residentialRoomId, residenceId, rssi, version, lastUpdated`.

✅ Models seen:

| Model | What it is | `canSetLevel` | Notes |
|---|---|---|---|
| D215S | 15 A switch | false | `brightness` is present but meaningless |
| D26HD | 600 W dimmer | true | |
| D23LP | plug-in dimmer | true | |
| D2MSD | motion-sensing dimmer | true | `motionOccupied` true/false, plus `motionMode`, `motionTimeout`, … |
| D24SF | 4-speed fan controller | true | `minLevel` 25, `maxLevel` 100; `brightness` is the speed (25/50/75/100 expected) |

`customType` is the icon the owner picked (`ceiling-fan`, `exhaust-fan`, `fireplace`, `recessed`, `vanity`, …) and is a
good hint for what a plain switch actually controls.

## Panels: LWHEM hubs, breakers and current transformers

✅ `IotWhem`: `id` (e.g. `1000_xxxx_xxxx`), `name, model ("LWHEM"), connected, localIP, bandwidth, rmsVoltageA/B, frequencyA/B,
breakerCount, panelSize, panelRating, residentialRoomId, version, lastUpdated`.

✅ `ResidentialBreaker` (119 fields): `id, name, model, position, poles, currentRating, currentState ("ManualON", …),
operationalState, power (W), rmsCurrent (A), rmsVoltage, energyConsumption / energyConsumption2 (kWh counters per pole),
canRemoteOn, remoteTrip, remoteOn, remoteState, iotWhemId, lastUpdated`.

- ✅ Ordinary (non-smart) breakers also appear, as placeholders with model `NONE-1` / `NONE-2` and no readings.
  Only smart breakers (`LB115-DST`, `LB120-DST`, `LB230-GST`, `LB250-GST`, …) carry data.

✅ `IotCt` (clamp-on current transformers, three channels per hub): `id, channel, usageType ("GRID_POWER", "SUB_PANEL",
"NOT_USED"), activePower / activePower2 (W per leg), rmsCurrent / rmsCurrent2, energyConsumption / energyConsumption2, iotWhemId`.
The `GRID_POWER` CT is the whole-home measurement.

### Live readings are stale by default

✅ The `lastUpdated` field on breakers and CTs was weeks old while the hub was `connected` and hourly history was current.
That field is simply not maintained; the readings themselves are kept current (see below).

What the app does (from its code): while a panel screen is open it sends `PATCH /IotWhems/{id}` `{"bandwidth": 1}`
immediately and again every 50 s, and `{"bandwidth": 0}` when the screen closes. Only 0 and 1 are ever sent.

What happened when this was reproduced on two LWHEM hubs (firmware 2.1.0 and 2.1.2):

- ✅ The PATCH returns 200, and the websocket echoes `{"bandwidth": 1}` (with `client_id`).
- ✅ Within a few seconds the hub's REST record reads `bandwidth: 2` and its `lastUpdated` moves; it moves again after
  each re-send. So 2 means "live mode active". No websocket notification is sent for that change.
- ✅ `PATCH {"bandwidth": 0}` restores it; the record then reads 0.
- ✅ A before/after diff of the hub, all its breakers and all its CTs showed that live mode changed nothing except the
  readings themselves and the hub's `lastUpdated`.

✅ **Live mode reports changes, not a steady stream.** Nothing is sent while loads are steady (a breaker at a constant
load of a couple of hundred watts produced no messages in 5 minutes; a quiet subpanel produced none at all). When a load changes, readings arrive
within seconds:

```
ResidentialBreaker  data: {"power": 600, "rmsCurrent": 5.9}                      # then a lower, settled value five seconds later
IotCt               data: {"power": 950.25, "activePower": 950.25, "rmsCurrent": 8.1, "serial": "<whem id>"}
IotWhem             data: {"IotCt": [{"id": <ct id>, "power": …, "activePower": …, "rmsCurrent": …, "serial": …}]}
```

- The CT reading is sent twice: on the `IotCt` subscription and nested in an `IotWhem` notification under the key `IotCt`.
- Only the leg that changed is sent (`power`/`activePower`/`rmsCurrent` for leg 1; leg 2 presumably `…2`).
  Whole-home watts = `activePower + activePower2` of the `GRID_POWER` CT.
- ✅ Each report is also written to the REST record (`power`, `rmsCurrent`, `activePower`), but **`lastUpdated` is not
  touched**, so that field says nothing about how fresh a reading is.
- ✅ **Stored readings also refresh at `bandwidth: 0`.** With live mode off on both hubs, a breaker's stored `power` went
  several hundred watts to a few watts when its load stopped, the grid CT followed 30 s later, and a steady load drifted by a few watts twenty
  minutes after that. (An earlier 150 s poll saw no change only because no load changed in that time.) So a plain
  `GET` of the breakers and CTs gives approximately current watts without any write. How large a change must be, and
  how long the hub takes to report it at `bandwidth: 0`, are not measured.
- ✅ A later run made the same point again: at `bandwidth: 0` the grid CT's stored reading rose by a few hundred watts while no
  metered circuit changed (so the load was on an unmetered circuit, or a circuit's reading lagged; not determined).
- There is no snapshot when live mode starts, and live mode showed no benefit: six 4-minute live sessions across both hubs
  (steady loads) produced no reports at all, while every observed change that evening arrived at the normal setting.
  What live mode adds is not established. Nothing so far needs it.
- ⚠️ Two-pole circuits (checked 2026-12-11, not settled): on a loaded two-pole smart breaker, leg 1 carried the
  load while leg 2 read zero current and zero `power2`. A 240 V load would draw on both legs, so either the load used
  one leg only or leg 2 is not reported. Breaker `rmsVoltage`/`rmsVoltage2` were null; the hub's `rmsVoltageA/B`
  were present, and leg 1 `power` was below `rmsCurrent` × `rmsVoltageA`. So `power + power2` as a
  two-pole circuit's draw is unconfirmed; the server reports both legs and says so.
- Not verified: how accurate the stored watts are. One leg of the grid CT (`activePower2`) did not change for about an
  hour while the other leg changed several times. A check against the following hour's kWh has not been done.

✅ Remote trip / remote on are `PATCH /ResidentialBreakers/{id}` with `{"remoteTrip": true}` / `{"remoteOn": true}`,
confirmed live on 2026-12-14 and used by the server since: see [Circuit switching](#circuit-switching-supervised-live-test-2026-12-14).

## Energy history (all ✅)

Whole home, with a per-hub, per-breaker and per-CT breakdown in one response. Dates are `YYYY-MM-DD`, `timezone` is an IANA name.

| Call | Parameters | Rows |
|---|---|---|
| `GET /Residences/getAllEnergyConsumptionForDay` | `id, startDay, timezone, access_token` | 24 hourly, local midnight to 23:00 of `startDay` |
| `…ForWeek` | `id, startDay, timezone, access_token` | 7 daily, ending the day before `startDay` |
| `…ForMonth` | `id, billingDayInMonth, timezone, access_token` | 30 daily, ending the day before the date given |
| `…ForYear` | `id, billingDayInEndMonth, timezone, access_token` | 12 monthly, January to December when called in December (⚠️ see below) |

✅ (2026-12-11, all four views) With today's local date as `YYYY-MM-DD` in the date parameter of every view
and the residence's `timezone.id` as `timezone`, each call answered HTTP 200 with the row ranges above. In the
day view, hours that have not started yet are present with zero values. Row `timestamp` is
`YYYY-MM-DD HH:MM:SS.000000000` (local) for hourly, monthly and 30-day rows, and `YYYY-MM-DD` for 7-day rows.
The year view in that run had a January-to-current-month range; whether that is "this calendar year" or
"12 months ending this month" could not be told apart in December. ⚠️ Repeat this check in January or later.
Until then the server describes the range as unconfirmed and drops any month after the current one.

Response shape:

```
{
  "totals": [row, …],                         # whole home
  "<whem id>": {
    "totals": [row, …],
    "residentialBreakers": {"<position>": [row, …]},
    "iotCts": {"<channel>": [row, …]}
  },
  "<switch serial>": {"totals": [row, …]}     # every switch is listed too; all zeros on the test account
}
row = {"x": 1-based index, "timestamp", "energyConsumption", "energyImport", "total" (kWh), "totalCost" ($)}
```

`totalCost` uses the residence's `energyCost`. Breakers are keyed by panel **position**, CTs by **channel**.

✅ `timezone` is the residence's `timezone.id` (an IANA name). A day-view call with that value returned rows
identical, timestamps and values, to a call that passed the whole `timezone` object (as an early probe run did by
mistake), so the cloud falls back to the residence's own zone when the value is not a zone name. Hourly rows start
at local midnight.

✅ An invalid `access_token` on an energy call answers HTTP 401 with a plain-text body (`Unauthorized`), not JSON.
The per-device `energyConsumptionFor*` endpoints were not needed and remain unexplored.

## Live updates (websocket) ✅

- `wss://socket.cloud.leviton.com` (native websocket; worked on the test account). The app uses it only for accounts with
  the `FEATURE_NATIVE_WEBSOCKETS` flag.
- ✅ Otherwise the app uses SockJS at `https://my.leviton.com/socket` (note: not under `/api`). Its raw websocket
  transport, `wss://my.leviton.com/socket/websocket`, speaks the same unframed JSON protocol and behaved identically.
- On open, send `{"token": <the whole login response object>}`.
- Server replies `{"type":"status","status":"not ready","connectionId":…}` then `{"type":"status","status":"ready",…}`.
- ✅ With an invalid token it replies `{"type":"status","status":"not ready",…}` then
  `{"type":"status","status":"unauthorized",…}` and closes the socket (code 1008, reason `Unauthorized: Invalid token`),
  all within about 50 ms. "Ready" is never sent.
- Subscribe: `{"type":"subscribe","subscription":{"modelName":"IotSwitch","modelId":123}}` (`unsubscribe` likewise).
  Model names: `IotSwitch`, `IotWhem`, `ResidentialBreaker`, `IotCt`. No acknowledgement is sent.
- ✅ A subscription takes effect at once: with the PATCH sent 0 to 250 ms after the subscribe message, on a new
  connection each time, the cloud's echo arrived 4 times out of 4. A pause after subscribing is not needed for the
  echo. (None of those 4 commands got a device report either way, so its effect on the report is not measured.)
- Server sends `{"type":"keepalive"}` periodically.
- ✅ On an idle connection, with nothing changing in the home, the cloud sent a message about once a minute, and the
  connection stayed open for at least half an hour (2026-12-13). A later run kept one connection open for about
  21 hours with no reconnect (see [Long-running recording](#long-running-recording-2026-12-13-and-2026-12-14)).
- ✅ Updates: `{"type":"notification","notification":{"event":"saved","modelName","modelId","data":{…}}}`
  (`event` can also be `deleted` per the app's code).
- ✅ One command produces up to two notifications for the switch:
  1. the cloud's echo, usually 0.1 to 0.4 s after the request: `data` has the requested field (`power` or `brightness`;
     both when a brightness request turned the switch on), `client_id`, `id` and `lastUpdated`, plus `prevLastUpdated`
     when `power` changed.
  2. sometimes, about 1.2 to 2.7 s after the request, the device's report: `data` has `rssi` and a newer `lastUpdated`,
     occasionally `chgReason` (only the value 3 was seen), and never `power`, `brightness` or `client_id`.
- ✅ Measured on 2026-12-12 (one dimmer, one fan; 41 commands with a listener, each watched for 6 to 8 s, plus a burst of
  10), with every message captured in full and a before/after diff of the whole REST record:
  - Every echo carried `client_id`; no device report did (97 and 38 messages, counting each listener's copy). Every accepted request was echoed, but
    once the echo came 1.5 s late, after the device's report.
  - The device's report came for 17 of 41 commands (41%): 7 of 23 on the dimmer, 10 of 18 on the fan, 0 of 6
    same-state requests, 0 of 4 sent straight after subscribing, and 0 of the 10 in a burst.
  - **It came exactly when the record's `rssi` changed**: in all 36 commands checked with a REST diff, a report arrived
    if and only if `rssi` before and after differed. One dimmer kept the same `rssi` for six commands in a row and
    sent nothing for any of them. So the report looks like a list of the device's fields that changed, with `power` and
    `brightness` already set by the cloud; when only those changed, nothing is left to send.
  - The REST diff after a command showed only `power`, `brightness`, `lastUpdated`, `prevLastUpdated` and `rssi`
    changing. `lastUpdated` is the echo's time (whole seconds) unless the device reported, then the report's time.
  - **No signal was found that appears for every command the device applied and would not appear for one it did not.**
    Everything that appears every time (the 200, the echo, `lastUpdated`, the stored `power`/`brightness`) is written
    by the cloud when it accepts the request. The one device-side signal, the report, follows `rssi` changes. A
    missing report therefore says nothing about whether the command worked; the physical result was not observed.
- Every notification's `data` also repeats housekeeping fields (`timeZoneName`, `dstStart`, `dstEnd`, `lat`, `long`,
  `canSetLevel`, …), so only treat `power`, `brightness`, `connected`, `motionOccupied` and similar as real changes.

### What changes made at the device look like (passive listen, 2026-12-12)

✅ A read-only listener subscribed to every switch for 15 minutes while the home was in normal use and sent nothing but
the sign-in and subscriptions. Nine notifications arrived from four devices, all `event: "saved"`:

- A change made at the device (a press, a dimming, a motion sensor acting) is pushed with the fields that changed:
  `{"power": …}`, `{"brightness": …}`, or both. A dimming arrived as two messages a second apart.
- **None carried `client_id`.** Every echo of a cloud command seen so far did. So `client_id` separates "sent through the
  cloud API" from "happened at the device".
- Motion-sensing dimmers push `motionOccupied` (`true` / `false`) in the same message as the `power` change it caused:
  occupied with power ON, empty with power OFF. Some also carried `brightness`, `rssi` or `chgReason` (13 was seen with
  motion; 3 was seen earlier after cloud commands).
- As before, each message repeats housekeeping fields (time zone, coordinates, `canSetLevel`, `lastUpdated`), which
  are not changes.

Not established: whether a command from the brand's own app carries `client_id` (expected, unverified), and what the
`chgReason` values mean. What looked like a schedule arrived without `client_id`, and `motionOccupied` was never seen
without a `power` change in about 21 hours (see below).

### Long-running recording (2026-12-13 and 2026-12-14)

✅ The server's recorder ran against the real account, subscribed to every switch, and its results were checked against
reads of the cloud:

- ✅ About 21 hours on one connection with no reconnect, sign-in, warning or error. 119 changes were recorded live on
  16 devices: on, off, brightness, speed, occupied and empty. No change was recorded twice, no device showed two "on" or
  two "off" changes in a row, none of the hourly reads of the home found a change the live connection had missed, and a
  fresh read of the cloud matched the recorder's view of every device.
- ✅ Changes made at the device arrived without `client_id` and were recorded `elsewhere` (no cloud client). Two
  changes sent through the server's own tools while the recorder listened arrived with `client_id` and were recorded
  `this_server`.
- ✅ `motionOccupied` arrived together with a `power` change every time (36 of 36), never alone.
- ✅ Two lights that came on at a round time, seconds apart, looked like a schedule and arrived like any change made at
  the device, without `client_id`: a schedule cannot be told apart from a press at the device.
- ✅ Switches also send messages on the websocket carrying an energy-consumption figure. They are not changes of state,
  and the recorder ignores them.
- ✅ A reconnect: the recorder process was frozen for about four minutes and resumed, and a light was switched on
  meanwhile. On resume the 90-second silence limit fired, and the monitoring window ended at the time of the last
  message before the freeze. The recorder reconnected after the first backoff step (5 s); the read of the home met two
  passing HTTP 502 answers and each was retried once; a new window started, and the change made during the freeze was
  recorded as found at the reconnect, with a `between` interval and source `unknown`.
- ✅ Token renewal: with the sign-in secrets set up, the recorder was restarted with its cached login edited to come due
  a few minutes later. Within a minute of it coming due, the token check signed in (one login request), the cache was
  rewritten, the window ended with reason `token_renewed` at the last message, and the recorder reconnected at once with
  the new token.
- ✅ A clean stop on SIGTERM ended the window with reason `server_stopped`. A machine restart later stopped the recorder
  cleanly; when it was started again, it recorded the changes it had missed with a `between` interval spanning the gap.

Not yet seen: the later backoff steps; a command from the brand's own app (whether it can be told from this server's by
anything but timing); what `history` says from another process while the recorder's status is stale; the `chgReason`
values.

## Circuit switching (supervised live test, 2026-12-14)

✅ Tested once, with the owner watching the panel, on one remote-capable two-pole smart breaker (`canRemoteOn: true`)
on the newer hub (`IotWhem`), drawing nothing at the time. Each direction is ONE request to the breaker itself, with only
the usual `Authorization` header, and a body holding a single JSON boolean that is always `true`:

- **Off:** `PATCH /ResidentialBreakers/{id}` with `{"remoteTrip": true}`. The reply is 200 with the whole record:
  `remoteTrip` true, `remoteState` still `RemoteON`. About one and a half seconds later the record shows `remoteTrip`
  back to false, and then `remoteState: "RemoteOFF"`. `currentState` stays `ManualON`. The owner confirmed the breaker
  showed off at the panel.
- **On:** `PATCH /ResidentialBreakers/{id}` with `{"remoteOn": true}`. The reply is 200 with `remoteOn` true and
  `remoteState` still `RemoteOFF`. About two seconds later the record shows `remoteOn` false and
  `remoteState: "RemoteON"`. The owner confirmed the breaker showed on again.
- Before and after each direction, the only fields of the record that differ are `remoteState` and `lastUpdated`.
- **Unlike a switch, a circuit gives a real sign that the panel acted.** The reply to the request still shows the old
  `remoteState`; it changes only when the hub reports back. On the websocket (a research listener subscribed to the
  breaker and its hub) the cloud's echo of the request carried `client_id` and the requested field, and the hub's own
  messages that followed carried no `client_id` and held `remoteState` plus the request flag reset to false. The hub's
  messages arrived both for the breaker and nested under the hub as `ResidentialBreaker: [...]`.

✅ What the owner saw at the panel during the test: while the circuit was remotely off, the breaker's handle stayed in
the on position and an indicator on the breaker flashed to show off. So a remote off does not move the handle: it opens
something inside the breaker. That matches the record, where `currentState` stayed `ManualON` (the handle) and only
`remoteState` changed (the remote switch). Two consequences:

- A circuit that is remotely off still looks on at its handle. Remote off must not be treated as making a circuit safe
  to work on (inference; the handle is the only thing a person at the panel can trust).
- The two fields mean different things: `currentState` is the handle and any fault, `remoteState` is the remote switch.
  A circuit carries power only when both say on.

From the web app's code (not exercised):

- The app sends exactly these two bodies and never sends `false` for either field. It gives up on the request after
  10 seconds, then checks `remoteState` every half second for up to about 25 seconds and treats any change as success.
- It offers the control only when: the breaker has `canRemoteOn`; the hub is the newer kind and is online; the user is
  not a guest; `currentState` is `ManualON` (or `NotCommunicating` with `currentStatePrev` `ManualON`); and
  `remoteState` is `RemoteON`, `RemoteOFF` or `UNKNOWN`. It does not look at `locked`, `operationalState`, model or
  firmware.
- `remoteState` values it knows: `RemoteON`, `RemoteOFF`, `RemoteERROR`, `RemoteOVERVOLTAGE`, `RemoteOVERVOLTAGEON`,
  `RemoteOVERVOLTAGEOFF`, `RemotePENDINGON`, `RemotePENDINGOFF`, `RemoteFAILEDON`, `RemoteFAILEDOFF`, `UNKNOWN`.
  `currentState` values include `ManualON`, `ManualOFF`, `SoftwareTrip`, `NotCommunicating`, and fault values such as
  `GFCIFault`, `OverloadTrip` and `ShortCircuitTrip`.
- On the older hub (`ResidentialBreakerPanel`) the app offers only a trip, never a remote on.
- Schedules switch breakers through the hub with a different request. Nothing here uses it.

✅ (2026-12-20, live check LC1) **The server's own circuit tools, end to end**, run once through the research script's
circuit mode with the owner watching the panel, on the same breaker as on 2026-12-14 (two-pole, on, drawing nothing).
A dry run first sent nothing, as designed. In the real run:

- `switch_off_circuit` sent one `{"remoteTrip": true}` and returned `reported` after watching for about 2 s: the
  circuit remotely off, its handle on. `list_panels` then showed it remotely off.
- A second `switch_off_circuit` sent nothing (`not_sent`, already off) and repeated the note that the handle still
  shows on.
- `switch_on_circuit` sent one `{"remoteOn": true}` and returned `reported` after about 2 s, the circuit on.
  `list_panels` then showed it on. The circuit was off for about 4 s.
- The run log held exactly two requests, the two confirmed bodies, each answered 200, and no refused request. The
  script's final 30-second re-read ended "as it started (on)".
- The owner saw the breaker's indicator show off and then on again; the handle did not move.
- Timing: in this run the server's watch saw the hub's report after about 2 s each way, in line with the 1.5 to 2 s
  seen on 2026-12-14 and well inside the 25-second watch.

Not tested: a single-pole breaker; a breaker under load; remote on after an off made by hand or after a fault; a
breaker with `locked` set; a request while the hub is offline; what the pending and failed `remoteState` values look
like in practice; whether the cloud refuses the request when the app's conditions are not met; the request with an
invalid token.

## Still open (each needs a write, so needs the owner's go-ahead)

- What a fan or dimmer physically does when given an out-of-range or in-between `brightness`, and whether a light that
  is off really comes on at the new brightness with no flash (the data cannot show it; someone must watch).
- Whether a command from the brand's own app carries `client_id`, and whether it can be told from this server's by
  anything but timing.
- How quickly `connected` follows a switch going offline and back. Needs a device to take offline.
- Why a read straight after a PATCH once showed a `brightness` other than the one just sent (see Switches).
- Live power: how quickly and at what threshold the hub reports a change at `bandwidth: 0`, and what live mode adds.
- Two-factor login flow.
