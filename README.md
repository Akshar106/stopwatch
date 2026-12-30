# Transit Delay Forecasting

**Live delay forecasts and stop-level reliability for Boston's MBTA.** The project (code name *Stopwatch*) reads the MBTA's real-time feed every minute, works out when each bus and train really reached each stop, and uses that history to do two things: show how reliable *your* stop is at *your* time, and forecast how late each vehicle will be **10, 20 and 30 minutes ahead**. It runs 24/7 on a scale-to-zero AWS pipeline, with no always-on servers.

> Independent, unofficial estimates. Not affiliated with the MBTA.

**Headline result:** on a week of trips the model had never seen (1.7M forecasts, Dec 21-27 2026), mean error was **127 s against 164 s** for the best simple rule, **23% lower**, with zero test rows using future information. See [Delay forecasts](#delay-forecasts).

**Status (2026-12-30):** the pipeline and website run on AWS **staging** at **https://d17jryznsw1c4l.cloudfront.net**, collecting the feed every minute since 2026-10-19. The forecasting model went live on staging on 2026-12-29. Prod is not deployed.

## What it does

- **Search any stop**, or find stops near you. Location is computed in the browser and never sent anywhere.
- **Reliability heatmap** by day type × hour: typical (median) and worst-case (p90) delay, % on time (−1 to +5 min), cancellations, and excess wait time on frequent routes. Every cell shows its sample size, and thin cells say "not enough data".
- **Live panel:** the next arrivals, fetched by the browser straight from the MBTA's public API.
- **Saved commutes** (Google sign-in or a 24-hour demo account) with a personal summary for your days and time window.
- *Optional:* **push alerts** when your bus is predicted late or canceled.
- *Optional:* **Ask Stopwatch**, plain-English questions answered only from computed data via Groq (`openai/gpt-oss-120b`; Groq's free plan works), with a hard monthly spend cap.
- **Delay forecasts:** a live model predicts delay 10, 20 and 30 minutes ahead for vehicles already on their trip, graded every night on a public `/forecast` page.
- **Public data-health page:** feed freshness, collection gaps, and daily coverage.

## Screenshots

These are real screenshots, not mockups. They were captured on **2026-10-19** from this repository running locally against the **live MBTA feed** (`npm run screenshots` in `frontend/` reproduces them against any running instance). At capture time Stopwatch had about 2.5 hours of collected data. That is why most heatmap cells say "not enough data" and pages carry a low-confidence banner instead of guessing. The health page also shows the overnight gap while the laptop worker was switched off.

<table>
  <tr>
    <td width="50%"><img src="docs/images/home-search.png" alt="Home page with stop search results for Harvard, showing station and bus stops with route badges"><br><sub><b>Search:</b> ~7,400 stops searched in the browser. "Near me" never sends your location anywhere.</sub></td>
    <td width="50%"><img src="docs/images/route-page.png" alt="Red Line route page with on-time rate, typical and worst-case delay, and per-stop reliability bars"><br><sub><b>Route page:</b> on-time %, typical (median) and worst-case (p90) delay, per-stop bars, and the sample size.</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/stop-reliability.png" alt="Stop page heatmap by day type and hour, a selected cell with delay statistics and a histogram, and the live arrivals panel"><br><sub><b>Stop page:</b> day × hour heatmap. The selected cell shows p50/p90, % on time, excess wait time and a delay histogram. Thin cells say "not enough data". Below is the live panel from the MBTA API.</sub></td>
    <td width="50%"><img src="docs/images/commute-summary.png" alt="Saved commute card with approximate typical and worst-case delay, on-time percentage and number of arrivals"><br><sub><b>Saved commute</b> (demo account): a personal summary computed in the browser from public data, labeled as approximate.</sub></td>
  </tr>
  <tr>
    <td width="50%"><img src="docs/images/data-health.png" alt="Data health page showing operational status, last collection time, feed age, collections in the last hour, gaps and coverage"><br><sub><b>Data health:</b> live collection status, gaps (here, the overnight laptop gap) and daily coverage. It's public so anyone can judge how far to trust the numbers.</sub></td>
    <td width="50%" align="center"><img src="docs/images/mobile-stop.png" alt="Stop page on a phone-sized screen" width="260"><br><sub><b>Mobile:</b> the same stop page at phone width.</sub></td>
  </tr>
</table>

## Pipeline measurements

These numbers are from **one evening of live data (2026-10-18)** on a laptop, taken when the pipeline was first built. Treat them as early, not steady state. Forecast results are in the next section.

| What | Value |
|---|---|
| Live ingest ticks (one per minute) | ~100 run, **0 failed**; p50 0.54 s, p95 0.62 s per tick |
| Arrivals inferred per minute (Sunday evening) | ~240 |
| Arrivals that join the published schedule (trip + stop sequence) | 96% (the rest are subway trips the MBTA adds on the fly) |
| Agreement with MBTA's official LAMP subway arrival times | median 0 s, p90 2 s, over 2,811 matched arrivals ¹ |
| Static schedule import (3.08M stop times → Parquet + Postgres catalog) | ~10 s |
| Daily rollup for a partial day (26k arrivals → 165 route files) | ~3 s |
| Initial JS (gzip) | 124.6 KB (budget 200 KB) |
| Tests | Backend unit, property-based, golden-replay, integration and API authorization-matrix tests; frontend unit tests; Playwright E2E with axe accessibility checks |
| Estimated AWS cost when deployed | ≈ $0.77/month ([cost model](docs/04-architecture.md#101-cost-estimate-prod-steady-state-after-any-credits)) |

¹ LAMP is computed by the MBTA from the same real-time feeds. Agreement shows that polling once a minute and inferring arrivals from disappearing predictions loses essentially nothing compared with the agency's own processing. It does **not** independently prove the feed is accurate.

A real-data finding worth reading: [feed-notes.md](docs/feed-notes.md). About 18% of the MBTA's stop updates are marked SKIPPED, but 86% of those belong to placeholder trips published up to a day ahead. The pipeline only records a skip once it is confirmed.

## How it works

```mermaid
flowchart LR
  feed["MBTA GTFS-Realtime<br/>(every minute)"] --> ingest["λ ingest-tick<br/>diff snapshots → arrivals"]
  ingest --> lake[("S3 lake<br/>events, state")]
  lake --> rollup["λ daily-rollup<br/>DuckDB over Parquet"]
  sched["Static GTFS"] --> import["λ schedule-import"] --> lake
  rollup --> site[("S3 site<br/>immutable JSON builds")]
  site --> cdn["CloudFront"] --> browser["React app"]
  browser --> api["λ API (FastAPI)"] --> pg[("Neon Postgres<br/>accounts, commutes")]
  browser -. "live panel" .-> mbta["MBTA v3 API"]
```

- **Arrival inference:** the feed only lists *future* stops. When a stop's prediction disappears between two snapshots, the vehicle served it. Vehicle positions refine the estimate. Every arrival carries a method and a confidence level. See [methodology](docs/methodology.md) and [`core/inference/diff.py`](backend/src/stopwatch/core/inference/diff.py).
- **Modular monolith:** one Python codebase with enforced layers (`import-linter`): a pure core with no I/O, then platform adapters, the catalog, ingest, feature modules, and entry points. It is deployed as several Lambda functions in two packages.
- **$0 when idle:** no always-on servers, no NAT, no RDS. The per-minute path never touches Postgres, so the free-tier database can sleep.
- **Trustworthy publishing:** a data-quality gate runs before each atomic manifest swap, and rollback is one command.

Design docs: [architecture](docs/04-architecture.md) · [security & reliability](docs/05-security-reliability.md) · [testing & operations](docs/06-quality-operations.md) · [interface contracts](docs/contracts.md) · [ADRs](docs/adr/README.md)

## Delay forecasts

A model predicts how late each bus and train will be when it reaches a stop, 10, 20 and 30 minutes ahead. It learns from the arrival history the pipeline collects, is graded every night against what happened, and retrains itself weekly.

**Results** (test week Dec 21-27 2026, never seen in training; mean absolute error in seconds):

| | Model | Best simple rule | Less error |
|---|---|---|---|
| **All forecasts (1.73M)** | **127** | 164 | **22.6%** |
| 10 minutes ahead | 100 | 133 | 24.7% |
| 20 minutes ahead | 155 | 197 | 21.1% |
| 30 minutes ahead | 207 | 258 | 19.7% |
| Bus / subway / light rail | 132 / 77 / 119 | 172 / 94 / 140 | 23.5% / 18.3% / 15.6% |

The model beat the best simple rule on all seven test days (19% to 24%). A separate weekly training run on GitHub Actions gave the same 22.6% gain. The 95% interval for the gain is 33 to 41 seconds. LightGBM and the PyTorch network finished nearly tied; LightGBM is live because it scored slightly better on validation days.

- **Data:** 19.1M training rows built from 69 full days. Training used 5.5M sampled rows from 55 days.
- **Features (17):** schedule (route, stop, hour, day, horizon), the trip's last known delay and how many stops remain, the route's average delay over the last 30 minutes, the vehicle ahead, and the usual delay at that stop and hour over the last 14 days.
- **No peeking at the future:** features are point-in-time, days are split by date with one day dropped between parts, and a check over all 1.7M test rows found **zero** that used future information. Training and live features are tested to be identical on a full simulated day.
- **Baselines:** five simple rules, including *keeps its current delay*. The first comparison made the model look 35-39% better, because the baselines were too weak; the *best rule* baseline brought the honest gain to 23%.
- **Models:** LightGBM and a small PyTorch network, both learning a correction to a base forecast. Every run is tracked in MLflow.
- **Serving:** a container on AWS Lambda makes about 350 forecasts in about 1.1 s for each new minute of data.
- **Monitoring:** nightly grading, input drift (PSI), forecast coverage and timing, published on `/forecast`.
- **Retraining:** weekly in GitHub Actions. A new model goes live only if it is at least 1% better than the live one, the 95% interval of the gain is above zero, and no horizon gets more than 2% worse. Rollback is one command.

**What this does not claim:** it is not shown to beat the MBTA's own predictions (that comparison starts 2026-12-30; the MBTA may win, since it knows where each vehicle is right now). The test week included Christmas. The model only forecasts vehicles already on their trip, and does not use weather, events or service alerts. There are no user numbers yet.

Details: [delay model](docs/ml/delay-model.md) · [running it](docs/ml/operations.md)

## Run it locally

Requirements: Docker, [uv](https://docs.astral.sh/uv/), and Node 22+.

```bash
make install   # backend (uv) + frontend (npm) dependencies
make dev       # Postgres, migrations, API, live worker and web at http://localhost:5173
```

```bash
make demo      # same stack, but the worker replays recorded MBTA snapshots (works offline)
```

If port 8000 is taken on your machine, run `API_PORT=8010 make dev` (the web app still talks to the API inside Docker). The worker imports the MBTA schedule on first start (~10 s), ingests every minute, and publishes a "today so far" build every 15 minutes. Sign in with **Try a demo account**. Google sign-in needs `GOOGLE_CLIENT_ID`/`GOOGLE_CLIENT_SECRET` in `.env` (see `.env.example`).

Useful targets (`make help` lists all of them):

| Target | Does |
|---|---|
| `make test` | All backend tests with coverage (needs `make db`) |
| `make lint` / `make typecheck` | Ruff, module-boundary contracts, mypy (strict on the core) |
| `make ingest-once` / `make rollup DATE=…` | Run one pipeline step on the host |
| `make replay DIR=backend/tests/fixtures/rt_snapshots/sample` | Replay recorded snapshots through inference |
| `make verify-db` | Smoke-check a database (restore drills) |

For the frontend, run `npm test`, `npm run test:e2e` and `npm run build` in `frontend/`. `npm run dev:mock` runs the UI with no backend.

## Deploy to AWS

Everything is Terraform under [`infra/`](infra/). A GitHub Actions pipeline builds once, deploys to staging, runs smoke tests, and promotes to prod behind a manual approval. One-time setup:

1. **AWS account:** MFA on root and an admin user. Run `make bootstrap GITHUB_REPO=<owner/repo> OWNER=<you>`, which creates the Terraform state bucket and the GitHub OIDC deploy roles. Ask AWS to raise the Lambda concurrency quota: new accounts allow 10, and each environment reserves 17 (until it's approved, deploy with `reserve_concurrency = false`; see [`infra/README.md`](infra/README.md)).
2. **Neon:** create a free project with an owner role and an app role, then run the migrations (`make migrate-cloud ENV=staging`).
3. **Google OAuth client:** redirect URI `https://<your-cloudfront-domain>/api/v1/auth/callback`.
4. **Infrastructure:** `make up ENV=staging`, then set the SSM parameters (`database_url`, `session_secret`, OAuth, and optionally VAPID keys and a Groq API key) with `aws ssm put-parameter --overwrite`. Terraform creates them as `unset`, so these secrets never enter its state (the CloudFront origin secret is the one documented exception). CI needs repository variables and environments; [`infra/README.md`](infra/README.md) lists them.
5. **Alerts:** confirm the SNS email subscription. Budgets alert at $1 actual and $5 forecast.

`make down ENV=staging` removes everything again. Prod refuses to destroy data unless `ALLOW_DATA_DESTROY=1` is set. Details: [06 §4](docs/06-quality-operations.md#4-infrastructure-as-code-terraform).

## Known limitations

- **60-second polling:** arrival times are inferred at minute granularity. The LAMP comparison above suggests little precision is lost.
- **Coverage builds over time:** the published window is 28 days, so a fresh deployment starts thin and every view says so.
- **Unofficial estimates:** delays are measured against the published schedule. Trips the MBTA adds on the fly appear as arrivals but not in delay statistics.
- **Single region, no sub-minute freshness:** a deliberate cost tradeoff ([ADR-003](docs/adr/0003-poll-feeds-every-60-seconds.md)).
- **Forecast scope:** vehicles already on their trip only, and one unusual test week (Christmas). Weather, events and alerts are not used yet.
- **Real users:** none yet.

## Repository

```text
backend/    Python 3.13: core (pure), platform adapters, ingest, rollups, API, jobs, tests
frontend/   React + TypeScript + Vite app, Vitest + Playwright
infra/      Terraform: bootstrap, modules, staging/prod envs
docs/       Product spec, design, contracts, ADRs, methodology, privacy, feed notes
evals/      Ask Stopwatch eval set and cost-capped runner
scripts/    Lambda packaging, fixture recording, backups, dev helpers
```

Built with AI coding assistance. Every result above was checked independently: by tests, by comparison with live MBTA data and LAMP, or by hand.

License: [MIT](LICENSE).
