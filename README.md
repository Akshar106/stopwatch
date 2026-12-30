# LateBy

[![CI](https://github.com/Akshar106/stopwatch/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Akshar106/stopwatch/actions/workflows/ci.yml)

**How late will your bus or train be?** LateBy forecasts delays 10, 20 and 30 minutes ahead for Boston's buses and subway (the MBTA), and shows how reliable every stop has been, hour by hour.

It reads the MBTA's live feed every minute, works out when each vehicle really reached each stop, and learns from that history. It has been running on AWS since October 19, 2026.

**[Live site](https://d17jryznsw1c4l.cloudfront.net)** · **[Today's forecast accuracy](https://d17jryznsw1c4l.cloudfront.net/forecast)** · [How it measures](docs/methodology.md) · [How the model works](docs/ml/delay-model.md)

> Independent and unofficial. Not affiliated with the MBTA.

<table>
  <tr>
    <td width="46%"><img src="docs/images/stop-reliability.png" alt="Harvard station, Red Line toward Ashmont: a heatmap of typical delay by hour for weekdays, Saturdays and Sundays, reaching 13 minutes on weekday mornings, next to delay statistics, a histogram and live arrivals"></td>
    <td width="54%"><img src="docs/images/forecast.png" alt="Delay forecasts page comparing average error: LateBy 151 seconds, MBTA 125 seconds, simple guess 225 seconds"><br><br><img src="docs/images/route-page.png" alt="Red Line page with on-time rate, typical and worst-case delay, and each stop's on-time rate"></td>
  </tr>
</table>

<sub>Real data from the live system, December 30, 2026.</sub>

## Results

**The model's error is 23% lower than the best simple rule.** It was tested on 703,000 forecasts from a week it had never seen (December 22–28, 2026):

| Average error, in seconds | LateBy | Best simple rule | Improvement |
|---|---|---|---|
| **All forecasts** | **129** | 167 | **23%** |
| 10 minutes ahead | 102 | 134 | 24% |
| 20 minutes ahead | 159 | 202 | 21% |
| 30 minutes ahead | 215 | 269 | 20% |

The improvement is between 34 and 42 seconds at 95% confidence. You can check these numbers in the [training run](https://github.com/Akshar106/stopwatch/actions/runs/52566808417) that put this model live.

**The MBTA's own predictions are still better.** On the first live day (December 29, a partial day with 280,000 forecasts), LateBy was off by 151 seconds on average and the MBTA by 125. LateBy's model doesn't use the MBTA's predictions yet. They are now being saved, and the next step is a model that learns to correct them.

**The arrival times it learns from are accurate.** For December 21–27, they matched the MBTA's official subway records with a median difference of 0 seconds, and 90% were within 2 seconds, across 172,000 arrivals. Both come from the same live feed, so this checks LateBy's processing, not the feed itself.

## What riders can do

- **Check a stop:** typical and worst-case delay for every hour of a weekday, Saturday or Sunday, over the last 28 days, with the next arrivals.
- **Compare stops** along a route.
- **Save a commute** with Google sign-in or a one-click demo account.
- **See how far to trust it:** public pages show forecast accuracy, gaps in the data and how everything is measured.

## How it works

```mermaid
flowchart LR
  feed["MBTA live feed"] -- "every minute" --> ingest["Work out arrivals"]
  ingest --> lake[("S3 data lake")]
  lake -- "every minute" --> score["Forecast delays<br/>(LightGBM)"]
  score --> lake
  lake -- "weekly" --> train["Retrain and compare<br/>(GitHub Actions)"]
  train -- "only if clearly better" --> score
  lake -- "nightly" --> publish["Reliability stats and<br/>forecast grading"]
  publish --> web["React site<br/>(CloudFront)"]
  web --> api["FastAPI"] --> pg[("Postgres")]
```

- **Finding arrivals.** The feed lists only upcoming stops and keeps no history. When a stop disappears between two snapshots, the vehicle has served it. Vehicle positions sharpen the time. ([code](backend/src/stopwatch/core/inference/diff.py))
- **No peeking at the future.** Each training row uses only what was known at that moment. Days are split by date, and tests rewrite later arrivals to prove that earlier rows don't change.
- **An honest baseline.** The first comparison showed a 39% improvement, but the simple rule it was up against was too weak. A tougher rule brought that down to 23%, and that is the number reported here.
- **Safe model updates.** A new model goes live only if its error is at least 1% lower, the gain is statistically clear, and no time horizon gets more than 2% worse. Going back takes one command.
- **Graded every night.** Each forecast is compared with what happened and with the MBTA's prediction from the same moment. The page also warns when live data drifts from the training data.
- **Nothing runs when idle.** Everything is serverless, at an estimated cost of under $1.50 a month.

**Built with:** Python, LightGBM, PyTorch, MLflow, DuckDB, FastAPI, PostgreSQL · React, TypeScript · AWS Lambda, S3, CloudFront, Terraform, GitHub Actions

## Run it locally

You need Docker, [uv](https://docs.astral.sh/uv/) and Node 22 or newer.

```bash
make install   # Python and Node dependencies
make dev       # everything, at http://localhost:5173
```

`make demo` runs the same thing offline from recorded data. If port 8000 is taken, use `API_PORT=8010 make dev`. `make help` lists the rest, including tests and model training.

More than 470 automated tests run on every change, from unit tests to full browser tests. To put it on AWS, follow [infra/README.md](infra/README.md).

## Limits

- **Little live history yet.** The model went live on December 29, 2026, and its test week included Christmas. Monitoring already flags 4 of its 17 inputs as different from the training data.
- **Only vehicles already on their way.** Trips that haven't started, and canceled or skipped stops, aren't forecast.
- **No weather, events or service alerts** in the model.
- **No real users yet.**

## Repository

```text
backend/    Python: feed ingest, arrival detection, forecasting, API, jobs
frontend/   React and TypeScript site
infra/      Terraform for AWS
docs/       Methodology, model, architecture, decisions
```

LateBy was built under the name Stopwatch, so the repository, Python package and AWS resources still use it.

Built with AI coding assistance. The results above come from the live system and its training runs. [MIT licensed](LICENSE).
