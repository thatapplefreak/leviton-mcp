"""Read-only probe of the My Leviton cloud API. Sends only login and GET requests.

Credentials come from ~/.config/leviton-mcp/secrets.env, as plain values or 1Password references
(op://vault/item/field, read with the `op` CLI, which must already be signed in to an account that can see the item):
    LEVITON_EMAIL=...
    LEVITON_PASSWORD=...
    LEVITON_CODE=...        (only when a two-factor code was requested)

The token is cached in ~/.local/state/leviton-mcp/token.json so repeat runs do not log in again.
Raw responses are saved under research/samples/ (kept out of git).
"""
import datetime, json, pathlib, subprocess, sys, urllib.error, urllib.parse, urllib.request

BASE = "https://my.leviton.com/api"
SECRETS = pathlib.Path.home() / ".config/leviton-mcp/secrets.env"
TOKEN = pathlib.Path.home() / ".local/state/leviton-mcp/token.json"
SAMPLES = pathlib.Path(__file__).resolve().parent.parent / "samples"


def call(method, path, token=None, body=None, query=None, headers=None):
    url = BASE + path + ("?" + urllib.parse.urlencode(query) if query else "")
    h = {"Accept": "application/json", "User-Agent": "Mozilla/5.0"}
    if token:
        h["Authorization"] = token
    if body is not None:
        h["Content-Type"] = "application/json"
    h.update(headers or {})
    req = urllib.request.Request(url, method=method, headers=h,
                                 data=json.dumps(body).encode() if body is not None else None)
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, raw.decode(errors="replace")[:500]


def read_env(path):
    env = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    return env


def login():
    if TOKEN.exists():
        tok = json.loads(TOKEN.read_text())
        status, _ = call("GET", "/Person/%s" % tok["userId"], tok["id"])
        if status == 200:
            print("using cached token")
            return tok
        print("cached token rejected (HTTP %s), logging in again" % status)
    if not SECRETS.exists():
        sys.exit("missing %s (needs LEVITON_EMAIL and LEVITON_PASSWORD)" % SECRETS)
    env = read_env(SECRETS)
    for k, v in env.items():
        if v.startswith("op://"):  # 1Password reference; needs a signed-in `op`
            r = subprocess.run(["op", "read", v], capture_output=True, text=True)
            if r.returncode != 0:
                sys.exit("could not read %s from 1Password: %s" % (v, r.stderr.strip()))
            env[k] = r.stdout.rstrip("\n")
    body = {"email": env["LEVITON_EMAIL"], "password": env["LEVITON_PASSWORD"]}
    if env.get("LEVITON_CODE"):
        body["code"] = env["LEVITON_CODE"]
    status, data = call("POST", "/Person/login", body=body, query={"include": "user"})
    if status in (400, 406):
        sys.exit("HTTP %s: two-factor code required. Add LEVITON_CODE=<code> to %s and rerun.\n%s"
                 % (status, SECRETS, json.dumps(data)[:300]))
    if status != 200:
        sys.exit("login failed: HTTP %s %s" % (status, json.dumps(data)[:300]))
    TOKEN.parent.mkdir(parents=True, exist_ok=True)
    TOKEN.touch(mode=0o600)
    TOKEN.write_text(json.dumps(data))
    print("logged in; token ttl=%s created=%s" % (data.get("ttl"), data.get("created")))
    return data


def save(name, data):
    SAMPLES.mkdir(exist_ok=True)
    (SAMPLES / (name + ".json")).write_text(json.dumps(data, indent=1, sort_keys=True))


def get(name, path, token, **kw):
    status, data = call("GET", path, token, **kw)
    save(name, {"status": status, "path": path, "data": data})
    n = len(data) if isinstance(data, list) else 1
    print("  %-4s %-70s %s item(s)" % (status, path, n))
    return data if status == 200 else None


def main():
    tok = login()
    t, uid = tok["id"], tok["userId"]
    perms = get("permissions", "/Person/%s/residentialPermissions" % uid, t) or []
    residences = []
    for acct in sorted({p.get("residentialAccountId") for p in perms if p.get("residentialAccountId")}):
        residences += get("residences_%s" % acct, "/ResidentialAccounts/%s/residences" % acct, t) or []
    for r in residences:
        rid = r["id"]
        print("residence %s: %s" % (rid, r.get("name")))
        switches = get("switches_%s" % rid, "/Residences/%s/iotSwitches" % rid, t) or []
        get("rooms_%s" % rid, "/Residences/%s/residentialRooms" % rid, t)
        panels = get("panels_%s" % rid, "/Residences/%s/residentialBreakerPanels" % rid, t) or []
        whems = get("whems_%s" % rid, "/Residences/%s/iotWhems" % rid, t) or []
        for p in panels:
            get("breakers_%s" % p["id"], "/ResidentialBreakerPanels/%s/residentialBreakers" % p["id"], t)
        for w in whems:
            get("whem_breakers_%s" % w["id"], "/IotWhems/%s/residentialBreakers" % w["id"], t)
            get("whem_cts_%s" % w["id"], "/IotWhems/%s/iotCts" % w["id"], t)
        if panels or whems:
            tz = (r.get("timezone") or {}).get("id") or "UTC"  # the residence's IANA zone name
            get("energy_day_%s" % rid, "/Residences/getAllEnergyConsumptionForDay", None,
                query={"id": rid, "startDay": datetime.date.today().isoformat(), "timezone": tz, "access_token": t})
        models = {}
        for s in switches:
            models[s.get("model")] = models.get(s.get("model"), 0) + 1
        print("  switch models:", models)
    print("samples saved in", SAMPLES)


if __name__ == "__main__":
    main()
