import * as Plot from "@observablehq/plot";
import type { ForecastDay } from "../../lib/types";
import { usePlot } from "./usePlot";

const SERIES = [
  { key: "mae_s", label: "Stopwatch", color: "#2f7fd6" },
  { key: "agency_mae_s", label: "MBTA", color: "#d4542a" },
] as const;

/** Average forecast error per service day: Stopwatch against the MBTA, on the same arrivals. */
export default function ForecastErrorChart({ days }: { days: ForecastDay[] }) {
  const ref = usePlot(
    (width) => {
      const data = days.flatMap((d) =>
        SERIES.flatMap((s) => {
          const seconds = d[s.key];
          return seconds == null
            ? []
            : [{ date: new Date(`${d.service_date}T00:00:00Z`), seconds, series: s.label }];
        }),
      );
      return Plot.plot({
        width,
        height: 220,
        marginLeft: 44,
        ariaLabel: "Average forecast error per day in seconds, Stopwatch and MBTA",
        style: { fontSize: "12px", background: "transparent" },
        x: {
          type: "utc",
          label: null,
          inset: 12,
          tickFormat: "%b %d",
          ticks: Math.min(8, Math.floor(width / 80)),
        },
        y: { label: "Average error (s)", grid: true, nice: true, zero: true },
        color: {
          domain: SERIES.map((s) => s.label),
          range: SERIES.map((s) => s.color),
          legend: true,
        },
        marks: [
          Plot.lineY(data, { x: "date", y: "seconds", stroke: "series", strokeWidth: 2 }),
          Plot.dot(data, { x: "date", y: "seconds", fill: "series", r: 3 }),
          Plot.tip(
            data,
            Plot.pointerX({
              x: "date",
              y: "seconds",
              title: (d: { date: Date; seconds: number; series: string }) =>
                `${d.date.toISOString().slice(0, 10)}\n${d.series}: off by ${d.seconds.toFixed(0)} s on average`,
            }),
          ),
        ],
      });
    },
    [days],
  );
  return <div ref={ref} className="chart-mount" />;
}
