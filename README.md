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
