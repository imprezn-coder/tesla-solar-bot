#!/usr/bin/env python3
"""Read-only Tesla Fleet API client for Tesla Solar Bot.

Logs daily solar production from your own Tesla energy site to production_log.csv.
Not affiliated with or endorsed by Tesla, Inc.

READ-ONLY by design: only GET endpoints plus the partner registration POST and the
OAuth token POSTs. No energy/vehicle command endpoints exist in this file.

Credentials come from the environment (or an optional chmod-600 file
credentials.env next to this script, with KEY=VALUE lines):
    TESLA_CLIENT_ID, TESLA_CLIENT_SECRET

Settings (environment overrides config.toml next to this script, [tesla] table):
    TESLA_KEY_DOMAIN     domain hosting the public key, e.g. <you>.github.io   (tesla.key_domain)
    TESLA_REDIRECT_URI   default http://localhost:8585/callback                (tesla.redirect_uri)
    TESLA_REGION         na (default), eu or cn                                (tesla.region)
    TESLA_ENERGY_SITE_ID optional; otherwise the first energy site found       (tesla.energy_site_id)
    TESLA_TIMEZONE       IANA zone for day boundaries; default: timezone in config.toml, else UTC
All files (keys, tokens, credentials, log) live next to this script.

Subcommands:
    check-key          verify the public key URL serves our public-key.pem
    partner-register   partner token (client_credentials) + POST /api/1/partner_accounts
    auth-url           print the Tesla authorize URL (saves the state value)
    auth-listen        listen on localhost:8585 for the callback and save tokens
    auth-exchange URL  same, but paste the full callback URL (when the browser is on another machine)
    products | live | site-info
    day --date YYYY-MM-DD
    backfill --start YYYY-MM-DD [--end YYYY-MM-DD] [--dry-run]
"""
import argparse, csv, datetime as dt, http.server, json, os, secrets, shutil, sys, time, tomllib, urllib.parse
from zoneinfo import ZoneInfo
import requests

HERE = os.path.dirname(os.path.abspath(__file__))
TOKENS = os.path.join(HERE, "tokens.json")
STATE_FILE = os.path.join(HERE, ".oauth_state")
CONFIG = os.path.join(HERE, "config.json")
CRED_FILE = os.path.join(HERE, "credentials.env")
PUBKEY = os.path.join(HERE, "public-key.pem")
LOG_CSV = os.path.join(HERE, "production_log.csv")
APP_CONFIG = os.path.join(HERE, "config.toml")
LOG_HEADER = ["date", "total_generated_kwh", "home_kwh", "vehicle_kwh", "powerwall_kwh", "grid_kwh", "is_final", "source", "notes"]

AUTH_URL = "https://auth.tesla.com/oauth2/v3/authorize"
TOKEN_URL = "https://fleet-auth.prd.vn.cloud.tesla.com/oauth2/v3/token"
AUDIENCES = {
    "na": "https://fleet-api.prd.na.vn.cloud.tesla.com",   # North America, Asia-Pacific
    "eu": "https://fleet-api.prd.eu.vn.cloud.tesla.com",   # Europe, Middle East, Africa
    "cn": "https://fleet-api.prd.cn.vn.cloud.tesla.cn",    # China
}
USER_SCOPES = "openid offline_access user_data energy_device_data"   # read-only
PARTNER_SCOPES = "openid user_data energy_device_data"
SOURCE = "tesla_fleet_api"
UA = "tesla-solar-bot-readonly/1.0"


def load_env_file():
    if os.path.exists(CRED_FILE):
        for line in open(CRED_FILE):
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


def _app_config():
    if not os.path.exists(APP_CONFIG):
        return {}
    with open(APP_CONFIG, "rb") as fh:
        return tomllib.load(fh)


def setting(env_name, key, default=None):
    load_env_file()
    if os.environ.get(env_name):
        return os.environ[env_name]
    cfg = _app_config()
    val = (cfg.get("tesla") or {}).get(key)
    return default if val in (None, "") else val


