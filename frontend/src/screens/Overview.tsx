import { Link } from "react-router-dom";

import type { Enquiry } from "../api/client";
import {
  actionLine,
  approvalSentence,
  awaitingApproval,
  awaitingDecision,
  customerName,
  greetingWord,
  lastCheckFailed,
  lastCheckedLabel,
  longDate,
  MAX_ATTENTION_CARDS,
  NEEDS_ATTENTION_PATH,
  priorityOf,
  readyLine,
  readyToCarryOut,
  recentlyCompleted,
  REVIEW_BUTTON_LABEL,
  reviewLine,
  subjectOf,
  type Priority,
} from "../overview/model";
import { useOverviewData, type OverviewData } from "../overview/useOverviewData";
import { useSync, type SyncState } from "../overview/useSync";
import { firstName, type Reviewer } from "../reviewer";
import { Brand, MainNav } from "./Brand";

const PRIORITY_LABEL: Record<Priority, string> = {
  high: "High priority",
  medium: "Medium priority",
  low: "Low priority",
};

export function OverviewScreen({ reviewer, now = () => new Date() }: { reviewer: Reviewer; now?: () => Date }) {
  const { state, reload } = useOverviewData();
  const data = state.kind === "ready" ? state.data : null;
  const runningRunId = data?.overview.sync_running ? (data.overview.latest_sync?.run_id ?? null) : null;
  const sync = useSync(reviewer.reviewerId, () => void reload(), runningRunId);
  const today = now();

  return (
    <div className="overview">
      <aside className="overview-panel" aria-label="LeadOps">
        <div className="overview-panel__top">
          <Brand />
          <MainNav active="overview" />
        </div>
        <div className="overview-panel__bottom">
          <div className="overview-greeting">
            <h1 className="overview-greeting__title">
              {greetingWord(today)}, {firstName(reviewer.displayName)}.
            </h1>
            <DecisionLine state={state} />
          </div>
          <div className="overview-actions">
            {data && <ReviewButton data={data} />}
            <SyncControl sync={sync.state} onSync={sync.start} data={data} now={today} />
          </div>
        </div>
      </aside>

      <main className="overview-main">
        <p className="overview-date">{longDate(today)}</p>
        {state.kind === "loading" && <p className="overview-quiet" role="status">Loading your enquiries…</p>}
        {state.kind === "error" && (
          <div className="overview-problem" role="alert">
            <p>We couldn't load your enquiries.</p>
            <button type="button" className="text-button" onClick={() => void reload()}>
              Try again
            </button>
          </div>
        )}
        {data && <OverviewLists data={data} />}
      </main>
    </div>
  );
}

function DecisionLine({ state }: { state: ReturnType<typeof useOverviewData>["state"] }) {
  if (state.kind !== "ready") return <p className="overview-greeting__line">&nbsp;</p>;
  const sentence = approvalSentence(awaitingApproval(state.data.enquiries).length);
  const ready = readyLine(readyToCarryOut(state.data.enquiries).length);
  const review = reviewLine(stageCount(state.data, "needs_attention"));
  return (
    <>
      {sentence ? (
        <p className="overview-greeting__line">
          <strong>{sentence.strong}</strong>
          {sentence.rest}
        </p>
      ) : (
        <p className="overview-greeting__line">
          {review || ready ? "Nothing is awaiting your approval." : "You're all caught up."}
        </p>
      )}
      {ready && (
        <Link className="attention-line attention-line--ready" to="/enquiries">
          <span className="attention-line__dot" aria-hidden="true" />
          {ready} <span aria-hidden="true">→</span>
        </Link>
      )}
      {review && (
        <Link className="attention-line attention-line--review" to={NEEDS_ATTENTION_PATH}>
          <span className="attention-line__dot" aria-hidden="true" />
          {review} <span aria-hidden="true">→</span>
        </Link>
      )}
    </>
  );
}

function stageCount(data: OverviewData, stage: "to_decide" | "needs_attention" | "done"): number {
  return data.overview.enquiries_by_stage.find((entry) => entry.stage === stage)?.count ?? 0;
}

