# Tesla Solar Bot

By Scott Archer ([@ScottTArcher](https://x.com/ScottTArcher) on X).

A small set of Python scripts for a home solar system:

1. **Daily solar score** (`tesla_solar_bot.py`) scores any day from **0 to 100**
   against the best clear-sky day of the year for *your* roof. It reports:
   - **MAX POTENTIAL**: today's perfect-conditions (clear-sky) output as a % of
     the annual peak.
   - **WEATHER-ADJUSTED SCORE**: the same scale after weather (clouds, rain) and a
     panel cell-temperature correction, blended from up to three free weather
     sources.
   - A **seasonal vs. weather** breakdown, each roof face's contribution, and a
     confidence level based on how far apart the weather sources are.
2. **Actual production logging** (`tesla_fleet.py`) is a **read-only** Tesla
   Fleet API client that writes daily solar production, home, Powerwall and grid
   totals to `production_log.csv`, so you can compare the score with what the
   system actually produced.

Not affiliated with or endorsed by Tesla, Inc.

## Install

- Python 3.11 or newer (`tomllib` and `zoneinfo` are in the standard library).
- The scoring script needs no third-party packages. The Tesla client needs
  `requests`, and the daily chart needs `matplotlib`:

```bash
python3 -m pip install requests matplotlib
```

Download or clone this repository, then:

```bash
cd tesla-solar-bot
cp config.example.toml config.toml
```

## Configure

Edit `config.toml`:

- `lat`, `lon`: your site in decimal degrees (west is negative).
- `timezone`: IANA name, e.g. `America/Chicago`.
- `elevation_m`, `albedo`: optional; defaults are fine for most sites.
- `panel_watts`: nameplate watts per panel (only affects estimated kWh).
- `temp_coeff`: power temperature coefficient from the panel datasheet, as a
  fraction per °C (e.g. `-0.0035`).
- One `[[planes]]` block per roof face: `name`, `azimuth` (0 = north,
  90 = east, 180 = south, 270 = west), `tilt` in degrees or `pitch = "4/12"`,
  and `panels`.
- `[weather] user_agent`: put your own contact in it (NWS and MET Norway ask
  for a descriptive User-Agent).
- `[tesla]`: see Tesla setup below.

## Daily score

```bash
python3 tesla_solar_bot.py                  # today
python3 tesla_solar_bot.py --date 2026-06-19
python3 tesla_solar_bot.py --validate       # geometry and peak-day sanity checks
python3 tesla_solar_bot.py --json           # machine-readable report
python3 tesla_solar_bot.py --refresh        # ignore the weather cache
python3 tesla_solar_bot.py --sources open-meteo,met-norway
python3 tesla_solar_bot.py --no-weather     # clear-sky max potential only
python3 tesla_solar_bot.py --config /path/to/other.toml
```

`--simulate-fail open-meteo` (repeatable) pretends a source failed, for testing.
`--plane name:azimuth:tilt:panels[:watts]` (repeatable) overrides the roof faces.

### How the scores work

Clear-sky plane-of-array (POA) irradiance is computed for every roof face at
10-minute steps (`step_minutes`, 5–15), weighted by panel count, and summed into
a combined array total. The **annual peak** of that combined daily total sets
100.

- **MAX POTENTIAL** = today's combined clear-sky total ÷ the annual peak × 100.
- **WEATHER-ADJUSTED SCORE** = today's weather-adjusted, cell-temperature-
  corrected total ÷ the same annual peak × 100.
- **Weather factor** = weather-adjusted total ÷ today's clear-sky total.

Sun position follows the **NOAA Solar Calculator** (Meeus). Clear-sky GHI, DNI
and DHI use **Ineichen–Perez (2002)** with a clean-air Linke turbidity (about 2.0
in winter, 2.4 in summer). Each face is transposed with **Hay–Davies**. Cell
temperature uses a simple **Sandia open-rack** model, and power is adjusted by
`temp_coeff` relative to 25 °C.

### Weather: multiple sources

| Source | Provides | How it becomes irradiance |
| --- | --- | --- |
| [Open-Meteo](https://open-meteo.com) (`open-meteo`) | hourly GHI, DNI, diffuse, cloud, temp, wind, rain | transposed to each roof face with Hay–Davies |
| [NWS](https://api.weather.gov) (`nws`, US only) | hourly sky cover, temp, wind, rain; today to ~6 days out | cloud cover → irradiance (below) |
| [MET Norway](https://api.met.no) (`met-norway`) | cloud_area_fraction, temp, wind, rain; today to ~8 days out | cloud cover → irradiance (below) |

Cloud-cover sources: clear-sky GHI is scaled by the Kasten–Czeplak fraction
`1 − 0.75 × cc^3.4`, split into beam/diffuse with Erbs et al. (1982), then put on
each face with Hay–Davies.

The hours from every working source are averaged with weights (default
Open-Meteo 2, NWS 1, MET Norway 1; `[weather.weights]`, 0 turns a source off) and
the day is integrated once. Confidence is **high** when the sources' weather
factors are within 10 points, **medium** within 25, **low** beyond that, and
**single-source** when only one answered. The score is unavailable only if every
source fails.

**Cache and cooldown.** Responses are cached in `weather_cache/` next to the
script: forecasts for 60 minutes, past dates permanently, the NWS grid lookup for
30 days. 429 and 5xx responses are retried with backoff. A daily-quota 429 writes
`weather_cache/cooldown_<host>.json` so later runs skip that host until the
quota resets (`--refresh` ignores it). If a live request fails but a cached copy
under 36 hours old exists, the stale copy is used and flagged.

Open-Meteo covers past dates and up to 16 days ahead. NWS and MET Norway are
forecast-only, so past dates use Open-Meteo alone. Outside the US, NWS reports
unavailable and the other sources are used.

### Limits

The scripts model irradiance and a simple DC temperature correction. They do not
model inverter clipping, soiling, snow, shading, wiring loss or utility rates.
kWh figures are DC estimates at the panel.

## Daily chart

`daily_chart.py` draws a 1200x1000 PNG for the daily report. It needs
`matplotlib`:

```bash
python3 -m pip install matplotlib
python3 daily_chart.py                  # today
python3 daily_chart.py --date 2026-06-19
python3 daily_chart.py --config /path/to/other.toml
```

It writes `charts/solar-YYYY-MM-DD.png` next to the script and prints the path.

- **Top panel:** the last 14 days of actual production (kWh) from
  `production_log.csv`, the log that `tesla_fleet.py backfill` writes, as bars,
  with the clear-sky max for each day as a line. Days without a log row are
  marked "no data", and a day that is not final yet is shown lighter with a `*`.
  If there is no production log, the panel shows the clear-sky line and a
  "No production log yet" note.
- **Bottom panel:** the day's expected output by hour for each roof face in
  your config (any number of faces, labeled with their names), plus the total
  and the clear-sky total. The title shows the weather-adjusted score and the
  max potential score.

The chart uses the same config and model as `tesla_solar_bot.py`. If no panel
wattage is set, the hourly panel uses relative units and the clear-sky kWh
line is left out.

## Tesla setup (read-only)

`tesla_fleet.py` only requests read scopes (`openid offline_access user_data
energy_device_data`) and contains no command endpoints. It uses GET requests
only, plus the OAuth token requests and the one-time partner registration.

### 1. Generate the key pair

```bash
openssl ecparam -name prime256v1 -genkey -noout -out private-key.pem
openssl ec -in private-key.pem -pubout -out public-key.pem
chmod 600 private-key.pem
```

Never share or commit `private-key.pem`.

### 2. Host the public key

Tesla must be able to read the public key at:

```
https://<you>.github.io/.well-known/appspecific/com.tesla.3p.public-key.pem
```

The free way is GitHub Pages:

1. Create a **public** repository named `<you>.github.io`, where `<you>` is your
   GitHub username, with a README.
2. Add an empty file named `.nojekyll` at the repo root (so GitHub serves the
   `.well-known` folder).
3. Upload `public-key.pem` to `.well-known/appspecific/com.tesla.3p.public-key.pem`.
4. In the repo's Settings → Pages, deploy from branch `main`, folder `/ (root)`.

Set `key_domain = "<you>.github.io"` in the `[tesla]` table of `config.toml`
(or export `TESLA_KEY_DOMAIN`). Then check:

```bash
python3 tesla_fleet.py check-key      # expect HTTP 200 and a match
```

> **Gotcha:** right after publishing, a browser may show **404** for the key URL
> because it cached a 404 from before Pages finished building. Wait a few
> minutes and reload with a cache-busting query, or trust `check-key`.

### 3. Register a Tesla developer app

Sign in at <https://developer.tesla.com/request> with the Tesla account that owns
the solar/Powerwall. Typical fields (the layout can change; match by meaning):

| Field | Value |
| --- | --- |
| Application name | e.g. "Tesla Solar Bot Reader" (names must be unique) |
| Purpose / usage | Personal use — choose **"Just for me"** if offered |
| OAuth Grant Type | Authorization Code and Machine-to-Machine |
| Allowed Origin URL(s) | `https://<you>.github.io` |
| Allowed Redirect URI(s) | `http://localhost:8585/callback` |
| Allowed Returned URL(s) | leave empty |
| Scopes | **Profile Information** and **Energy Product Information** ONLY. Leave all vehicle scopes and Energy Product Settings unchecked |
| Billing | Skip. Tesla provides a monthly credit, and daily reads cost very little. With no payment method the app is simply disabled if it ever exceeded the credit |

After approval, open the app's View Details → Credentials & APIs to get the
Client ID and Client Secret. Provide them as environment variables, or in a
`credentials.env` file next to the script (then `chmod 600 credentials.env`):

```
TESLA_CLIENT_ID=...
TESLA_CLIENT_SECRET=...
```

### 4. Register the app with Tesla and sign in

```bash
python3 tesla_fleet.py partner-register   # once per region; checks the key URL first
python3 tesla_fleet.py auth-url           # open the printed link, sign in, approve read access
python3 tesla_fleet.py auth-listen        # catches http://localhost:8585/callback and saves tokens.json
```

If your browser is on a different machine from the script, the redirect to
localhost will fail to load. That is fine: copy the full URL from the address bar
(it starts with `http://localhost:8585/callback?code=...`) and run

```bash
python3 tesla_fleet.py auth-exchange "<that full URL>"
```

within a few minutes, before the code expires.

The access token lasts about 8 hours and refreshes automatically; the rotated
refresh token is saved each time. If the refresh token expires (about 3 months
without use, or after a Tesla password reset), repeat `auth-url` and
`auth-listen`.

Region: `[tesla] region` or `TESLA_REGION`: `na` (North America and
Asia-Pacific, default), `eu` (Europe, Middle East, Africa) or `cn`.

### 5. Read your data

```bash
python3 tesla_fleet.py products
python3 tesla_fleet.py live
python3 tesla_fleet.py site-info
python3 tesla_fleet.py day --date 2026-06-19
python3 tesla_fleet.py backfill --start 2026-06-01 --dry-run
python3 tesla_fleet.py backfill --start 2026-06-01
```

`backfill` writes `production_log.csv` next to the script with the header
`date,total_generated_kwh,home_kwh,vehicle_kwh,powerwall_kwh,grid_kwh,is_final,source,notes`.
Past days are `is_final=true`, today is `false`, one row per date; API rows are
refreshed on re-run, and a backup copy is made before writing.

Columns: total_generated = solar generation; home = solar used by the house;
powerwall = solar into the battery; grid = solar exported. The site API does not
split out EV charging, so `home_kwh` includes any vehicle charging (the note
says so) and `vehicle_kwh` stays blank unless the log already had a vehicle
value for that date.

> **Gotcha:** `calendar_history?kind=energy&period=day` returns **one local day**
> (the day of `end_date`; `start_date` is ignored) as **288 five-minute interval
> rows in Wh**. `history()` therefore makes one request per day and sums that
> day's rows. A multi-day range would otherwise only return its last day.

Compare your first real day with the Tesla app before trusting the totals.
Daily totals use the `timezone` in `config.toml` (override with
`[tesla] timezone` or `TESLA_TIMEZONE`). If your account has more than one
energy site, set `[tesla] energy_site_id` or `TESLA_ENERGY_SITE_ID`; otherwise
the first energy site found is used and remembered in `config.json`.

## Files and secrets

| File | Purpose |
| --- | --- |
| `tesla_solar_bot.py` | daily score |
| `tesla_fleet.py` | read-only Tesla client and production log |
| `daily_chart.py` | daily report chart (PNG in `charts/`) |
| `config.example.toml` | example configuration; copy to `config.toml` |
| `config.toml` | your configuration (gitignored) |
| `private-key.pem`, `tokens.json`, `credentials.env`, `.oauth_state` | secrets (gitignored, chmod 600) |
| `public-key.pem` | public key to host |
| `weather_cache/`, `production_log.csv`, `charts/` | generated data (gitignored) |

## License

MIT. See `LICENSE`.