def key_domain():
    d = setting("TESLA_KEY_DOMAIN", "key_domain")
    if not d:
        sys.exit("Set TESLA_KEY_DOMAIN (env or credentials.env) or [tesla] key_domain in config.toml, "
                 "e.g. <you>.github.io")
    d = str(d).strip()
    for pre in ("https://", "http://"):
        if d.startswith(pre):
            d = d[len(pre):]
    return d.strip("/")


def key_url():
    return f"https://{key_domain()}/.well-known/appspecific/com.tesla.3p.public-key.pem"


def audience():
    region = str(setting("TESLA_REGION", "region", "na")).lower()
    if region not in AUDIENCES:
        sys.exit("TESLA_REGION / [tesla] region must be one of: na, eu, cn")
    return AUDIENCES[region]


def redirect_uri():
    return str(setting("TESLA_REDIRECT_URI", "redirect_uri", "http://localhost:8585/callback"))


def tz_name():
    load_env_file()
    if os.environ.get("TESLA_TIMEZONE"):
        return os.environ["TESLA_TIMEZONE"]
    cfg = _app_config()
    return str((cfg.get("tesla") or {}).get("timezone") or cfg.get("timezone") or "UTC")


def creds(need_secret=True):
    load_env_file()
    cid = os.environ.get("TESLA_CLIENT_ID")
    sec = os.environ.get("TESLA_CLIENT_SECRET")
    if not cid or (need_secret and not sec):
        sys.exit("Set TESLA_CLIENT_ID and TESLA_CLIENT_SECRET (env vars, or " + CRED_FILE + ").")
    return cid, sec


