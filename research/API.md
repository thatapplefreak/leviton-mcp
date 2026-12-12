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
- `{"identify": 3}` blinks the device (untested)

✅ The response is HTTP 200 with the whole updated switch object, returned in about 0.1 s. That is the cloud accepting the
command; the device's own confirmation arrives about a second later as a websocket notification (see below), and
`lastUpdated` moves again when it does.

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

Remote trip / remote on appear to be `PATCH /ResidentialBreakers/{id}` with `remoteTrip` / `remoteOn`. This comes from the app's
code only: the request has never been sent, so its format is unverified. Whether the server offers it is the owner's decision.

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
- Subscribe: `{"type":"subscribe","subscription":{"modelName":"IotSwitch","modelId":123}}` (`unsubscribe` likewise).
  Model names: `IotSwitch`, `IotWhem`, `ResidentialBreaker`, `IotCt`. No acknowledgement is sent.
- Server sends `{"type":"keepalive"}` periodically.
- ✅ Updates: `{"type":"notification","notification":{"event":"saved","modelName","modelId","data":{…}}}`
  (`event` can also be `deleted` per the app's code).
- ✅ One command produces two notifications for the switch:
  1. immediately, the cloud's echo: `data` has the changed field (`power` or `brightness`), `client_id`, `lastUpdated`, `prevLastUpdated`
  2. about 1 s later, the device's report: `data` has `rssi`, sometimes `chgReason`, a newer `lastUpdated`, and no `power`/`brightness`.
     It is not sent every time (missing for about a third of commands in testing), so it cannot be used as a delivery receipt.
- Every notification's `data` also repeats housekeeping fields (`timeZoneName`, `dstStart`, `dstEnd`, `lat`, `long`,
  `canSetLevel`, …), so only treat `power`, `brightness`, `connected`, `motionOccupied` and similar as real changes.

## Still open (each needs a write, so needs the owner's go-ahead)

- What a fan or dimmer physically does when given an out-of-range or in-between `brightness`.
- What a notification looks like when someone presses the physical switch (expected: `power` plus a `chgReason`).
- Live power: how quickly and at what threshold the hub reports a change at `bandwidth: 0`, and what live mode adds.
- Two-factor login flow.
