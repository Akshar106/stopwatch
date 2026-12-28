import { describe, expect, it } from "vitest";
import { inputName, verdict } from "./forecast";

const errors = (mae_s: number | null, agency_mae_s: number | null) => ({
  mae_s,
  agency_mae_s,
  simple_mae_s: null,
  within_60s_pct: null,
  agency_within_60s_pct: null,
});

describe("verdict", () => {
  it("says who was closer, including when it wasn't us", () => {
    expect(verdict(errors(80, 100))).toBe("Stopwatch's error was 20% smaller than the MBTA's.");
    expect(verdict(errors(110, 100))).toBe("Stopwatch's error was 10% larger than the MBTA's.");
  });
  it("calls a small difference a tie", () => {
    expect(verdict(errors(99, 100))).toContain("about equally accurate");
  });
  it("doesn't compare without data", () => {
    expect(verdict(errors(null, 100))).toContain("aren't enough");
    expect(verdict(errors(80, null))).toContain("aren't enough");
  });
});

it("falls back to the raw name for an unknown input", () => {
  expect(inputName("trip_stops_to_go")).toBe("Stops to go");
  expect(inputName("new_thing")).toBe("new_thing");
});
