import type { Metrics } from "../api/client";
import type { components } from "../api/schema";

export type { Metrics };
export type WindowMetrics = components["schemas"]["WindowMetricsOut"];
export type Cost = components["schemas"]["CostOut"];
export type ActionOutcomes = components["schemas"]["ActionOutcomesOut"];
export type MetricsWindow = "last_30_days" | "all_time";

export const WINDOW_LABEL: Record<MetricsWindow, string> = {
  last_30_days: "Last 30 days",
  all_time: "All time",
};

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function isWindow(value: unknown): value is WindowMetrics {
  return (
    isObject(value) &&
    typeof value.processed === "number" &&
    typeof value.retrying === "number" &&
    typeof value.given_up === "number" &&
    isObject(value.latency) &&
    isObject(value.cost) &&
    Array.isArray(value.actions)
  );
}

/** Whether an answer has the shape the metrics view reads, so an unexpected answer is
 * shown as a loading problem instead of breaking the page. */
export function isMetrics(value: unknown): value is Metrics {
  return (
    isObject(value) &&
    typeof value.price_basis === "string" &&
    isWindow(value.all_time) &&
    isWindow(value.last_30_days)
  );
}

/** A processing time in plain units: "850 ms", "4.2 s", "1 min 5 s". */
export function duration(ms: number | null | undefined): string {
  if (ms === null || ms === undefined) return "–";
  if (ms < 1000) return `${Math.round(ms)} ms`;
  const seconds = ms / 1000;
  if (seconds < 60) return `${seconds.toFixed(1)} s`;
  const minutes = Math.floor(seconds / 60);
  return `${minutes} min ${Math.round(seconds - minutes * 60)} s`;
}

/** US dollars: four decimals below one cent, so small model costs stay readable. */
export function usd(value: number | null | undefined): string {
  if (value === null || value === undefined) return "–";
  if (value === 0) return "$0.00";
  return value < 0.01 ? `$${value.toFixed(4)}` : `$${value.toFixed(2)}`;
}

export function count(value: number, one: string, many: string): string {
  return `${value.toLocaleString("en-GB")} ${value === 1 ? one : many}`;
}

/** How much of the window the cost covers, said plainly. Null when everything in it was
 * measured and priced. */
export function costCoverage(cost: Cost): string | null {
  if (cost.enquiries === 0) return null;
  const measured = cost.fully_measured + cost.partly_measured;
  if (measured === 0) return "AI cost: no enquiry in this period has usage recorded, so no cost is shown.";
  const parts: string[] = [];
  if (cost.unmeasured > 0) {
    parts.push(`${count(cost.unmeasured, "enquiry was", "enquiries were")} recorded before usage was measured`);
  }
  if (cost.partly_measured > 0) {
    parts.push(`${count(cost.partly_measured, "enquiry has", "enquiries have")} an attempt without usage`);
  }
  if (cost.unpriced_enquiries > 0) {
    parts.push(`${count(cost.unpriced_enquiries, "enquiry used", "enquiries used")} a model without a listed price`);
  }
  if (parts.length === 0) return null;
  return `AI cost is partial: it covers ${cost.priced_enquiries} of ${cost.enquiries} enquiries. ${capitalise(parts.join("; "))}.`;
}

/** Processing time covers only processed enquiries whose time was measured; says how many. */
export function latencyCoverage(window: WindowMetrics): string | null {
  const { measured } = window.latency;
  if (window.processed === 0 || measured === window.processed) return null;
  return `Processing time is measured for ${measured} of ${window.processed} processed enquiries; those recorded without a time are left out.`;
}

function capitalise(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

export const KIND_LABEL: Record<string, string> = {
  "crm.create_lead": "New leads",
  "crm.create_followup_task": "Follow-up tasks",
  "mail.create_reply_draft": "Reply drafts",
};

export const OUTCOME_COLUMNS: { key: keyof Omit<ActionOutcomes, "kind">; label: string; hint: string }[] = [
  { key: "succeeded", label: "Done", hint: "Added to Salesforce or saved in Gmail drafts" },
  { key: "failed", label: "Failed", hint: "Not accepted or not sent; nothing was added" },
  { key: "blocked", label: "Blocked", hint: "Stopped because something changed; needs a look" },
  { key: "uncertain", label: "Uncertain", hint: "Not confirmed; check before anything else" },
  { key: "declined", label: "Declined", hint: "Declined by a person" },
  { key: "pending", label: "Waiting", hint: "Waiting for a decision or being carried out" },
];

export function hasActions(window: WindowMetrics): boolean {
  return window.actions.some((row) => OUTCOME_COLUMNS.some((column) => row[column.key] > 0));
}

// Illustrative scenario: fixed, stated assumptions; never measured performance.
export const SCENARIO = {
  manualMinutes: 10,
  reviewMinutes: 2,
  defaultVolume: 100,
  maxVolume: 100_000,
} as const;

export const SCENARIO_SAVED_MINUTES = SCENARIO.manualMinutes - SCENARIO.reviewMinutes;
export const SCENARIO_REDUCTION_PERCENT = Math.round((SCENARIO_SAVED_MINUTES / SCENARIO.manualMinutes) * 100);

/** Potential hours saved per month for a monthly enquiry volume, in the scenario.
 * Invalid or negative input counts as zero. */
export function scenarioHours(volume: number): number {
  if (!Number.isFinite(volume) || volume <= 0) return 0;
  const enquiries = Math.min(Math.floor(volume), SCENARIO.maxVolume);
  return (enquiries * SCENARIO_SAVED_MINUTES) / 60;
}

export function hours(value: number): string {
  const text = value.toLocaleString("en-GB", { maximumFractionDigits: 1, minimumFractionDigits: value % 1 ? 1 : 0 });
  return `${text} ${text === "1" ? "hour" : "hours"}`;
}
