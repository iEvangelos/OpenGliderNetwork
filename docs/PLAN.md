# OGN Tracker — Execution Plan

## Locked decisions

| Decision | Choice |
|---|---|
| App topology | Read-only HTTP API in front of Postgres; frontend talks only to the API |
| App scope | Live view **and** playback |
| Retention | Keep everything (revisit once real volume is known) |
| ADS-B traffic | Keep |
| Privacy | Honour OGN opt-out flags, filtered at the API layer |
| DDB | Temporal versioning (`valid_from` / `valid_to`), joined at query time |
| Flight segmentation | 10-minute gap, configurable |
| Map library | Deferred — MapLibre GL JS vs Mapbox GL JS |

## Measured baseline

Established from the 10 Aug capture and benchmarks against the live database:

| Metric | Value | Note |
|---|---|---|
| Feed rate | **~49 beacons/s** | consistent across 3 bursts, 6h apart, peak gliding hours |
| Row size, uncompressed + indexes | 511 B | measured over 1.78M real rows |
| Row size, compressed | **93 B** | **5.5×**, measured over 1.78M rows in 1-day chunks |
| `raw_message` share | 129 B/row uncompressed, 33 B compressed | compresses ~3.9×, so much cheaper than it looks |
| Index share | ~194 B/row = **37%** of storage | 4 indexes on a write-heavy table |
| Duplicate observations | **1.69 receivers per fix** | ~41% of rows are duplicate views of one fix |
| Fix interval per aircraft | median 1.0s, p90 5.0s | |
| DDB match rate | **36%** overall | gliders ~91%, ICAO/ADS-B ~25% |
| ADS-B share of volume | 25% | median altitude 4,268 m |
| Ingest throughput, current design | **4,128 rows/s** | 84× headroom over 49/s |
| Ingest throughput, batched | 38,636 rows/s | |
| Ingest throughput, COPY | 160,468 rows/s | |

**Storage projection: 64 GB/year compressed.** Settled by a 22h44m capture plus a
direct compression measurement — no longer an estimate. A 1 TB disk holds roughly
fifteen years.

The diurnal curve, which was the whole unknown, turns out to swing **51×**:
283,179 beacons in the 13:00 UTC hour against 5,536 at 03:00. Extrapolating from
peak-hour samples, as the earlier estimates did, overstated the year by about 3×.

Because 64 GB/year is small, three deferred decisions all resolve the same way —
keep everything:

| Decision | Resolution |
|---|---|
| Retention | Keep all history. At this rate there is no reason not to. |
| `raw_message` | **Keep.** Dropping it saves 23 GB/year, which is not worth losing the original APRS line. |
| ADS-B traffic | **Keep.** It is 44% of rows (69% by ICAO addressing), but that is ~28 GB/year. |
| Backups | Nightly `pg_dump -Fc` is sufficient; WAL archiving is unnecessary at this size. |

## Architecture

Two independently deployable stacks. The capture stack is long-lived and boring;
the app stack changes often.

```
Ubuntu box
├── capture stack  (docker compose -p ogn-capture)
│   ├── db          timescaledb-ha  — bound to the docker network, never public
│   ├── migrate     one-shot migration runner, gates the ingester
│   ├── ingester    APRS listener → Postgres
│   └── ddb-sync    daily OGN device DB → temporal versions
│
└── app stack      (docker compose -p ogn-app)     ← upgraded independently
    ├── api         FastAPI, read-only DB role
    └── web         static frontend
```

Postgres is never exposed publicly. The API holds a **read-only role** and is the
only thing that speaks SQL. Keeping the app as a separate compose project means it
redeploys without touching capture; moving it to its own host later is a config
change, not a redesign.

---

## Phase 0 — Stop the bleeding, then measure ✅ COMPLETE

Nothing else was worth building until capture survived unattended and we knew the
real daily volume.

1. ✅ **Crash resilience.** `parse()` raises bare `ValueError` on some malformed
   packets, and `AprsClient.run()` only catches socket/OS/Unicode errors — proven
   to kill ingestion. Now handled at the parse layer, with a last-resort catch-all
   under it.
2. ✅ **Database reconnect.** With a circuit breaker: recovery never blocks the
   socket reader, because stalling at ~49 beacons/s backs up the TCP receive
   buffer and gets us disconnected by APRS-IS, losing more than the outage.
3. ✅ **`receivers.last_seen` fix.** Uses `received_at`, with a `WHERE` guard so
   an out-of-order beacon cannot rewind a station. Verified live: ages now read
   12–20 seconds instead of 3h14m.
4. ✅ **Future-timestamp clamp.** 60-second tolerance absorbs GPS/host jitter;
   beyond it, `time` clamps to `received_at`, catching the whole >12h class.
