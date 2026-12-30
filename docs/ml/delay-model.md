# Delay model

**Goal:** 10, 20 and 30 minutes before a bus or train arrives, predict how late it will be, and compare honestly with the MBTA's own prediction from the same moment.

**Status:** live since December 29, 2026. On its test week (December 22–28) the average error was 129 s, against 167 s for the best simple rule. On its first, partial live day it was 151 s, against 125 s for the MBTA. The model learned from `backfill` rows, so it does not use the MBTA's forecast yet.

## How it fits together

```mermaid
flowchart LR
  feed["MBTA feed<br/>every minute"] --> ingest["ingest-tick"]
  ingest --> logs[("S3: arrivals +<br/>MBTA predictions")]
  logs --> score["forecast-score<br/>(container, every minute)"]
  model[("live model")] --> score
  score --> fc[("S3: forecasts")]
  logs --> rollup["daily-rollup"] --> curated[("curated Parquet")]
  curated --> nightly["forecast-nightly<br/>grade + drift"]
  fc --> nightly --> page["public /forecast page"]
  curated --> train["weekly training<br/>GitHub Actions"]
  train -- "only if clearly better" --> model
```

| Part | Code |
|---|---|
| Save MBTA predictions | `core/inference/horizons.py`, `ingest/tick.py` |
| Training rows, checks, splits | `forecast/features.py`, `checks.py`, `splits.py` |
| Models and training | `forecast/training.py`, `model.py`, `jobs/train_delay.py` |
| Comparison and go-live rule | `forecast/evaluate.py` |
| Versions, go-live, rollback | `forecast/registry.py` |
| Live scoring | `forecast/live.py`, `jobs/forecast_score.py` |
| Grading and drift | `forecast/monitor.py`, `jobs/forecast_nightly.py` |

## One training row

A row is a **forecast moment**: a trip, a stop it has not reached, and a time `asof_ts`.

| Group | Columns |
|---|---|
| Schedule | `horizon_s`, `route_id`, `route_type`, `direction_id`, `sched_hour`, `iso_dow`, `sched_remaining_s`, `stop_sequence` |
| This trip | `trip_last_delay_s`, `trip_last_obs_age_s`, `trip_stops_to_go` |
| The route, last 30 min | `route_recent_delay_s`, `route_recent_n` |
| The vehicle ahead | `prev_vehicle_delay_s`, `prev_vehicle_age_s` |
| Normal for this stop and hour | `hist_delay_s`, `hist_stop_n` (previous 14 days, same day type) |
| The MBTA's forecast | `agency_delay_s`, `has_vehicle` |
| Label | `label_delay_s` |

**Two sources of rows**

| | `logged` | `backfill` |
|---|---|---|
| Days | from the day prediction logging is deployed | every day already in `curated/arrivals` |
| Forecast moment | the MBTA's prediction reaches 10/20/30 min | the stop is 10/20/30 min away if the trip keeps its current delay |
| MBTA forecast | yes | no, it was never saved |
| Use | final comparison with the MBTA | a first model now, before there are enough logged days |

## No peeking at the future

- Features use `observed_at` (when we learned of an arrival), never `est_arrival` (when it happened). The gap is up to a minute.
- "Normal" delay comes from earlier days only.
- Whole days go to train, validation or test, oldest first, with one day dropped between parts.
- Tests rebuild every value with plain Python loops, and rewrite all later arrivals to prove earlier rows do not change.
- `make check-model` counts rows that break these rules and shows the gain for each kind of trip, against the best simple guess.

## Models

Five simple forecasts set the bar: *on schedule*, *usual delay here*, *keeps its current delay*, *stays late if late, on time if early*, and *best rule* (the fourth for a vehicle waiting at its first stop, the third for one under way). Then:

- **LightGBM:** gradient-boosted trees, L1 loss, early stopping on validation days.
- **Neural network (PyTorch):** two hidden layers plus an embedding per route, L1 loss.

Both learn a **correction** to a base forecast instead of the delay itself. The base is the trip's current delay, or the MBTA's forecast when the model may use it. With logged rows each model is trained both ways, which answers two questions: can we do it without the MBTA, and can we improve on it?

Every model and baseline is logged to MLflow (`make mlflow`).

## Judging a model

- **Mean absolute error**, in seconds. "Off by 74 seconds on average" needs no explaining, and one very late bus does not dominate it.
- The best model is picked on **validation** days. The **test** days are used only to report and for the go-live decision.
- Confidence intervals resample **whole days**. Thousands of rows from one snowy morning are close to one observation.

**Go-live rule** (`promotion_gate`), on the most recent week:

1. at least 1% lower error than the live model (or than the best simple forecast, if nothing is live);
2. the 95% interval of the gain is above zero;
3. no horizon gets more than 2% worse.

## Live scoring

`forecast-score` runs every minute, reads the new arrivals and MBTA predictions, updates a small state object and writes a forecast for each new forecast moment.

The training features are computed in SQL over whole days, the live ones in Python minute by minute. `tests/forecast/test_live_and_training.py` runs a full simulated day through both and requires **identical** values.

If minutes are missed, the next run works through them. The model is stored as data, so going live or rolling back never needs a deploy.

## Monitoring

Every night `forecast-nightly` grades yesterday and publishes the [/forecast](../../frontend/src/features/forecast/ForecastPage.tsx) page:

| Check | Flagged when |
|---|---|
| Error vs the simple forecast (7 days) | worse: status "problem" |
| Error vs the error before go-live | more than 25% higher |
| Input drift (population stability index) | above 0.25 for any input except hour and day of week |
| Share of expected forecasts made | below 80% |
| Time from MBTA update to forecast, 95th percentile | above 180 s |

## Known limits

- The "actual" arrival is inferred from the MBTA feed, usually from its last prediction before the vehicle arrives ([methodology](../methodology.md)). That could favor the MBTA slightly, so results are also reported for arrivals confirmed by a vehicle position (`seen_at_stop`).
- Only stops that were served have a label, so skipped stops and canceled trips are not modeled.
- A model trained on `backfill` rows has only seen trips already under way, so it does not forecast trips that have not left.
- No weather, events or service alerts yet.
