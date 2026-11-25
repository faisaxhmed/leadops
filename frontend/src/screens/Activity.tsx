import { useId } from "react";
import { Link } from "react-router-dom";

import { byDay, clock, entries, eventLine, type Day, type Entry } from "../activity/model";
import { EVENT_LIMIT, useActivityData } from "../activity/useActivityData";
import { customerName } from "../enquiries/model";
import { useSync } from "../overview/useSync";
import type { Reviewer } from "../reviewer";
import { TopBar } from "./TopBar";

export function ActivityScreen({ reviewer, now = () => new Date() }: { reviewer: Reviewer; now?: () => Date }) {
  const { state, reload } = useActivityData();
  const data = state.kind === "ready" ? state.data : null;
  const runs = data?.activity.sync_runs ?? null;
  const running = runs?.find((run) => run.status === "running")?.run_id ?? null;
  const sync = useSync(reviewer.reviewerId, () => void reload(), running);
  const today = now();
  const days = data ? byDay(entries(data.activity, data.enquiries, EVENT_LIMIT), today) : [];

  return (
    <div className="workspace">
      <TopBar active="activity" runs={runs} sync={sync.state} onSync={sync.start} now={today} />
      <main className="workspace__main">
        <h1 className="page-title">Activity</h1>
        <p className="page-lead">What LeadOps and your team did recently, newest first.</p>

        <section aria-label="Recent activity" aria-busy={state.kind === "loading"}>
          {state.kind === "loading" && <p className="workspace-quiet">Loading activity…</p>}
          {state.kind === "error" && (
            <div className="workspace-problem" role="alert">
              <p>We couldn't load the activity.</p>
              <button type="button" className="text-button" onClick={() => void reload()}>
                Try again
              </button>
            </div>
          )}
          {data && days.length === 0 && <p className="workspace-empty">Nothing has happened yet.</p>}
          {days.map((day) => (
            <DayView key={day.label} day={day} />
          ))}
        </section>
      </main>
    </div>
  );
}

function DayView({ day }: { day: Day }) {
  const headingId = useId();
  return (
    <section className="enquiry-group" aria-labelledby={headingId}>
      <h2 id={headingId} className="group-label">
        {day.label}
      </h2>
      <ul className="activity-list">
        {day.entries.map((entry) => (
          <EntryRow key={entry.key} entry={entry} />
        ))}
      </ul>
    </section>
  );
}

/** One piece of work (or one Gmail check): the outcome first, the events on request. */
function EntryRow({ entry }: { entry: Entry }) {
  const related = entry.events.length;
  return (
    <li className={`activity-row activity-row--${entry.tone}`}>
      <span className="activity-row__dot" aria-hidden="true" />
      <span className="activity-row__text">
        <span className="activity-row__headline">
          {entry.enquiry && (
            <>
              <Link className="activity-row__customer" to={`/enquiries/${entry.enquiry.gmail_id}`}>
                {customerName(entry.enquiry)}
              </Link>
              <span aria-hidden="true"> · </span>
            </>
          )}
          {entry.text}
        </span>
        {entry.detail && <span className="activity-row__detail">{entry.detail}</span>}
        {related > 1 && (
          <details className="activity-events">
            <summary className="activity-events__summary">View {related} related events</summary>
            <ul className="activity-events__list">
              {entry.events.map((event) => (
                <li key={event.event_id} className="activity-events__item">
                  <time dateTime={event.at}>{clock(event.at)}</time> {eventLine(event).text}
                </li>
              ))}
            </ul>
          </details>
        )}
      </span>
      <time className="activity-row__time" dateTime={entry.at}>
        {clock(entry.at)}
      </time>
    </li>
  );
}
