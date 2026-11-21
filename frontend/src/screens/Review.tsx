import { Link, useParams } from "react-router-dom";

import type { Enquiry } from "../api/client";
import { customerDetail, customerName, rowLine, subjectOf, timeLabel } from "../enquiries/model";
import { priorityOf } from "../overview/model";
import { useSync } from "../overview/useSync";
import {
  actionStatus,
  actionTitle,
  blockWords,
  classificationWords,
  dateTime,
  duplicateWords,
  fieldLabel,
  flagWords,
  intentWords,
  missingWords,
  orderedFields,
  priorityExplanation,
  searchLabel,
  skipWords,
  taskTarget,
  type ActionDetail,
} from "../review/model";
import { useReviewData, type ActionLoad, type ReviewData } from "../review/useReviewData";
import type { Reviewer } from "../reviewer";
import { TopBar } from "./TopBar";

const PRIORITY_WORD = { high: "High priority", medium: "Medium priority", low: "Low priority" } as const;
const CATEGORY_OF_STAGE = { to_decide: "", needs_attention: "?category=needs-attention", done: "?category=done" };

export function ReviewScreen({ reviewer, now = () => new Date() }: { reviewer: Reviewer; now?: () => Date }) {
  const { gmailId = "" } = useParams();
  const { state, reload } = useReviewData(gmailId);
  const data = state.kind === "ready" ? state.data : null;
  const sync = useSync(reviewer.reviewerId, () => void reload(), null);
  const today = now();
  const back = `/enquiries${data ? CATEGORY_OF_STAGE[data.enquiry.stage] : ""}`;

  return (
    <div className="workspace">
      <TopBar active="enquiries" runs={data?.runs ?? null} sync={sync.state} onSync={sync.start} now={today} />
      <main className="review">
        <Link to={back} className="back-link" aria-label="Back to Enquiries">
          <span aria-hidden="true">←</span> Enquiries
        </Link>
        {state.kind === "loading" && <p className="workspace-quiet">Loading this enquiry…</p>}
        {state.kind === "not_found" && (
          <div className="review-missing">
            <h1 className="review-missing__title">We couldn't find this enquiry.</h1>
            <p className="workspace-quiet">It may not have been read from Gmail yet. Nothing has been changed.</p>
          </div>
        )}
        {state.kind === "error" && (
          <div className="workspace-problem" role="alert">
            <p>We couldn't load this enquiry.</p>
            <button type="button" className="text-button" onClick={() => void reload()}>
              Try again
            </button>
          </div>
        )}
        {data && <ReviewContent data={data} today={today} />}
      </main>
    </div>
  );
}

function ReviewContent({ data, today }: { data: ReviewData; today: Date }) {
  const { enquiry, actions } = data;
  const priority = priorityOf(enquiry);
  const detail = customerDetail(enquiry);
  return (
    <>
      <header className="review-head">
        <p className="review-head__customer">
          {customerName(enquiry)}
          {detail && <span className="review-head__detail"> · {detail}</span>}
        </p>
        <h1 className="review-head__title">{subjectOf(enquiry)}</h1>
        <div className="review-head__meta">
          {enquiry.received_at && <span>Received {timeLabel(enquiry.received_at, today)}</span>}
          {priority && (
            <span className={`priority-tag priority-tag--${priority}`}>
              <span className="priority-tag__dot" aria-hidden="true" />
              {PRIORITY_WORD[priority]}
            </span>
          )}
        </div>
        <div className={`where-it-stands where-it-stands--${enquiry.stage}`}>
          <p className="where-it-stands__label">Where it stands</p>
          <p className="where-it-stands__text">{rowLine(enquiry)}</p>
        </div>
      </header>

      <div className="review-columns">
        <div className="review-context">
          {enquiry.processing_status === "failed" ? <FailedProcessing enquiry={enquiry} /> : <Findings data={data} />}
        </div>
        <section className="review-changes" aria-labelledby="changes-heading">
          <h2 id="changes-heading" className="review-section-title">
            Proposed changes in Salesforce
          </h2>
          <ProposedChanges enquiry={enquiry} actions={actions} />
        </section>
      </div>
    </>
  );
}

function FailedProcessing({ enquiry }: { enquiry: Enquiry }) {
  return (
    <section className="review-block" aria-labelledby="failed-heading">
      <h2 id="failed-heading" className="review-section-title">
        LeadOps couldn't process this enquiry
      </h2>
      <p className="review-text">
        {enquiry.attempts >= 3
          ? `It was tried ${enquiry.attempts} times without success. Please read it in Gmail yourself.`
          : `It was tried ${enquiry.attempts === 1 ? "once" : `${enquiry.attempts} times`}. LeadOps will try again at the next sync.`}
      </p>
      <dl className="facts">
        {enquiry.sender && <Fact label="From" value={enquiry.sender} />}
        {enquiry.received_at && <Fact label="Received" value={dateTime(enquiry.received_at)} />}
      </dl>
      <TechnicalDetails items={[["What went wrong", enquiry.error_code ?? ""], ["Gmail message", enquiry.gmail_id]]} />
    </section>
  );
}