function ReviewButton({ data }: { data: OverviewData }) {
  const ready = stageCount(data, "to_decide");
  const review = stageCount(data, "needs_attention");
  if (ready === 0 && review === 0) return null;
  return (
    <Link className="primary-button" to={ready > 0 ? "/enquiries" : NEEDS_ATTENTION_PATH}>
      {REVIEW_BUTTON_LABEL} <span aria-hidden="true">→</span>
    </Link>
  );
}

function SyncControl({
  sync,
  onSync,
  data,
  now,
}: {
  sync: SyncState;
  onSync: () => Promise<void>;
  data: OverviewData | null;
  now: Date;
}) {
  const checking = sync.kind === "checking";
  let detail: string;
  if (checking) detail = "Checking Gmail for new enquiries…";
  else if (sync.kind === "failed" && sync.reason === "not_configured") detail = "Gmail checking isn't set up yet.";
  else if (sync.kind === "failed" || (data && lastCheckFailed(data.runs))) detail = "The last check didn't finish. Try again.";
  else detail = (data && lastCheckedLabel(data.runs, now)) ?? "Not checked yet";
  return (
    <div className="sync">
      <button
        type="button"
        className="sync__button"
        onClick={() => void onSync()}
        disabled={checking}
        aria-describedby="sync-detail"
        title="Check Gmail for new enquiries"
      >
        {checking ? "Checking…" : "Sync now"}
      </button>
      <span id="sync-detail" className="sync__detail" role="status">
        {detail}
      </span>
    </div>
  );
}

function OverviewLists({ data }: { data: OverviewData }) {
  const waiting = awaitingDecision(data.enquiries);
  const cards = waiting.slice(0, MAX_ATTENTION_CARDS);
  const completed = recentlyCompleted(data.enquiries);
  return (
    <>
      <section className="overview-section" aria-labelledby="attention-heading">
        <div className="overview-section__head">
          <h2 id="attention-heading" className="eyebrow">
            Ready for action
          </h2>
          <Link className="see-all" to="/enquiries">
            See all <span aria-hidden="true">→</span>
          </Link>
        </div>
        {cards.length === 0 ? (
          <p className="overview-quiet">Nothing is ready for action right now.</p>
        ) : (
          <ul className="attention-list">
            {cards.map((enquiry) => (
              <li key={enquiry.gmail_id}>
                <AttentionCard enquiry={enquiry} />
              </li>
            ))}
          </ul>
        )}
      </section>

      {completed.length > 0 && (
        <section className="overview-section overview-section--completed" aria-labelledby="completed-heading">
          <h2 id="completed-heading" className="eyebrow eyebrow--spaced">
            Recently completed
          </h2>
          <ul className="completed-list">
            {completed.map((row) => (
              <li key={row.gmailId} className="completed-row">
                <span className="completed-row__dot" aria-hidden="true" />
                <span className="completed-row__customer">{row.customer}</span>
                <span className="completed-row__subject">{row.subject}</span>
                <span className="completed-row__outcome">{row.outcome}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
    </>
  );
}

function AttentionCard({ enquiry }: { enquiry: Enquiry }) {
  const priority = priorityOf(enquiry);
  const customer = customerName(enquiry);
  const subject = subjectOf(enquiry);
  const action = actionLine(enquiry);
  return (
    <Link
      className="attention-card"
      to={`/enquiries/${enquiry.gmail_id}`}
      aria-label={`${customer}: ${subject}. ${action}${priority ? `. ${PRIORITY_LABEL[priority]}` : ""}`}
    >
      <span className="attention-card__body">
        <span className="attention-card__top">
          <span className="attention-card__customer">{customer}</span>
          {priority && (
            <span className={`priority-tag priority-tag--${priority}`}>
              <span className="priority-tag__dot" aria-hidden="true" />
              {PRIORITY_LABEL[priority]}
            </span>
          )}
        </span>
        <span className="attention-card__subject">{subject}</span>
        <span className="attention-card__foot">
          <span className="attention-card__action">{action}</span>
          <span className="card-cta" aria-hidden="true">
            Review <span>→</span>
          </span>
        </span>
      </span>
    </Link>
  );
}
