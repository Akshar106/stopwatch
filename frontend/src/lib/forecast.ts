import type { ForecastErrors, ForecastReport } from "./types";

export const FORECAST_STATUS_LABEL: Record<ForecastReport["status"], string> = {
  ok: "Working normally",
  watch: "Needs a look",
  problem: "Not reliable right now",
};

/** One honest sentence about who was closer. Differences under 2% are called a tie. */
export function verdict(e: ForecastErrors): string {
  if (e.mae_s == null || e.agency_mae_s == null || e.agency_mae_s === 0) {
    return "There aren't enough graded forecasts to compare yet.";
  }
  const pct = Math.round((100 * Math.abs(e.agency_mae_s - e.mae_s)) / e.agency_mae_s);
  if (pct < 2) return "Stopwatch and the MBTA were about equally accurate.";
  return e.mae_s < e.agency_mae_s
    ? `Stopwatch's error was ${pct}% smaller than the MBTA's.`
    : `Stopwatch's error was ${pct}% larger than the MBTA's.`;
}

const INPUT_NAMES: Record<string, string> = {
  trip_last_delay_s: "This trip's delay so far",
  trip_last_obs_age_s: "Time since the trip was last seen",
  trip_stops_to_go: "Stops to go",
  route_recent_delay_s: "Recent delay on the route",
  route_recent_n: "Recent arrivals on the route",
  prev_vehicle_delay_s: "Delay of the vehicle ahead",
  prev_vehicle_age_s: "Time since the vehicle ahead",
  hist_delay_s: "Usual delay at this stop and hour",
  hist_stop_n: "Amount of history",
  agency_delay_s: "The MBTA's own forecast",
  has_vehicle: "Vehicle assigned",
  sched_remaining_s: "Scheduled time to arrival",
  sched_hour: "Hour of day",
  iso_dow: "Day of week",
  stop_sequence: "Position along the route",
  horizon_s: "How far ahead",
  route_type: "Bus, subway or light rail",
  direction_id: "Direction",
};

export const inputName = (key: string): string => INPUT_NAMES[key] ?? key;