def write_private(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(data, f, indent=2)
    os.chmod(path, 0o600)


def post_token(data):
    r = requests.post(TOKEN_URL, data=data, timeout=30, headers={"User-Agent": UA})
    if r.status_code != 200:
        sys.exit(f"Token endpoint returned {r.status_code}: {r.text[:300]}")
    return r.json()


def save_tokens(tok, previous=None):
    now = int(time.time())
    out = {
        "access_token": tok["access_token"],
        "refresh_token": tok.get("refresh_token") or (previous or {}).get("refresh_token"),
        "expires_at": now + int(tok.get("expires_in", 28800)),
        "scope": tok.get("scope", USER_SCOPES),
        "saved_at": now,
    }
    write_private(TOKENS, out)  # always persist the rotated refresh token immediately
    return out


def access_token():
    if not os.path.exists(TOKENS):
        sys.exit("No tokens yet. Run: auth-url, then auth-listen (or auth-exchange).")
    t = json.load(open(TOKENS))
    if t["expires_at"] - time.time() > 300:
        return t["access_token"]
    cid, _ = creds(need_secret=False)
    new = post_token({"grant_type": "refresh_token", "client_id": cid, "refresh_token": t["refresh_token"]})
    return save_tokens(new, t)["access_token"]


def api(path, params=None, retry=True):
    """GET only. There is intentionally no other HTTP verb for the Fleet API here."""
    url = audience() + path
    for attempt in range(4):
        r = requests.get(url, params=params, timeout=60,
                         headers={"Authorization": "Bearer " + access_token(), "User-Agent": UA})
        if r.status_code == 401 and retry:  # force refresh once
            t = json.load(open(TOKENS)); t["expires_at"] = 0; write_private(TOKENS, t)
            retry = False
            continue
        if r.status_code in (429, 408, 503, 504) and attempt < 3:
            time.sleep(min(30, 3 * (attempt + 1) * (2 if r.status_code == 429 else 1)))
            continue
        if r.status_code >= 400:
            sys.exit(f"GET {path} -> {r.status_code}: {r.text[:300]}")
        return r.json().get("response", r.json())
    sys.exit(f"GET {path} failed after retries")


# ---------------------------------------------------------------- partner / auth
def local_pubkey():
    return open(PUBKEY).read().strip()


def cmd_check_key(args):
    r = requests.get(key_url(), timeout=30, headers={"User-Agent": UA})
    ok = r.status_code == 200 and r.text.strip() == local_pubkey()
    print(f"{key_url()}\n  HTTP {r.status_code}; matches local public-key.pem: {ok}")
    return 0 if ok else 1


def cmd_partner_register(args):
    if not args.skip_check and cmd_check_key(args) != 0:
        sys.exit("Public key is not being served yet; fix that first (or use --skip-check).")
    cid, sec = creds()
    tok = post_token({"grant_type": "client_credentials", "client_id": cid, "client_secret": sec,
                      "scope": PARTNER_SCOPES, "audience": audience()})["access_token"]
    r = requests.post(audience() + "/api/1/partner_accounts", json={"domain": key_domain()}, timeout=60,
                      headers={"Authorization": "Bearer " + tok, "User-Agent": UA})
    print("register:", r.status_code, r.text[:400])
    if r.status_code < 300:
        v = requests.get(audience() + "/api/1/partner_accounts/public_key", params={"domain": key_domain()}, timeout=60,
                         headers={"Authorization": "Bearer " + tok, "User-Agent": UA})
        print("public_key check:", v.status_code, v.text[:300])
    return 0 if r.status_code < 300 else 1


def cmd_auth_url(args):
    cid, _ = creds(need_secret=False)
    state = secrets.token_urlsafe(24)
    open(STATE_FILE, "w").write(state); os.chmod(STATE_FILE, 0o600)
    q = {"response_type": "code", "client_id": cid, "redirect_uri": redirect_uri(), "scope": USER_SCOPES,
         "state": state, "locale": "en-US", "prompt": "login", "prompt_missing_scopes": "true",
         "require_requested_scopes": "true"}
    print(AUTH_URL + "?" + urllib.parse.urlencode(q, quote_via=urllib.parse.quote))


def exchange_code(code):
    cid, sec = creds()
    tok = post_token({"grant_type": "authorization_code", "client_id": cid, "client_secret": sec, "code": code,
                      "audience": audience(), "redirect_uri": redirect_uri(), "scope": USER_SCOPES})
    save_tokens(tok)
    print("Tokens saved to", TOKENS, "(chmod 600). Scope:", tok.get("scope"))


def check_state(got):
    want = open(STATE_FILE).read().strip() if os.path.exists(STATE_FILE) else None
    if not want or got != want:
        sys.exit("OAuth state mismatch; run auth-url again and use the new link.")


def cmd_auth_listen(args):
    result = {}

    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            u = urllib.parse.urlparse(self.path)
            if u.path != cb_path:
                self.send_response(404); self.end_headers(); return
            q = urllib.parse.parse_qs(u.query)
            result.update({k: v[0] for k, v in q.items()})
            self.send_response(200); self.send_header("Content-Type", "text/plain"); self.end_headers()
            self.wfile.write(b"Tesla Solar Bot got the Tesla response. You can close this tab.")
        def log_message(self, *a): pass

    ru = urllib.parse.urlparse(redirect_uri())
    port = ru.port or 80
    cb_path = ru.path or "/"
    srv = http.server.HTTPServer(("127.0.0.1", port), H)
    srv.timeout = 1
    print("Listening on %s (timeout %ds). Open the auth-url link in a browser on THIS machine." % (redirect_uri(), args.timeout))
    end = time.time() + args.timeout
    while time.time() < end and "code" not in result and "error" not in result:
        srv.handle_request()
    srv.server_close()
    if "error" in result:
        sys.exit("Tesla returned error: %s %s" % (result.get("error"), result.get("error_description", "")))
    if "code" not in result:
        sys.exit("Timed out waiting for the callback.")
    check_state(result.get("state"))
    exchange_code(result["code"])


def cmd_auth_exchange(args):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(args.url).query)
    if "error" in q:
        sys.exit("Tesla returned error: " + q["error"][0])
    if "code" not in q:
        sys.exit("No code= in that URL.")
    check_state(q.get("state", [None])[0])
    exchange_code(q["code"][0])


