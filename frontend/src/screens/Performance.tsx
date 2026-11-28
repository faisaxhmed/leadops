import { useId, useState } from "react";

import { useOverviewData } from "../overview/useOverviewData";
import { useSync } from "../overview/useSync";
import {
  KIND_LABEL,
  OUTCOME_COLUMNS,
  SCENARIO,
  SCENARIO_REDUCTION_PERCENT,
  SCENARIO_SAVED_MINUTES,
  WINDOW_LABEL,
  costCoverage,
  count,
  duration,
  hasActions,
  hours,
  latencyCoverage,
  scenarioHours,
  usd,
  type Metrics,
  type MetricsWindow,
  type WindowMetrics,
} from "../performance/metrics";
import { useMetrics } from "../performance/useMetrics";
import type { Reviewer } from "../reviewer";
import { TopBar } from "./TopBar";

/** Measured operations and, kept apart, an illustrative estimate of potential value. */
export function PerformanceScreen({ reviewer, now = () => new Date() }: { reviewer: Reviewer; now?: () => Date }) {
  const { state, reload } = useOverviewData();
  const data = state.kind === "ready" ? state.data : null;
  const runningRunId = data?.overview.sync_running ? (data.overview.latest_sync?.run_id ?? null) : null;
  // A finished Gmail check changes what is measured, so the measurements load again too.
  const [measuredAt, setMeasuredAt] = useState(0);
  const sync = useSync(
    reviewer.reviewerId,
    () => {
      void reload();
      setMeasuredAt((value) => value + 1);
    },
    runningRunId,
  );

  return (
    <div className="workspace">
      <TopBar active="performance" runs={data?.runs ?? null} sync={sync.state} onSync={sync.start} now={now()} />
      <main className="workspace__main performance">
        <h1 className="page-title">Performance</h1>
        <p className="page-lead">
          How LeadOps is running, measured from its own records, and an illustration of what it could save you.
        </p>
        <OperationsSection refreshKey={measuredAt} />
        <ScenarioSection />
      </main>
    </div>
  );
}

/** Measured operations from LeadOps' own records, for the last 30 days or all time. */
export function OperationsSection({ refreshKey = 0 }: { refreshKey?: number }) {
  const { state, reload } = useMetrics(refreshKey);
  const [window, setWindow] = useState<MetricsWindow>("last_30_days");
  return (
    <section className="perf-section" aria-labelledby="operations-heading">
      <div className="perf-section__head">
        <div className="perf-section__titles">
          <span className="perf-tag perf-tag--measured">Measured</span>
          <h2 id="operations-heading" className="perf-section__title">
            Operational performance
          </h2>
        </div>
        <div className="window-switch" role="group" aria-label="Period">
          {(Object.keys(WINDOW_LABEL) as MetricsWindow[]).map((key) => (
            <button
              key={key}
              type="button"
              className="window-switch__option"
              aria-pressed={window === key}
              onClick={() => setWindow(key)}
            >
              {WINDOW_LABEL[key]}
            </button>
          ))}
        </div>
      </div>
      {state.kind === "loading" && (
        <p className="workspace-quiet" role="status">
          Loading measurements…
        </p>
      )}
      {state.kind === "error" && (
        <div className="workspace-problem" role="alert">
          <p>The measurements couldn't be loaded.</p>
          <button type="button" className="text-button" onClick={() => void reload()}>
            Try again
          </button>
        </div>
      )}
      {state.kind === "ready" && <Measured metrics={state.metrics} window={state.metrics[window]} />}
    </section>
  );
}