function Findings({ data }: { data: ReviewData }) {
  const { enquiry } = data;
  const classification = classificationWords(enquiry);
  const missing = missingWords(enquiry);
  const duplicates = duplicateWords(enquiry.duplicate_status, enquiry.duplicate_reason);
  const basis = data.actions.find((load): load is { row_id: number; detail: ActionDetail } => "detail" in load)?.detail;
  const blocked = enquiry.extraction_status !== "ok";
  return (
    <>
      <section className="review-block" aria-labelledby="enquiry-heading">
        <h2 id="enquiry-heading" className="review-section-title">
          The enquiry
        </h2>
        <dl className="facts">
          {enquiry.sender && <Fact label="From" value={enquiry.sender} />}
          {enquiry.received_at && <Fact label="Received" value={dateTime(enquiry.received_at)} />}
          {enquiry.subject && <Fact label="Subject" value={enquiry.subject} />}
        </dl>
        {enquiry.summary && (
          <figure className="ai-summary">
            <figcaption className="ai-label">Summary written by AI</figcaption>
            <blockquote className="ai-summary__text">{enquiry.summary}</blockquote>
          </figure>
        )}
        <p className="review-footnote">LeadOps keeps only this summary. The full email stays in Gmail.</p>
      </section>

      <section className="review-block" aria-labelledby="ai-heading">
        <h2 id="ai-heading" className="review-section-title">
          What the AI read from the email
        </h2>
        {blocked ? (
          <p className="review-text">{blockWords(enquiry.block_reason)} Please read it in Gmail yourself.</p>
        ) : (
          <dl className="facts">
            <Fact label="Contact" value={enquiry.contact_name} />
            <Fact label="Company" value={enquiry.company} />
            <Fact label="Request" value={intentWords(enquiry.intent)} />
          </dl>
        )}
      </section>

      {!blocked && (
        <section className="review-block" aria-labelledby="rules-heading">
          <h2 id="rules-heading" className="review-section-title">
            What your rules decided
          </h2>
          <p className="review-footnote review-footnote--top">
            Decided by LeadOps' fixed rules and your business profile, not by the AI.
          </p>
          <dl className="facts">
            {classification && (
              <Fact label="Assessment" value={classification.title} note={classification.reason} />
            )}
            <Fact
              label="Your services"
              value={enquiry.services.length ? enquiry.services.join(", ") : "None of your services matched"}
            />
            {missing.length > 0 && <Fact label="Missing" value={missing.join(", ")} />}
            {enquiry.priority && (
              <Fact
                label="Priority"
                value={PRIORITY_WORD[priorityOf(enquiry) ?? "medium"]}
                note={priorityExplanation(enquiry)}
              />
            )}
          </dl>
        </section>
      )}

      {!blocked && enquiry.classification !== "not_a_lead" && (
        <section className="review-block" aria-labelledby="crm-heading">
          <h2 id="crm-heading" className="review-section-title">
            Existing customer check
          </h2>
          <p className={`check-result check-result--${enquiry.duplicate_status ?? "none"}`}>{duplicates.title}</p>
          {duplicates.reason && <p className="review-text">{duplicates.reason}</p>}
          {basis ? (
            <>
              <p className="review-label">Searched Salesforce for</p>
              <ul className="searches">
                {basis.searches.map((search) => (
                  <li key={`${search.criterion}:${search.value}`}>
                    <span className="searches__label">{searchLabel(search.criterion)}</span>
                    <span className="searches__value">{search.value}</span>
                  </li>
                ))}
              </ul>
              <p className="review-footnote">These searches run again just before anything is added.</p>
              {basis.candidate_ids.length > 0 && (
                <TechnicalDetails
                  items={basis.candidate_ids.map((id, index) => [`Matching record ${index + 1}`, id] as [string, string])}
                />
              )}
            </>
          ) : (
            <p className="review-footnote">
              LeadOps keeps the search details only with a prepared change, and none was prepared here.
            </p>
          )}
        </section>
      )}
    </>
  );
}