# ---------------------------------------------------------------- energy data
def site_id():
    load_env_file()
    if os.environ.get("TESLA_ENERGY_SITE_ID"):
        return os.environ["TESLA_ENERGY_SITE_ID"]
    if os.path.exists(CONFIG):
        c = json.load(open(CONFIG))
        if c.get("energy_site_id"):
            return str(c["energy_site_id"])
    if setting("TESLA_ENERGY_SITE_ID", "energy_site_id"):
        return str(setting("TESLA_ENERGY_SITE_ID", "energy_site_id"))
    prods = api("/api/1/products")
    sites = [p for p in prods if p.get("energy_site_id")]
    if not sites:
        sys.exit("No energy site found on this Tesla account.")
    sid = str(sites[0]["energy_site_id"])
    json.dump({"energy_site_id": sid, "site_name": sites[0].get("site_name")}, open(CONFIG, "w"))
    return sid


def cmd_products(args):
    for p in api("/api/1/products"):
        keep = {k: p.get(k) for k in ("resource_type", "energy_site_id", "site_name", "id", "components") if k in p}
        print(json.dumps(keep, indent=2))


def cmd_live(args):
    d = api(f"/api/1/energy_sites/{site_id()}/live_status")
    kw = lambda k: round(d.get(k, 0) / 1000.0, 2)
    print(f"as of {d.get('timestamp')}")
    print(f"solar {kw('solar_power')} kW | home {kw('load_power')} kW | battery {kw('battery_power')} kW "
          f"(+ = discharging) | grid {kw('grid_power')} kW | battery {d.get('percentage_charged', 0):.0f}% | grid status {d.get('grid_status')}")


def cmd_site_info(args):
    d = api(f"/api/1/energy_sites/{site_id()}/site_info")
    for k in ("site_name", "installation_date", "installation_time_zone", "backup_reserve_percent", "default_real_mode", "nameplate_power", "nameplate_energy", "components"):
        if k in d:
            print(k, ":", json.dumps(d[k]) if isinstance(d[k], (dict, list)) else d[k])


def iso(day, end=False):
    t = dt.time(23, 59, 59) if end else dt.time(0, 0, 0)
    return dt.datetime.combine(day, t, tzinfo=ZoneInfo(tz_name())).isoformat()


SUM_SKIP = ("timestamp", "raw_timestamp")


def day_entries(day):
    """calendar_history?kind=energy&period=day returns that ONE local day (the day of end_date;
    start_date is ignored) as 5-minute interval rows in Wh. Returns the rows for that day."""
    d = api(f"/api/1/energy_sites/{site_id()}/calendar_history",
            {"kind": "energy", "period": "day", "time_zone": tz_name(),
             "start_date": iso(day), "end_date": iso(day, end=True)})
    rows = []
    for e in d.get("time_series", []):
        ts = dt.datetime.fromisoformat(e["timestamp"].replace("Z", "+00:00")).astimezone(ZoneInfo(tz_name()))
        if ts.date() == day:
            rows.append(e)
    return rows


def sum_entries(rows):
    """Sum interval rows into one daily {field: Wh} dict (a field is kept only if some row had it)."""
    tot = {}
    for e in rows:
        for k, v in e.items():
            if k in SUM_SKIP or v is None or isinstance(v, (str, bool, dict, list)):
                continue
            tot[k] = tot.get(k, 0.0) + float(v)
    return tot


def history(start, end):
    """Returns {date: {'fields': {field: Wh summed over the day}, 'intervals': n}} for start..end inclusive.
    One request per day, because period=day only ever returns the single day containing end_date."""
    out = {}
    cur = start
    while cur <= end:
        rows = day_entries(cur)
        if rows:
            out[cur] = {"fields": sum_entries(rows), "intervals": len(rows)}
        cur += dt.timedelta(days=1)
        if cur <= end:
            time.sleep(0.3)
    return out


def f(e, *keys):
    """First present numeric key in Wh -> kWh, else None."""
    for k in keys:
        if e.get(k) is not None:
            return float(e[k]) / 1000.0
    return None


