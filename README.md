# OGN Live Feed Tracker

Captures the [Open Glider Network](https://www.glidernet.org/) APRS feed for a
geographic area into PostgreSQL (PostGIS + TimescaleDB), as the data layer for a
map with live tracking and historical playback.

See [docs/PLAN.md](docs/PLAN.md) for the architecture and roadmap, and
[docs/ogn_fields.md](docs/ogn_fields.md) for what the parser produces.

## Requirements

- Docker and Docker Compose
- [uv](https://docs.astral.sh/uv/), only for running the report tools and tests
  on the host. The capture stack itself needs nothing but Docker.

## Setup

```bash
cp .env.example .env
```

Edit `.env` and set `POSTGRES_USER`, `POSTGRES_PASSWORD` and `POSTGRES_DB`.
`.env` is gitignored and must never be committed.

```bash
docker compose up -d
```

That is the whole deployment. It starts Postgres, waits for it to become
healthy, applies any pending migrations, then starts the ingester and the daily
device-database sync. Migrations run as a one-shot service that the ingester
waits on, so a new ingester can never write against an old schema.

```bash
docker compose ps
docker compose logs -f ingester
```

Postgres is published on **127.0.0.1 only**. The port exists so host tools like
`ogn-stats` can reach it; it is not meant to be reachable from the network.

## Running

Everything restarts automatically, including after a reboot. To stop:

```bash
docker compose down          # stop everything, keep the data volume
```

```bash
docker compose stop ingester # pause capture, leave the database up
```

`docker compose down -v` would delete the data volume and every captured beacon.

The ingester logs a summary line every 60 seconds rather than one per beacon —
at roughly 50 beacons a second, per-beacon logging would be about 4.2 million
lines a day. Container logs are capped at 50 MB × 5 files per service.

After changing the code, rebuild and restart:

```bash
docker compose up -d --build
```

### Read-only role for the map application

Migration 005 creates an `ogn_readonly` role with `SELECT` on everything, now
and in future. It is created `NOLOGIN`, because a password in a migration would
live in git forever and be identical on every deployment. Set one once, per
deployment:

```bash
docker compose exec db psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "ALTER ROLE ogn_readonly WITH LOGIN PASSWORD 'choose-a-real-one'"
```

The API connects as that role. Nothing web-facing should ever hold the owner
account — it can drop a hypertable holding months of capture.

## Device database

The OGN device database maps hex addresses to registrations, models and
competition numbers. The `ddb-sync` service refreshes it every 24 hours; you
should not need to run it by hand. To force one:

```bash
docker compose exec ddb-sync ogn-ddb-sync
```

Storage is versioned rather than overwritten. When a device changes — sold,
re-registered, renumbered — its current version is closed and a new one opened,
so a position recorded last month still resolves to the identity it had last
month. Join with the position's own timestamp:

```sql
SELECT p.time, p.address, d.registration, d.aircraft_model
FROM aircraft_positions p
LEFT JOIN ddb_device_versions d
       ON d.device_id = p.address
      AND p.time >= d.valid_from
      AND (d.valid_to IS NULL OR p.time < d.valid_to)
```

Use the `ddb_devices_current` view for "as of now" lookups instead.

Of ~36,300 published devices only a handful change on a given day, so a sync
writes a few hundred rows and takes about 0.1 seconds. The registry rate-limits:
running the sync twice in quick succession returns HTTP 429. That is why a failed
sync waits an hour rather than exiting — with a restart policy, exiting would
turn a rate limit into a tight restart loop against someone else's server.

Expect roughly a third of observed aircraft to resolve. Gliders match at about
91%, but ICAO-addressed ADS-B traffic is mostly absent — it is a glider registry,
and airliners are not in it.

## ADS-B from adsb.fi

OGN relays some ADS-B itself (dstcall `OGADSB`), but only what its own ground
stations happen to decode on 1090 MHz. The `adsbfi` service polls
[adsb.fi](https://adsb.fi)'s open-data API for the same area as the ingester
(derived from `OGN_APRS_FILTER`) and writes into `aircraft_positions`, so live,
playback, the filters and the privacy rules all apply unchanged. Over a measured
24 hours it saw about twice as many distinct aircraft as OGN's relay.

```bash
docker compose logs -f adsbfi
```

- **Its own source.** Rows carry dstcall `ADSBFI` and appear as **adsb.fi** in
  the Source filter, separate from OGN's **ADS-B**. The same airliner often
  arrives through both, and which network heard it is the comparison worth
  filtering on. Addresses are upper-cased to match OGN, so `/live` still shows
  each aircraft once.
- **Identity travels with the fix.** The OGN registry holds almost no ICAO
  traffic, so migration 008 adds `registration`, `callsign`, `icao_type` and
  `squawk` columns. The API prefers the registry and falls back to these. They
  are NULL for every OGN row.
- **Units are converted** to OGN's: metres, km/h, m/s. Altitude is geometric
  where available, because OGN's are GPS altitudes. Mixing in barometric
  altitude would make a dual-source aircraft step by the QNH difference.
- **Repeats are not stored.** A snapshot repeats an aircraft's last position
  until a new one is decoded, so only fixes newer than the last one written are
  inserted. That is about 20–27 rows/s at peak with the default 5-second poll.
- **LADD-listed aircraft** (an owner's request not to be shown publicly) are
  stored with `no_tracking` set, so the API hides them like an OGN opt-out.
  Airside vehicles (emitter categories C1/C2) and non-ICAO `~` addresses are
  skipped.

adsb.fi asks that its public endpoints be called at most once a second and
used non-commercially. The interval cannot be set below one second. Check
their current terms before using this beyond a prototype.

The healthcheck tracks whether adsb.fi is *answering*, not whether rows were
written. A database outage drops that poll's batch, counted in the summary line,
and the next poll carries newer fixes anyway.

## ARTAS imports

ARTAS is EUROCONTROL's multi-sensor tracker — the fused radar picture a
controller actually sees, as opposed to the FLARM/OGN feed, which carries
aircraft ATC often cannot see at all. There is no live access to it here: a
window is requested after the fact and arrives as a decoded CSV, so the import
is a folder and a command rather than a listener.

Drop the CSVs in and run it:

```bash
uv run ogn-artas-import
```

```
data/artas/incoming/    drop CSVs here
data/artas/imported/    moved here once loaded
data/artas/failed/      moved here if they could not be, with the reason logged
```

What is left in `incoming/` is what has not gone in, so the folder answers
"did that load?" without consulting the database. `--dry-run` reports what each
file would contribute and changes nothing.

**Re-running is safe**, which matters because the alternative — silently
doubled tracks — is invisible until someone notices an aircraft flying in
formation with itself. Two separate guards, because they catch different
mistakes:

- The `artas_imports` ledger refuses a file whose *contents* have been loaded
  before, identified by SHA-256 rather than by name, so a rename is still
  recognised and an edited file is still treated as new.
- A unique index on `(time, track_number)` refuses individual fixes already
  present, which is what makes two *different* exports with overlapping
  windows safe — each contributes only the fixes the other did not.

Positions outside the capture area are dropped at load rather than stored and
filtered later, so ARTAS coverage matches FLARM coverage by construction. The
area comes from `OGN_APRS_FILTER` — the same setting the ingester uses, so the
two cannot drift apart.

A file is imported in one transaction: it lands whole or not at all, and a bad
file leaves every earlier file imported. Unexpected columns fail the file
loudly and name what is missing, rather than half-loading a changed export
format.

This writes, so it connects as the owner account and runs on the host, the
same way `ogn-stats` does, against the published Postgres port — never from
the API, which deliberately holds a read-only role.

## Reports

```bash
uv run ogn-stats                      # human-readable
uv run ogn-stats --json -o report.json
```

Run on the host against the published port. `ogn-stats` reads the database
directly and summarises volume, storage,
duplication, source mix and data quality. It is designed to be small enough to
copy off the capture machine, which the container logs are not.

Rates are computed over time actually spent listening, derived from gaps between
beacons — so a stopped and restarted ingester is reported as multiple sessions
rather than being averaged into a misleadingly low rate.

## Map API

A separate compose project, so it redeploys without touching a capture process
meant to run for months:

```bash
docker compose -f docker-compose.api.yml -p ogn-app up -d --build
```

Set `OGN_API_DB_PASSWORD` in `.env` first, matching the password given to
`ogn_readonly` above. There is deliberately no fallback to the owner account —
a missing password fails at startup rather than connecting with write access.

Interactive documentation is at `http://127.0.0.1:8000/docs`.

| Endpoint | Purpose |
|---|---|
| `GET /health` | Liveness, plus the age of the newest beacon — a stalled ingester shows up here rather than as a mysteriously empty map. |
| `GET /live` | Latest position of every aircraft heard in the last two minutes. |
| `GET /receivers` | Ground stations with an `online` flag. |
| `GET /playback?from=&to=&bbox=` | Aircraft tracks over a range, split into flights. |
| `GET /aircraft/{address}` | Recent history for one device, with the identity it held at the time. |

**Resolution is chosen by the server, not the caller.** A peak hour holds around
189,000 distinct fixes; unbucketed that is roughly 19 MB of JSON for one hour and
millions of points for twelve. Longer ranges get coarser buckets, so the payload
stays bounded however much is asked for — a 20-hour range returns *fewer* points
than a 10-minute one. Pass `resolution_seconds` to override. If a response is
ever clipped, `truncated: true` says so; it is never silently shortened.

Responses are gzipped, which takes a four-hour playback from 931 KB to 146 KB.

**Privacy is enforced here**, not at ingest, so the policy stays adjustable and a
device that changes its mind is respected retroactively. Aircraft with the
beacon `no-tracking` or `stealth` flags, or marked untracked in the device
registry, are absent from every endpoint. Aircraft that opted out of
identification are still drawn, but anonymously.

## Map

Brought up with the API by the same command:

```bash
docker compose -f docker-compose.api.yml -p ogn-app up -d --build
```

Then open **http://127.0.0.1:7000**.

nginx serves the page and reverse-proxies the API beneath the same origin, so
there is no CORS to negotiate and no API hostname compiled into the frontend —
it just calls `/api/...` relative to wherever it is served from.

**Live** polls every three seconds for the newest position of every aircraft.
**Playback** loads a whole time range up front and animates a virtual clock
across it, interpolating between fixes, with play/pause, a scrub bar and
1×–16× speed. Space bar toggles play.

### Icons

Aircraft icons live in `web/static/icons/` — the directory nginx serves, so the
browser can fetch them. Gliders and light aircraft have dedicated shapes;
everything else gets a generic arrow, because drawing a light aircraft for a
helicopter or a balloon would be worse than an honest abstract marker.

Use the `-flat` variants. They are a single path filled with `currentColor` and
carry a dark stroke behind the fill, so they can be tinted per state (white
normally, amber when selected) while staying legible over both water and
terrain. The non-flat variants bake in an amber fill and a drop shadow and
cannot be tinted.

To add one: drop the SVG in, drawn nose-up, and add it to `ICON_SOURCES` and
`ICON_FOR_TYPE` in `app.js`. Each is rasterised at load in both tints. If one
fails to load the map falls back to the generic arrow and says so, rather than
silently drawing nothing.

Aircraft are heading-rotated, all one colour, labelled with registration
where known, then competition number, then the hex device address. A bare
address is not an identity, so it is rendered dimmer rather than competing with
real registrations for attention. Clicking one shows altitude, ground speed,
heading, climb rate, type and the identity it held at that moment. Ground
stations are circles, green when heard recently.

Settlement and POI names are hidden from the basemap so labels do not compete
with traffic; country and coastline detail stays for orientation.

### History

Every aircraft trails six faint breadcrumbs, shrinking and fading with age, so
direction of travel is readable without selecting anything. They are spaced 15
seconds apart rather than one per fix: beacons arrive every second or two, and
six consecutive ones would sit inside the icon at any usable zoom. Live has no
history of its own — `/live` is one position per aircraft — so they accumulate
across polls and an aircraft that has just appeared grows its tail over the
following minute and a half. Playback takes them from the loaded fixes, so they
are there immediately.

Selecting an aircraft draws its whole current flight as a bright line over a
dark casing, which is what keeps it followable where it crosses other traffic.
Live fetches six hours of history from `/aircraft/{address}` and cuts it back to
the last unbroken run of positions — without that the line would run a straight
leg back to wherever the aircraft last landed — then extends it as new fixes
arrive. Playback already holds every position it can show, so it draws from
memory. If the point limit clipped the history before take-off, the details
panel says so; the toast is not used for this, because the live poll clears
toasts every few seconds and a warning that vanishes is worse than none.

The **Trails** toggle covers the breadcrumbs and the five-minute playback
trails. A selected aircraft's path is not a trail in that sense — it is on
screen because it was asked for, so it stays until the aircraft is deselected.

### Filters

Two filters, both applied as map layer expressions so toggling one costs a
repaint rather than a re-render:

- **Aircraft type** — the OGN type codes: glider, tow plane, powered, jet and
  so on.
- **Source** — how the position was transmitted: FLARM, ADS-B, ADS-L,
  PilotAware, SafeSky, FANET and the rest, plus adsb.fi for traffic polled
  from there rather than relayed by OGN.

Each panel shows a live count per option against the current data, so it is
clear what hiding one would cost. Filters apply to everything an aircraft draws
— trails, breadcrumbs and flight path — not just its icon, or hiding a category
would leave its history drawn across the map.

Source is derived by the API from `dstcall`, not from `beacon_type`. The parser
collapses ADS-B, ADS-L and plain APRS all into `beacon_type = 'unknown'` — in a
measured six-hour window that was 634, 7 and 58 aircraft lumped together — so
filtering on `beacon_type` could not isolate ADS-B at all.

Loading a whole range into the browser is only affordable because the server
buckets it — see the API section. A 20-hour range returns fewer points than a
10-minute one.

### Basemap

`MAP_STYLE` at the top of `web/static/app.js` is any MapLibre style URL. It
defaults to CARTO's dark basemap, which needs no account, so the map works
immediately. To use Mapbox instead, point it at a Mapbox style and append your
token — MapLibre and Mapbox GL JS have near-identical APIs, so nothing else
changes. If the basemap fails to load the page says so rather than showing a
blank canvas that looks like missing data.

## Configuration

| Variable | Default | Purpose |
|---|---|---|
| `POSTGRES_HOST` | `localhost` | Database host. `localhost` when scripts run on the host against the mapped port; the compose service name only resolves inside the compose network. |
| `POSTGRES_PORT` | `5432` | Host port Postgres is published on. Change if 5432 is taken. |
| `POSTGRES_USER` / `POSTGRES_PASSWORD` / `POSTGRES_DB` | — | Required, no defaults. |
| `OGN_APRS_FILTER` | `a/52.2/-1.6/50.9/1.4` | APRS-IS area filter, `a/latNorth/lonWest/latSouth/lonEast`. |
| `OGN_APRS_USER` | `N0CALL` | APRS-IS callsign. Read-only access needs no real credentials. |
| `OGN_STATS_INTERVAL` | `60` | Seconds between ingest summary lines. |
| `OGN_LOG_LEVEL` | `INFO` | `DEBUG` logs every beacon — for troubleshooting only. |
| `OGN_HEARTBEAT_FILE` | unset | Liveness file, touched while position beacons arrive. Unset disables it. Compose sets it for the ingester. |
| `OGN_HEARTBEAT_INTERVAL` | `30` | Seconds between touches. |
| `OGN_API_DB_USER` | `ogn_readonly` | Role the API connects as. |
| `OGN_API_DB_PASSWORD` | — | Required by the API, no default and no fallback. |
| `OGN_API_PORT` | `8000` | Host port for the API, bound to loopback. |
| `OGN_WEB_PORT` | `7000` | Host port for the map. |
| `OGN_WEB_BIND` | `127.0.0.1` | Interface the map is published on. Set to the server's wireless address to expose it on that network. |
| `OGN_LIVE_WINDOW_SECONDS` | `120` | How recently an aircraft must have been heard to count as live. |
| `OGN_FLIGHT_GAP_MINUTES` | `10` | Silence after which a track is treated as a new flight. |
| `OGN_MAX_PLAYBACK_DAYS` | `7` | Longest range `/playback` will accept. |
| `OGN_ADSBFI_INTERVAL` | `5` | Seconds between adsb.fi polls. Floored at 1, the provider's rate limit. |
| `OGN_ADSBFI_URL` | `https://opendata.adsb.fi/api/v2` | adsb.fi API base. |
| `OGN_ARTAS_DIR` | `data/artas` | Folder holding `incoming/`, `imported/` and `failed/` for ARTAS CSV imports. |

## Liveness

`restart: unless-stopped` restarts a process that has died. It cannot see one
that is alive and connected but receiving nothing — which is the failure that
loses data quietly. The ingester touches a heartbeat file while position beacons
arrive, and its healthcheck fails once that file is more than five minutes old:

```bash
docker inspect --format '{{.State.Health.Status}}' ogn-ingester
```

The file is touched on beacon *receipt*, not on successful database writes.
Those are different failures: during a database outage the feed is healthy and
the circuit breaker is already shedding load, so restarting would not help.
Server keepalives do not count either — APRS-IS keeps sending those on a
connection delivering no beacons at all, which is exactly what this detects.

## Schema changes

The schema is owned by `db/migrations/`, applied by `ogn-migrate`, and tracked in
a `schema_migrations` table. Postgres only runs `/docker-entrypoint-initdb.d`
against a brand new data directory, which cannot evolve a database that already
holds data, so that mechanism is deliberately not used.

To change the schema, add a new numbered file — never edit an applied one. A
fresh database runs every migration and lands exactly where production is; an
existing one runs only what is new.

```bash
uv run ogn-migrate --status     # what is applied and what is pending
uv run ogn-migrate --baseline   # record as applied without running, for a
                                # database whose schema already exists
```

## Tests

```bash
uv run pytest
```

Tests that need the database skip when it is unavailable. Fixtures in
`tests/fixtures/` are committed, so the suite runs on a fresh clone where
`data/` (gitignored) is absent.
