import { describe, it, expect, beforeEach } from "vitest";
import { setAppTz, hourOfDayInTz, utcHhmmToTz } from "./tz";

// Asia/Kolkata is UTC+5:30 year-round (no DST), so these assertions are deterministic.
describe("tz load-time helpers", () => {
  beforeEach(() => setAppTz("Asia/Kolkata"));

  it("hourOfDayInTz converts a UTC instant to local hour-of-day", () => {
    expect(hourOfDayInTz(new Date("2026-06-01T13:30:00Z"))).toBeCloseTo(19.0, 5); // 13:30 + 5:30
  });

  it("hourOfDayInTz wraps past midnight", () => {
    expect(hourOfDayInTz(new Date("2026-06-01T20:00:00Z"))).toBeCloseTo(1.5, 5); // 01:30 next day
  });

  it("utcHhmmToTz shifts a UTC wall-clock time into the tz", () => {
    expect(utcHhmmToTz("13:30")).toBe("19:00");
    expect(utcHhmmToTz("22:45")).toBe("04:15"); // wraps to next day
  });

  it("utcHhmmToTz is identity in UTC and passes bad input through", () => {
    setAppTz("UTC");
    expect(utcHhmmToTz("05:15")).toBe("05:15");
    expect(utcHhmmToTz("nope")).toBe("nope");
  });
});