5. ✅ **Migration framework.** `db/migrations/` + `schema_migrations` + runner,
   with an advisory lock and checksums. Verified idempotent against the existing
   database and correct from scratch.
6. ✅ **Regression tests.** 37 tests over committed fixtures. Mutation-tested:
   seven deliberate regressions, all caught.
7. ✅ **Logging.** Periodic summaries, not per-beacon — 1,080 beacons produced
   3 log lines. Docker log rotation capped.
8. ✅ **`ogn-stats`.** The portable report. Computes rates over time actually
   spent listening, so a restarted ingester shows as multiple sessions rather
   than a misleadingly low average.

**Next: a genuine 24-hour capture.** That resolves the storage projection, sizes
the disk and backup strategy, and tells us whether a continuous aggregate is
needed for playback. A day of waiting beats a week of building against guesses.

## Phase 1 — Complete the data model (items 1–2 ✅)

1. **`ddb_device_versions`** — SCD-2 table, one row per device version:
   ```sql
   device_id, valid_from, valid_to,        -- valid_to NULL = current
   registration, cn, aircraft_model,
   device_type, tracked, identified, aircraft_type,
   content_hash                             -- cheap change detection
   ```
   Initial load uses `valid_from = '-infinity'` so positions predating the first
   snapshot still resolve.

2. **Rewrite `ogn_device_db_capture.py`** to write to Postgres instead of a file:
   download → stage → diff by hash → close changed versions, open new ones.
   Roughly a few hundred new rows/day instead of 36k. Also fixes the current
   relative-path bug (fails on a fresh clone, since `data/` is gitignored) and
   adds a request timeout.

3. **Fix the `address` overload.** Receiver and weather beacons have no hex
   address and currently write their callsign into `address`, which breaks the
   documented DDB join and fragments `compress_segmentby`. Separate the two
   identifier types.

4. **Ingest hardening** — batch writes on a ~1s window (WAL/fsync pressure, not
   throughput), and a heartbeat the container healthcheck can read.

## Phase 2 — Containerize capture ✅ COMPLETE

`docker compose up -d` is now the whole deployment: Postgres, then migrations as
a one-shot the ingester waits on, then the ingester and a daily device-database
sync. All verified running end to end.

- ✅ **Single image** for every capture command, so they cannot drift apart.
  Runs as a non-root uid. Python is pinned to the interpreter the image ships:
  `requires-python` permitted 3.14, which uv resolved to, and `ogn-parser`
  publishes cp314 wheels only for x86_64 — so an unpinned build failed on arm64
  and would have *silently succeeded* on the x86_64 server, running a different
  Python than local development.
- ✅ **Migrations gate the ingester** via `service_completed_successfully`, so a
  new ingester can never write against an old schema.
- ✅ **Healthcheck on the heartbeat**, verified in all four states: fresh passes,
  10-minute-stale fails, missing fails, and it recovers on its own.
- ✅ **`ddb-sync` daily in-stack.** A failed sync waits an hour instead of
  exiting, since with a restart policy exiting would turn the registry's HTTP 429
  into a tight restart loop against someone else's server.
- ✅ **Postgres bound to 127.0.0.1**, not `0.0.0.0` as before. The published port
  exists for host tools; the API reaches the database over the compose network.
- ✅ **Read-only role** (`ogn_readonly`), created `NOLOGIN` so no password lands
  in git. Verified by `SET ROLE`: reads the hypertable through to its chunks,
  and INSERT, DELETE and CREATE are all denied.
- ✅ APRS filter already config-driven from Phase 0.

## Phase 3 — API ✅ COMPLETE

Built and verified against real captured data. Deployed as its own compose
project (`docker compose -f docker-compose.api.yml -p ogn-app`), joining the
capture network by name.

**`/live` needs no current-state table.** The plan called for a `live_aircraft`
table maintained by the ingester. Measurement made that unnecessary: `DISTINCT
ON (address)` over the `(address, time DESC)` index lets TimescaleDB use a
SkipScan, jumping straight to the newest row per aircraft — 156 aircraft in
**1.1 ms**, 157 index searches, no sequential scan. Cost tracks aircraft count,
not table size, so an extra write per beacon would have bought nothing.

Measured behaviour of the adaptive resolution ladder:

| Range | Buckets | Tracks | Points | Time |
|---|---|---|---|---|
| 10 min | 1s | 180 | 23,535 | 156 ms |
| 45 min | 5s | 217 | 10,078 | 74 ms |
| 4 hours | 15s | 302 | 4,412 | 48 ms |
| 20 hours | 60s | 301 | 1,566 | 36 ms |

The longer range returns *fewer* points — which is the whole point. Gzip takes a
four-hour response from 931 KB to 146 KB.