def summarize(day, e, vehicle_kwh=None):
    """Map one day's summed calendar_history fields to the production log columns (solar's destinations, like the app's energy-flow view).
    The API's consumer_energy_imported_from_solar includes EV charging, while the app's 'Home' excludes it;
    when a vehicle figure is known (e.g. from an app screenshot), it is split out of home."""
    e = e["fields"] if isinstance(e, dict) and "fields" in e else e
    gen = f(e, "total_solar_generation", "solar_energy_exported")
    s = {
        "generated": gen,
        "home_from_solar": f(e, "consumer_energy_imported_from_solar"),
        "pw_from_solar": f(e, "battery_energy_imported_from_solar"),
        "grid_from_solar": f(e, "grid_energy_exported_from_solar"),
        "home_total": f(e, "total_home_usage"),
        "pw_charge": f(e, "total_battery_charge"),
        "pw_discharge": f(e, "total_battery_discharge", "battery_energy_exported"),
        "grid_import": f(e, "grid_energy_imported"),
        "grid_export": f(e, "total_grid_energy_exported", "grid_energy_exported"),
    }
    if s["pw_from_solar"] is None:
        s["pw_from_solar"] = s["pw_charge"]
    if s["grid_from_solar"] is None:
        s["grid_from_solar"] = s["grid_export"]
    s["vehicle"] = None
    if vehicle_kwh is not None and s["home_from_solar"] is not None:
        s["vehicle"] = vehicle_kwh
        s["home_from_solar"] = max(0.0, s["home_from_solar"] - vehicle_kwh)
    if s["home_from_solar"] is None and gen is not None and s["pw_from_solar"] is not None and s["grid_from_solar"] is not None:
        s["home_from_solar"] = max(0.0, gen - s["pw_from_solar"] - s["grid_from_solar"])
    return s


def r1(x):
    return "" if x is None else f"{x:.1f}"


def show(day, s):
    print(f"{day} (kWh)")
    for k, label in [("generated", "Solar generated"), ("home_from_solar", "Solar -> home"), ("pw_from_solar", "Solar -> Powerwall"),
                     ("grid_from_solar", "Solar -> grid"), ("home_total", "Home total use"), ("pw_charge", "Powerwall charged (all sources)"),
                     ("pw_discharge", "Powerwall discharged"), ("grid_import", "Grid import"), ("grid_export", "Grid export")]:
        print(f"  {label:34s} {r1(s[k]) or 'n/a'}")
    print("  Vehicle: not available from site energy history (blank in log)")


def cmd_day(args):
    day = dt.date.fromisoformat(args.date)
    h = history(day, day)
    if day not in h:
        sys.exit(f"No data returned for {day}.")
    veh = known_vehicle(day.isoformat())
    show(day, summarize(day, h[day], veh))
    n = h[day]["intervals"]
    tz = ZoneInfo(tz_name())
    today = dt.datetime.now(tz).date()
    print(f"  ({n} five-minute intervals summed" + (f"; partial day as of {dt.datetime.now(tz):%H:%M} {tz_name()}" if day >= today else "") + ")")
    if veh is not None:
        print(f"  Solar -> vehicle {veh:.1f} (from log/screenshot; split out of Solar -> home)")
    else:
        print("  Solar -> home includes any vehicle charging (site API does not split it out)")


def known_vehicle(day_iso):
    for r in read_log():
        if r["date"] == day_iso and (r.get("vehicle_kwh") or "").strip():
            try:
                return float(r["vehicle_kwh"])
            except ValueError:
                return None
    return None


def read_log():
    if not os.path.exists(LOG_CSV):
        return []
    with open(LOG_CSV, newline="") as fh:
        return list(csv.DictReader(fh))


