import { Link } from "react-router";
import { ChartFigure, ForecastErrorChart } from "../../components/charts";
import { ErrorState, Skeleton } from "../../components/States";
import { FORECAST_STATUS_LABEL, inputName, verdict } from "../../lib/forecast";
import {
  formatCount,
  formatDate,
  formatDateTime,
  formatPct,
  formatRelative,
  plural,
} from "../../lib/format";
import { useNow, usePageTitle } from "../../lib/hooks";
import { useForecastReport, useManifest } from "../../lib/queries";
import type { AgencyManifest, ForecastErrors, ForecastReport } from "../../lib/types";
import styles from "../health/HealthPage.module.css";

const STATUS_STYLE = { ok: styles.ok, watch: styles.degraded, problem: styles.stale } as const;
const STATUS_ICON = { ok: "✓", watch: "!", problem: "✕" } as const;

const seconds = (s: number | null) => (s == null ? "—" : `${Math.round(s)} s`);

export default function ForecastPage() {
  usePageTitle("Delay forecasts");
  const manifest = useManifest();
  return (
    <>
      <h1>Delay forecasts</h1>
      <p className="muted">
        Stopwatch predicts how late each bus and train will be 10, 20 and 30 minutes before it
        arrives. Every night it checks those predictions against what actually happened, next to the
        MBTA’s own prediction from the same moment.
      </p>
      {manifest.isPending && <Skeleton height="54rem" label="Loading forecast results…" />}
      {manifest.error && (
        <ErrorState
          title="Couldn't load forecast results"
          error={manifest.error}
          onRetry={() => void manifest.refetch()}
        />
      )}
      {manifest.data?.agencies.map((agency) => (
        <AgencyForecast key={agency.id} agency={agency} />
      ))}
    </>
  );
}

function AgencyForecast({ agency }: { agency: AgencyManifest }) {
  const report = useForecastReport(agency.id);
  return (
    <section className="section" aria-labelledby={`forecast-${agency.id}`}>
      <div className="section-header">
        <h2 id={`forecast-${agency.id}`}>{agency.name}</h2>
        {report.data && (
          <span className={`${styles.status} ${STATUS_STYLE[report.data.status]}`}>
            <span aria-hidden="true" className={styles.statusIcon}>
              {STATUS_ICON[report.data.status]}
            </span>
            {FORECAST_STATUS_LABEL[report.data.status]}
          </span>
        )}
      </div>
      {report.isPending && <Skeleton height="48rem" label={`Loading ${agency.name} results`} />}
      {report.error && (
        <ErrorState
          title="Forecast results unavailable"
          error={report.error}
          onRetry={() => void report.refetch()}
        />
      )}
      {report.data === null && (
        <p className="muted">
          No forecasts have been graded yet. Results appear here the morning after the model’s first
          full day. Until then, see <Link to="/health">data health</Link>.
        </p>
      )}
      {report.data && <Results report={report.data} />}
    </section>
  );
}

function Results({ report }: { report: ForecastReport }) {
  const now = useNow(60_000);
  const { recent, days, model } = report;
  const latest = days[days.length - 1];
  const drift = Object.entries(report.drift).slice(0, 6);

  return (
    <>
      <div className="card">
        <p>
          <strong>{verdict(recent)}</strong> Based on {formatCount(recent.n)} forecasts over the
          last {plural(recent.days, "day")}.
        </p>
        <dl className="stat-grid">
          <div className="stat">
            <dt>Stopwatch, average error</dt>
            <dd>
              {seconds(recent.mae_s)}
              <span className="sub">{formatPct(recent.within_60s_pct)} within a minute</span>
            </dd>
          </div>
          <div className="stat">
            <dt>MBTA, average error</dt>
            <dd>
              {seconds(recent.agency_mae_s)}
              <span className="sub">{formatPct(recent.agency_within_60s_pct)} within a minute</span>
            </dd>
          </div>
          <div className="stat">
            <dt>Simple guess, average error</dt>
            <dd>
              {seconds(recent.simple_mae_s)}
              <span className="sub">“it stays as late as it is now”</span>
            </dd>
          </div>
          <div className="stat">
            <dt>Time to make a forecast</dt>
            <dd>
              {latest?.age_p95_s != null ? `${latest.age_p95_s} s` : "—"}
              <span className="sub">95% are ready this soon after the MBTA’s update</span>
            </dd>
          </div>
        </dl>
        {report.findings.length > 0 && (
          <ul>
            {report.findings.map((f) => (
              <li key={f.text}>{f.text}</li>
            ))}
          </ul>
        )}
      </div>

      <h3 className={styles.subheading}>By how far ahead</h3>
      <div className="table-scroll">
        <table className="data-table">
          <caption className="visually-hidden">Average error by how far ahead, last 7 days</caption>
          <thead>
            <tr>
              <th scope="col">Made</th>
              <th scope="col">Stopwatch</th>
              <th scope="col">MBTA</th>
              <th scope="col">Simple guess</th>
            </tr>
          </thead>
          <tbody>
            {Object.entries(recent.by_horizon).map(([h, e]: [string, ForecastErrors]) => (
              <tr key={h}>
                <th scope="row">{Number(h) / 60} minutes before</th>
                <td>{seconds(e.mae_s)}</td>
                <td>{seconds(e.agency_mae_s)}</td>
                <td>{seconds(e.simple_mae_s)}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      <h3 className={styles.subheading}>Day by day</h3>
      <div className="card">
        <ChartFigure
          title="Average forecast error each service day"
          description="Lower is better. Both lines are graded on the same arrivals."
          height="250px"
          table={
            <table className="data-table">
              <thead>
                <tr>
                  <th scope="col">Service date</th>
                  <th scope="col">Stopwatch</th>
                  <th scope="col">MBTA</th>
                  <th scope="col">Forecasts</th>
                </tr>
              </thead>
              <tbody>
                {days.map((d) => (
                  <tr key={d.service_date}>
                    <th scope="row">{formatDate(d.service_date)}</th>
                    <td>{seconds(d.mae_s)}</td>
                    <td>{seconds(d.agency_mae_s)}</td>
                    <td>{formatCount(d.n)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          }
        >
          <ForecastErrorChart days={days} />
        </ChartFigure>
      </div>

      <h3 className={styles.subheading}>Has anything changed since training?</h3>
      <p className="muted">
        A model is only as good as its match with today. This compares yesterday’s conditions with
        the days the model learned from. Above {report.drift_limit} means a real change.
      </p>
      <div className="table-scroll">
        <table className="data-table">
          <caption className="visually-hidden">Inputs that changed most since training</caption>
          <thead>
            <tr>
              <th scope="col">Input</th>
              <th scope="col">Change</th>
            </tr>
          </thead>
          <tbody>
            {drift.map(([name, value]) => (
              <tr key={name}>
                <th scope="row">{inputName(name)}</th>
                <td>
                  {value.toFixed(2)}
                  {value > report.drift_limit && <strong> (changed)</strong>}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {model && (
        <p className="small muted">
          Model <code>{model.version}</code>, live since {formatDateTime(model.live_since)}, trained
          on days up to {formatDate(model.trained_through)}. Results updated{" "}
          {formatRelative(report.generated_at, now)}.{" "}
          <Link to="/about/methodology">How arrivals are measured</Link>
        </p>
      )}
    </>
  );
}