Privacy filtering is verified against a real opted-out aircraft: address
`631C45` has 104 stored positions and appears in none of `/live`, `/playback` or
`/aircraft/{address}`, while 410 other tracks return normally.

### Original design notes

FastAPI, read-only, owns all SQL.

- `GET /live` — latest position per aircraft. Backed by a small `live_aircraft`
  table the ingester upserts, not a `DISTINCT ON` over the hypertable. Frontend
  polls every 2–5s; websockets are a later upgrade, not a v1 requirement.
- `GET /playback?from&to&bbox&resolution` — the core query. Server-side
  `time_bucket` + `DISTINCT ON (address, bucket)` preferring the strongest signal
  copy, viewport-bounded, with **adaptive resolution** chosen from the range
  length (≤15min → 1s, ≤1h → 5s, ≤6h → 15s, ≤24h → 60s). Non-negotiable: at
  ~29 unique fixes/s, an unbucketed peak hour is ~360k points and a 12-hour range
  is millions. The browser cannot receive raw playback data at this volume.
- `GET /receivers` — ground stations with online/offline from `last_seen`.
- `GET /aircraft/{address}` — identity via the temporal DDB join.

Cross-cutting: flight segmentation via window function on the 10-minute gap;
privacy filtering (drop `tracked=N`, strip identity for `identified=N`, honour
beacon-level `no-tracking`/`stealth`); responses gzipped.

**Continuous aggregates are deliberately deferred.** Build resolution as a
parameter, measure against real data, add a CAGG only if the raw query is too
slow. Pre-optimising here risks materialising the wrong thing.

## Phase 4 — Frontend ✅ COMPLETE

MapLibre GL JS, chosen so the map opens without a Mapbox account or token;
`MAP_STYLE` in `app.js` swaps the basemap, and Mapbox is a near-drop-in if
wanted later. Served by nginx, which also reverse-proxies the API beneath the
same origin — no CORS, and no API hostname baked into the frontend.

Live polling, range playback with scrub and 1×–16× speed, altitude-coloured
heading arrows, five-minute trails, ground stations, and a details panel
carrying altitude, ground speed, heading, climb, type and time-correct identity.

Verified in a browser against live data. Three bugs found and fixed that way,
none of which would have shown up in a unit test:

- The `hidden` attribute only sets `display: none` from the UA stylesheet, so
  the author `display: flex` silently beat it and the playback controls showed
  in live mode.
- `icon-color` only applies to SDF images; the icon was registered as a plain
  raster, so every aircraft rendered white instead of altitude-coloured.
- `refreshReceivers()` ran before the map's `load` event, so `setData` hit an
  undefined source through optional chaining and the ground stations silently
  never appeared.

### Original design notes

Map with ground stations and aircraft; aircraft labels showing altitude, ground
speed, heading, identity. Time-range picker, play bar with scrub, speed multiplier
(1/2/4/8/16×). Prefetch the next window during playback so scrubbing stays smooth.
Live mode toggles to the `/live` poll. Unidentified aircraft — 64% of them, mostly
ADS-B — render as bare hex, visually distinct from identified traffic.

## Phase 5 — Operations

Backups sized against the Phase 0 measurement: `pg_dump -Fc` nightly if the total
stays modest, otherwise `pg_basebackup` + WAL archiving for point-in-time recovery.
Compressed hypertable dump/restore needs verifying rather than assuming. Alerting
on ingest silence and on disk headroom. Revisit retention and the `raw_message`
column once there are real numbers — dropping it reclaims 38% of every row, and by
then the parser mapping will be proven enough not to need the insurance.

---

## Risks

- **Playback at long ranges is the hard part** of this build, and the part most
  likely to need iteration after first contact with real data. A peak hour holds
  ~189k distinct fixes; an unbucketed hour is roughly 19 MB of JSON and a 12-hour
  range is millions of points, so server-side bucketing is not optional.
- **ICAO identity has no good source.** ICAO-addressed traffic is 69% of all rows
  and mostly absent from the OGN device database, which is a glider registry.
  Either accept bare hex for most aircraft or add a separate registry — a scope
  decision, not a bug.
- **Ground station locations are incomplete.** 254 distinct `receiver_name`
  values appear in positions but only 136 rows exist in `receivers`. The likely
  cause is the area filter: a station outside the box never has its own position
  beacon pass the filter, though aircraft it hears inside the box still arrive
  tagged with its name. The map needs to handle receivers with no known location.
- **Beacons arrive up to 12h late.** 323 in a day were late enough that the
  parser's date heuristic placed them in the future; the ingester clamps these.
  Anything depending on `time` being monotonic with arrival is unsafe.