function Measured({ metrics, window }: { metrics: Metrics; window: WindowMetrics }) {
  const nothing = window.processed + window.retrying + window.given_up === 0 && !hasActions(window);
  if (nothing) {
    return (
      <p className="workspace-quiet">
        Nothing to measure in this period yet. Figures appear once enquiries have been processed.
      </p>
    );
  }
  const cost = window.cost;
  const coverage = [latencyCoverage(window), costCoverage(cost)].filter(Boolean) as string[];
  const blocked = window.extraction_blocked + window.ai_drafts_blocked;
  const tokens = cost.input_tokens + cost.output_tokens;
  return (
    <>
      <dl className="metric-grid">
        <Metric
          label="Enquiries processed"
          value={window.processed.toLocaleString("en-GB")}
          detail={
            window.retrying || window.given_up
              ? [
                  window.retrying ? `${window.retrying} retrying` : null,
                  window.given_up ? `${window.given_up} gave up` : null,
                ]
                  .filter(Boolean)
                  .join(" · ")
              : "None failing"
          }
        />
        <Metric
          label="Processing time"
          value={duration(window.latency.median_ms)}
          detail={window.latency.measured ? `median · mean ${duration(window.latency.mean_ms)}` : "Not measured yet"}
        />
        <Metric
          label="AI cost (estimate)"
          value={usd(cost.estimated_cost_usd)}
          detail={
            cost.cost_per_enquiry_usd !== null && cost.cost_per_enquiry_usd !== undefined
              ? `${usd(cost.cost_per_enquiry_usd)} per enquiry${cost.partial ? " · partial" : ""}`
              : "Not measured yet"
          }
        />
        <Metric
          label="Held back by checks"
          value={blocked.toLocaleString("en-GB")}
          detail={
            blocked
              ? [
                  window.extraction_blocked
                    ? count(window.extraction_blocked, "email the AI couldn't read", "emails the AI couldn't read")
                    : null,
                  window.ai_drafts_blocked ? count(window.ai_drafts_blocked, "AI reply draft", "AI reply drafts") : null,
                ]
                  .filter(Boolean)
                  .join(" · ")
              : "No AI output held back"
          }
        />
      </dl>
      {coverage.length > 0 && (
        <ul className="perf-coverage" aria-label="What the figures cover">
          {coverage.map((note) => (
            <li key={note}>{note}</li>
          ))}
        </ul>
      )}
      <Outcomes window={window} />
      <div className="perf-notes">
        <h3 className="perf-notes__title">How these figures are measured</h3>
        <ul className="perf-notes__list">
          <li>Every figure comes from LeadOps' own records of the enquiries it processed.</li>
          <li>Processing time covers reading the email and preparing the plan. It does not include human review.</li>
          <li>Proposed changes are counted in the period they were proposed, with their current status.</li>
          <li>
            AI cost is an estimate from {tokens > 0 ? `${tokens.toLocaleString("en-GB")} measured tokens` : "the measured tokens"}{" "}
            at list prices. Prices used: {metrics.price_basis}.
          </li>
        </ul>
      </div>
    </>
  );
}

function Metric({ label, value, detail }: { label: string; value: string; detail: string }) {
  return (
    <div className="metric">
      <dt className="metric__label">{label}</dt>
      <dd className="metric__value">{value}</dd>
      <dd className="metric__detail">{detail}</dd>
    </div>
  );
}

function Outcomes({ window }: { window: WindowMetrics }) {
  if (!hasActions(window)) {
    return <p className="workspace-quiet">No proposed changes in this period.</p>;
  }
  return (
    <div className="metric-table-wrap">
      <table className="metric-table">
        <caption className="metric-table__caption">What happened to proposed changes</caption>
        <thead>
          <tr>
            <th scope="col">
              <span className="visually-hidden">Change</span>
            </th>
            {OUTCOME_COLUMNS.map((column) => (
              <th key={column.key} scope="col" title={column.hint}>
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {window.actions.map((row) => (
            <tr key={row.kind}>
              <th scope="row">{KIND_LABEL[row.kind] ?? row.kind}</th>
              {OUTCOME_COLUMNS.map((column) => (
                <td key={column.key} className={row[column.key] ? undefined : "metric-table__zero"}>
                  {row[column.key]}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** A worked example with fixed, stated assumptions. It is not measured and is kept
 * apart from the measurements above. */
export function ScenarioSection() {
  const [volume, setVolume] = useState<string>(String(SCENARIO.defaultVolume));
  const id = useId();
  const value = Number(volume);
  const saved = scenarioHours(value);
  return (
    <section className="perf-section" aria-labelledby={`${id}-heading`}>
      <div className="perf-section__head">
        <div className="perf-section__titles">
          <span className="perf-tag perf-tag--illustrative">Illustrative estimate · not measured</span>
          <h2 id={`${id}-heading`} className="perf-section__title">
            Potential business value
          </h2>
        </div>
      </div>
      <div className="scenario-card">
        <p className="scenario-card__text">
          If handling an enquiry by hand took <strong>{SCENARIO.manualMinutes} minutes</strong>, and with LeadOps
          preparing everything a person needed <strong>{SCENARIO.reviewMinutes} minutes</strong> to review and
          approve it, the potential saving would be <strong>{SCENARIO_SAVED_MINUTES} minutes per enquiry</strong>{" "}
          ({SCENARIO_REDUCTION_PERCENT}% less manual effort).
        </p>
        <div className="scenario-card__calc">
          <label className="scenario-card__field">
            <span>Enquiries per month</span>
            <input
              type="number"
              inputMode="numeric"
              min={0}
              max={SCENARIO.maxVolume}
              step={1}
              value={volume}
              onChange={(event) => setVolume(event.target.value)}
            />
          </label>
          <p className="scenario-card__result" aria-live="polite">
            <span className="scenario-card__result-label">Potential time saved</span>
            <span className="scenario-card__result-value">{hours(saved)} per month</span>
            {value > SCENARIO.maxVolume && (
              <span className="scenario-card__result-label">
                Worked out for the maximum of {SCENARIO.maxVolume.toLocaleString("en-GB")} enquiries
              </span>
            )}
          </p>
        </div>
        <ul className="perf-notes__list">
          <li>
            The {SCENARIO.manualMinutes} and {SCENARIO.reviewMinutes} minutes are assumptions for illustration. LeadOps
            has not measured them.
          </li>
          <li>The example assumes every enquiry only needs review and approval.</li>
          <li>Actual savings depend on your own workflow.</li>
        </ul>
      </div>
    </section>
  );
}
