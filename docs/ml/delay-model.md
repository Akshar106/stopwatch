# Delay model: data

**Goal:** 10, 20 and 30 minutes before a bus or train arrives, predict how late it will be, and compare honestly with the MBTA's own prediction made at the same moment.

**Status:** data pipeline built. Training, serving, monitoring and retraining come next.

## Flow

```text
ingest-tick (every minute)  ->  predictions/…jsonl.gz          what the MBTA predicted, kept 14 days
daily-rollup (04:15 ET)     ->  curated/predictions/…parquet   one row per trip, stop and horizon, kept
build_features (per day)    ->  features/delay/v1/…parquet     training rows, only if every check passes
```

## One training row

A row is a **forecast moment**: a trip, a stop it has not reached, and a time `asof_ts`.

| Group | Columns |
|---|---|
| Schedule | `route_type`, `sched_hour`, `iso_dow`, `sched_remaining_s`, `stop_sequence` |
| This trip | `trip_last_delay_s`, `trip_last_obs_age_s`, `trip_stops_to_go` |
| The route, last 30 min | `route_recent_delay_s`, `route_recent_n` |
| The vehicle ahead | `prev_vehicle_delay_s`, `prev_vehicle_age_s` |
| Normal for this stop and hour | `hist_delay_s`, `hist_stop_n` (previous 14 days, same day type) |
| The MBTA's forecast | `agency_delay_s`, `has_vehicle` |
| Label | `label_delay_s` (or `label_remaining_s`) |

`label_*`, `*_obs_at` and `asof_ts` are never model inputs.

## Two sources of rows

| | `logged` | `backfill` |
|---|---|---|
| Days | from the day prediction logging is deployed | every day already in `curated/arrivals` |
| Forecast moment | the MBTA's prediction reaches 10/20/30 min | the stop is 10/20/30 min away if the trip keeps its current delay |
| MBTA forecast | yes | no, it was never saved |
| Use | final comparison with the MBTA | building and tuning models now |

## No peeking at the future

- Features use `observed_at` (when we learned of an arrival), never `est_arrival` (when it happened). The gap is up to a minute.
- "Normal" delay comes from earlier days only.
- Whole days go to train, validation or test (`forecast/splits.py`), oldest first, with one day dropped between parts.
- Tests rebuild every value with plain Python loops, and rewrite all later arrivals to prove earlier rows do not change.

## Checks before a day is published

Row count, unique rows, label not yet known at `asof_ts`, features from the past, required values, label range, service date, all three horizons present, share of rows with trip state, and (logged) MBTA forecast present. Reports go to `reports/features/`.

## Known limits

- The "actual" arrival is inferred from the MBTA feed, usually from its last prediction before the vehicle arrives ([methodology](../methodology.md)). That could favor the MBTA slightly. Final results should also be reported on `label_method = 'vp_stopped'` rows, where the vehicle was seen at the stop.
- Only stops that were served have a label, so skipped stops and canceled trips are not modeled.
- `backfill` covers only trips already under way.

## Commands

```bash
# Build training rows from days already collected (reads and writes the lake at LAKE_URL)
make features FROM=2026-10-20 TO=2026-12-22 SOURCE=backfill LAKE_URL=s3://<lake bucket>
```
