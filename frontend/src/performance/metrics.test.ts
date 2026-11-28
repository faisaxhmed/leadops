import { describe, expect, it } from "vitest";

import { metrics, metricsWindow } from "../test/factories";
import {
  SCENARIO,
  SCENARIO_REDUCTION_PERCENT,
  SCENARIO_SAVED_MINUTES,
  costCoverage,
  duration,
  hasActions,
  hours,
  isMetrics,
  latencyCoverage,
  scenarioHours,
  usd,
} from "./metrics";

const cost = metricsWindow().cost;

describe("number formats", () => {
  it("shows processing times in plain units", () => {
    expect(duration(null)).toBe("–");
    expect(duration(undefined)).toBe("–");
    expect(duration(849.6)).toBe("850 ms");
    expect(duration(4200)).toBe("4.2 s");
    expect(duration(65_000)).toBe("1 min 5 s");
  });

  it("keeps small costs readable and never invents one", () => {
    expect(usd(null)).toBe("–");
    expect(usd(0)).toBe("$0.00");
    expect(usd(0.00092)).toBe("$0.0009");
    expect(usd(1.234)).toBe("$1.23");
  });

  it("says hours with one decimal at most", () => {
    expect(hours(0)).toBe("0 hours");
    expect(hours(40)).toBe("40 hours");
    expect(hours(40 / 3)).toBe("13.3 hours");
    expect(hours(1234.5)).toBe("1,234.5 hours");
  });
});

describe("coverage notes", () => {
  it("says nothing when every enquiry was measured and priced", () => {
    expect(costCoverage({ ...cost, enquiries: 3, fully_measured: 3, priced_enquiries: 3 })).toBeNull();
    expect(costCoverage(cost)).toBeNull();
  });

  it("explains a cost that leaves enquiries out instead of counting them as free", () => {
    expect(costCoverage({ ...cost, enquiries: 2, unmeasured: 2 })).toBe(
      "AI cost: no enquiry in this period has usage recorded, so no cost is shown.",
    );
    expect(
      costCoverage({
        ...cost,
        enquiries: 5,
        fully_measured: 2,
        partly_measured: 1,
        unmeasured: 1,
        priced_enquiries: 2,
        unpriced_enquiries: 1,
        partial: true,
      }),
    ).toBe(
      "AI cost is partial: it covers 2 of 5 enquiries. 1 enquiry was recorded before usage was measured; " +
        "1 enquiry has an attempt without usage; 1 enquiry used a model without a listed price.",
    );
  });

  it("says the processing-time coverage is about processing time", () => {
    const window = metricsWindow({ processed: 4, latency: { measured: 3, mean_ms: 10, median_ms: 10 } });
    expect(latencyCoverage(window)).toBe(
      "Processing time is measured for 3 of 4 processed enquiries; those recorded without a time are left out.",
    );
    expect(latencyCoverage(metricsWindow({ processed: 3, latency: { measured: 3, mean_ms: 1, median_ms: 1 } }))).toBeNull();
    expect(latencyCoverage(metricsWindow())).toBeNull();
  });
});

describe("answer shape", () => {
  it("accepts a metrics answer and refuses anything else", () => {
    expect(isMetrics(metrics())).toBe(true);
    expect(isMetrics([])).toBe(false);
    expect(isMetrics(null)).toBe(false);
    expect(isMetrics({ ...metrics(), all_time: { ...metricsWindow(), actions: undefined } })).toBe(false);
    expect(isMetrics({ ...metrics(), last_30_days: undefined })).toBe(false);
  });

  it("finds proposed changes only when some outcome has a count", () => {
    expect(hasActions(metricsWindow())).toBe(false);
    const window = metricsWindow();
    window.actions[2] = { ...window.actions[2]!, declined: 1 };
    expect(hasActions(window)).toBe(true);
  });
});

describe("illustrative scenario", () => {
  it("uses the stated assumptions: 10 minutes by hand, 2 minutes of review", () => {
    expect(SCENARIO.manualMinutes).toBe(10);
    expect(SCENARIO.reviewMinutes).toBe(2);
    expect(SCENARIO_SAVED_MINUTES).toBe(8);
    expect(SCENARIO_REDUCTION_PERCENT).toBe(80);
  });

  it("scales with the monthly volume only", () => {
    expect(scenarioHours(100)).toBeCloseTo(800 / 60);
    expect(scenarioHours(15)).toBe(2);
    expect(scenarioHours(7.9)).toBeCloseTo(56 / 60);
  });

  it("counts invalid, negative and empty volumes as zero and caps large ones", () => {
    expect(scenarioHours(0)).toBe(0);
    expect(scenarioHours(-5)).toBe(0);
    expect(scenarioHours(Number.NaN)).toBe(0);
    expect(scenarioHours(Number.POSITIVE_INFINITY)).toBe(0);
    expect(scenarioHours(SCENARIO.maxVolume * 2)).toBe((SCENARIO.maxVolume * 8) / 60);
  });
});
