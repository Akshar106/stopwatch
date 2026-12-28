# Running the delay model

Everything is off until `FORECAST_ENABLED=true`. Prediction logging and its nightly compaction are the exception: they start with the next deploy.

## Turn it on (staging)

1. **AWS roles and image repository** (once): `make bootstrap GITHUB_REPO=<owner/repo> OWNER=<you>`
2. **GitHub** → Settings:
   - Repository variable `FORECAST_ENABLED` = `true`
   - New environment `staging-train` with variables `AWS_TRAIN_ROLE_ARN` (bootstrap output `train_role_arns`) and `LAKE_URL` (`s3://<lake bucket>`)
3. **Deploy**: merge to `main`. The workflow builds the scoring image, creates the two functions and starts their schedules. Scoring does nothing until a model is live.
4. **First model**: Actions → *Train delay model* → Run workflow. Until there are 28 logged days it trains on `backfill` rows. The run page shows the comparison table and whether the model went live.

## Everyday commands

```bash
make features FROM=2026-10-20 TO=2026-12-22 SOURCE=backfill LAKE_URL=s3://<lake>
make train LAKE_URL=s3://<lake>               # train and compare; add PROMOTE=1 to go live if it passes
make mlflow LAKE_URL=s3://<lake>              # browse all runs at http://localhost:5000
make model-rollback LAKE_URL=s3://<lake>      # previous model live again, effective within a minute
```

## When something is wrong

| Symptom | Look at | Do |
|---|---|---|
| Page says "Not reliable right now" | which days and horizons got worse on `/forecast` | `make model-rollback`; if the previous model is no better, the inputs changed: retrain |
| "Inputs look different from the training data" | the drift table | expected after a schedule change or a storm; retrain once a week of new days exists |
| Few forecasts made | `/aws/lambda/stopwatch-staging-forecast-score` logs | check that ingest is healthy and that last night's `forecast-nightly` wrote the history table |
| No new day on the page | `forecast-nightly` logs, then `daily-rollup` logs | re-run: invoke `forecast-nightly` with `{"date": "YYYY-MM-DD"}` |

## Cost

About $0.30–0.60 a month on top of the current bill: S3 writes for predictions (≈ $0.22) and forecasts (≈ $0.22), and image storage (≈ $0.05 per stored version). Compute should stay inside Lambda's always-free allowance, and GitHub Actions is free for public repositories.
