# Live scoring service (Lambda container image): stopwatch.jobs.forecast_score, once a minute.
#
# A container rather than a zip because LightGBM needs the system library libgomp, which the zip runtime
# does not have. PyTorch and MLflow are training-only and are not installed.
#
#   docker build -f backend/forecast.Dockerfile --platform linux/amd64 -t stopwatch-forecast backend
FROM ghcr.io/astral-sh/uv:0.12.22 AS uv

FROM public.ecr.aws/lambda/python:3.13
COPY --from=uv /uv /usr/local/bin/uv
RUN dnf install -y libgomp && dnf clean all

COPY pyproject.toml uv.lock ./
RUN uv export --frozen --no-dev --no-hashes --no-emit-project --extra forecast --output-file /tmp/requirements.txt --quiet \
    && uv pip install --system --no-cache --only-binary=:all: --target "${LAMBDA_TASK_ROOT}" -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt /usr/local/bin/uv

COPY src/stopwatch "${LAMBDA_TASK_ROOT}/stopwatch"
# Fail the build, not the first run, if a library is missing.
RUN python -c "import lightgbm, duckdb, stopwatch.jobs.forecast_score"

CMD ["stopwatch.jobs.forecast_score.handler"]