function ProposedChanges({ enquiry, actions }: { enquiry: Enquiry; actions: ActionLoad[] }) {
  const current = actions.filter((load) => !("detail" in load) || load.detail.status !== "superseded");
  if (current.length === 0) {
    const reasons = skipWords(enquiry);
    return (
      <div className="no-changes">
        <p className="review-text">LeadOps didn't prepare any change for this enquiry.</p>
        {reasons.length > 0 && (
          <ul className="no-changes__reasons">
            {reasons.map((reason) => (
              <li key={reason}>{reason}</li>
            ))}
          </ul>
        )}
      </div>
    );
  }
  const steps = new Map(current.map((load, index) => [load.row_id, index + 1]));
  return (
    <>
      <p className="review-text review-text--intro">
        {current.length === 1 ? "LeadOps prepared one change." : `LeadOps prepared ${current.length} changes.`} Nothing
        is added to Salesforce until you approve it.
      </p>
      <p className="review-only">Approving isn't available in this version yet. This screen is for reviewing.</p>
      <ol className="steps">
        {current.map((load) => (
          <li key={load.row_id}>
            {"detail" in load ? (
              <StepCard action={load.detail} step={steps.get(load.row_id) ?? 0} steps={steps} />
            ) : (
              <ProblemCard step={steps.get(load.row_id) ?? 0} code={load.problem} />
            )}
          </li>
        ))}
      </ol>
    </>
  );
}

function StepCard({ action, step, steps }: { action: ActionDetail; step: number; steps: Map<number, number> }) {
  const status = actionStatus(action);
  const target = taskTarget(action, steps);
  const dependency = action.dependency;
  const dependencyStep = dependency ? steps.get(dependency.row_id) : undefined;
  return (
    <article className="step" aria-labelledby={`step-${action.row_id}`}>
      <p className="step__number">Step {step}</p>
      <h3 id={`step-${action.row_id}`} className="step__title">
        {actionTitle(action)}
      </h3>
      <p className={`step-status step-status--${status.tone}`}>
        <span className="step-status__dot" aria-hidden="true" />
        {status.text}
      </p>
      <p className="review-footnote">Creates one new record in Salesforce. It never changes an existing one.</p>

      <dl className="fields">
        {target && <Fact label="For" value={target} />}
        {orderedFields(action).map((field) => (
          <Fact key={field.name} label={fieldLabel(action.sobject, field.name)} value={field.value} />
        ))}
      </dl>

      {action.review_flags.map((flag) => (
        <p key={flag} className="flag">
          {flagWords(flag)}
        </p>
      ))}
      {dependency && dependency.status !== "succeeded" && (
        <p className="review-footnote">
          Runs only after step {dependencyStep ?? "?"} ({dependency.kind === "crm.create_lead" ? "the new lead" : "the earlier change"})
          has been added.
        </p>
      )}
      {action.grant && (
        <p className="review-footnote">
          Approved by {action.grant.authorizer_id}, valid until {dateTime(action.grant.expires_at)}.
        </p>
      )}

      <TechnicalDetails
        items={[
          ["Salesforce object", action.sobject],
          ...orderedFields(action).map((field) => [`Field: ${fieldLabel(action.sobject, field.name)}`, field.name] as [string, string]),
          ...(action.who?.record_id ? [["Linked record", action.who.record_id] as [string, string]] : []),
          ...(action.allow_duplicate_save !== null
            ? [["Salesforce duplicate rule", action.allow_duplicate_save ? "may be overridden" : "is respected"] as [string, string]]
            : []),
          ["Attempts", String(action.attempts)],
          ...(action.external_id ? [["Salesforce record", action.external_id] as [string, string]] : []),
          ["Action", `${action.row_id} (version ${action.version})`],
          ["Payload hash", action.payload_hash],
        ]}
      />
    </article>
  );
}

function ProblemCard({ step, code }: { step: number; code: string }) {
  return (
    <article className="step step--problem">
      <p className="step__number">Step {step}</p>
      <h3 className="step__title">This change can't be shown</h3>
      <p className="review-text">
        {code === "integrity_failure"
          ? "It failed LeadOps' safety check, so it can't be shown or approved. Nothing will be sent to Salesforce."
          : "It couldn't be loaded. Nothing has been changed."}
      </p>
    </article>
  );
}

function Fact({ label, value, note }: { label: string; value: string | null; note?: string | null }) {
  return (
    <div className="fact">
      <dt className="fact__label">{label}</dt>
      <dd className="fact__value">
        {value ?? <span className="fact__none">Not found</span>}
        {note && <span className="fact__note">{note}</span>}
      </dd>
    </div>
  );
}

function TechnicalDetails({ items }: { items: [string, string][] }) {
  return (
    <details className="technical">
      <summary className="technical__summary">Technical details</summary>
      <dl className="technical__list">
        {items.map(([label, value]) => (
          <div key={label} className="technical__item">
            <dt>{label}</dt>
            <dd>{value}</dd>
          </div>
        ))}
      </dl>
    </details>
  );
}
