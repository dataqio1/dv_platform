import { describe, it, expect } from "vitest";
import { alertPolicyToChecks, checksToAlertPolicy } from "./ConfigureChecks";

// Guards the freshness source/box/tasks round-trip: a regression here would silently drop a
// monitor's Autosys config on save (the editor reads/writes the policy through these two fns).
describe("checks ↔ alert-policy round-trip", () => {
  it("preserves Autosys freshness (source, job source, box, tasks) and thresholds", () => {
    const policy = {
      freshness: {
        source: "autosys", job_source_id: "js-1", box: "LOAD_ORDERS_BOX",
        tasks: ["EXTRACT_ORDERS", "MERGE_ORDERS"],
        warn_after_hours: 12, severe_after_hours: 24, mode: "staleness", cadence_hours: 6,
      },
      quality: { warn_below: 80, severe_below: 60 },
      volume: { warn_pct: 20, severe_pct: 50 },
      schema: { added: "error", removed: "error", type_changed: "warn" },
      distribution: { method: "PSI", warn: 0.1, error: 0.25 },
    };

    const checks = alertPolicyToChecks(policy);
    expect(checks.freshness.source).toBe("autosys");
    expect(checks.freshness.box).toBe("LOAD_ORDERS_BOX");
    expect(checks.freshness.tasks).toEqual(["EXTRACT_ORDERS", "MERGE_ORDERS"]);
    expect(checks.freshness.warnHours).toBe(12);

    const back = checksToAlertPolicy(checks) as typeof policy;
    expect(back.freshness.source).toBe("autosys");
    expect(back.freshness.job_source_id).toBe("js-1");
    expect(back.freshness.box).toBe("LOAD_ORDERS_BOX");
    expect(back.freshness.tasks).toEqual(["EXTRACT_ORDERS", "MERGE_ORDERS"]);
    expect(back.freshness.warn_after_hours).toBe(12);
    expect(back.freshness.severe_after_hours).toBe(24);
  });

  it("does not attach Autosys fields when the source isn't autosys", () => {
    const checks = alertPolicyToChecks({ freshness: { source: "watermark", warn_after_hours: 24 } });
    const back = checksToAlertPolicy(checks) as { freshness: Record<string, unknown> };
    expect(back.freshness.source).toBe("watermark");
    expect(back.freshness.box).toBeUndefined();
    expect(back.freshness.tasks).toBeUndefined();
  });
});