def write_log(rows):
    tmp = LOG_CSV + ".tmp"
    with open(tmp, "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=LOG_HEADER, lineterminator="\n", extrasaction="ignore")
        w.writeheader()
        for r in sorted(rows, key=lambda r: r["date"]):
            w.writerow({k: r.get(k, "") for k in LOG_HEADER})
    os.replace(tmp, LOG_CSV)


def cmd_backfill(args):
    start = dt.date.fromisoformat(args.start)
    tz = ZoneInfo(tz_name())
    today = dt.datetime.now(tz).date()
    end = dt.date.fromisoformat(args.end) if args.end else today
    h = history(start, end)
    rows = read_log()
    by_date = {r["date"]: r for r in rows}
    added = replaced = updated = skipped = 0
    for day in sorted(h):
        old0 = by_date.get(day.isoformat())
        veh = None
        if old0 and (old0.get("vehicle_kwh") or "").strip():
            try:
                veh = float(old0["vehicle_kwh"])
            except ValueError:
                veh = None
        s = summarize(day, h[day], veh)
        if s["generated"] is None or (not s["generated"] and not s["home_total"] and not s["pw_charge"]):
            skipped += 1; continue  # no real data for that day
        final = day < today
        note = (f"home total {r1(s['home_total'])}, Powerwall discharged {r1(s['pw_discharge'])}, grid import {r1(s['grid_import'])} kWh; "
                + ("home excludes vehicle (screenshot vehicle value split out); " if veh is not None else "home includes any vehicle charging (site API does not split it out); ") + ("final day total" if final else f"partial as of {dt.datetime.now(tz):%H:%M} {tz_name()}"))
        new = {"date": day.isoformat(), "total_generated_kwh": r1(s["generated"]), "home_kwh": r1(s["home_from_solar"]),
               "vehicle_kwh": "", "powerwall_kwh": r1(s["pw_from_solar"]), "grid_kwh": r1(s["grid_from_solar"]),
               "is_final": "true" if final else "false", "source": SOURCE, "notes": note}
        old = by_date.get(new["date"])
        if old:
            if old.get("source") == SOURCE:
                updated += 1
                new["vehicle_kwh"] = old.get("vehicle_kwh", "")
                prev = old.get("notes", "")
                if "; replaced screenshot row (" in prev:  # keep the record of the screenshot row this replaced
                    new["notes"] += prev[prev.index("; replaced screenshot row ("):]
            else:
                replaced += 1
                new["vehicle_kwh"] = old.get("vehicle_kwh", "")  # API has no vehicle number; keep the earlier vehicle value
                new["notes"] += (f"; replaced screenshot row (generated {old.get('total_generated_kwh')}, source '{old.get('source')}'"
                                 + (f", note: {old.get('notes')}" if old.get('notes') else "") + ")")
            old.update(new)
        else:
            rows.append(new); by_date[new["date"]] = new; added += 1
    print(f"days from API: {len(h)}; added {added}, replaced screenshot rows {replaced}, refreshed API rows {updated}, skipped empty {skipped}")
    if args.dry_run:
        print("--dry-run: nothing written"); return
    if os.path.exists(LOG_CSV):
        shutil.copy2(LOG_CSV, LOG_CSV + ".bak-before-tesla-backfill")
    write_log(rows)
    print("Wrote", LOG_CSV)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check-key").set_defaults(fn=cmd_check_key)
    s = sub.add_parser("partner-register"); s.add_argument("--skip-check", action="store_true"); s.set_defaults(fn=cmd_partner_register)
    sub.add_parser("auth-url").set_defaults(fn=cmd_auth_url)
    s = sub.add_parser("auth-listen"); s.add_argument("--timeout", type=int, default=600); s.set_defaults(fn=cmd_auth_listen)
    s = sub.add_parser("auth-exchange"); s.add_argument("url"); s.set_defaults(fn=cmd_auth_exchange)
    sub.add_parser("products").set_defaults(fn=cmd_products)
    sub.add_parser("live").set_defaults(fn=cmd_live)
    sub.add_parser("site-info").set_defaults(fn=cmd_site_info)
    s = sub.add_parser("day"); s.add_argument("--date", required=True); s.set_defaults(fn=cmd_day)
    s = sub.add_parser("backfill"); s.add_argument("--start", required=True); s.add_argument("--end"); s.add_argument("--dry-run", action="store_true"); s.set_defaults(fn=cmd_backfill)
    a = p.parse_args()
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
