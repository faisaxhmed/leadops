import { useCallback, useEffect, useState, type ReactNode } from "react";
import { Link, useParams } from "react-router-dom";

import { eventLine, type ActivityEvent } from "../activity/model";
import { ApiError, getJson, postJson, type Enquiry, type Reply } from "../api/client";
import type { components } from "../api/schema";
import { customerDetail, customerName, rowLine, subjectOf, timeLabel } from "../enquiries/model";
import { priorityOf } from "../overview/model";
import { useSync } from "../overview/useSync";
import {
  OPEN_STATUSES,
  actionStatus,
  actionTitle,
  blockWords,
  classificationWords,
  dateTime,
  decisionError,
  duplicateWords,
  fieldLabel,
  intentWords,
  missingWords,
  nextDecision,
  orderedFields,
  partialOutcome,
  priorityExplanation,
  quickChecks,
  readableChanges,
  risks,
  searchLabel,
  skipWords,
  stepLine,
  stepTitle,
  type ActionDetail,
  type Decision,
} from "../review/model";
import {
  GMAIL_DRAFTS_URL,
  REPLY_ITEM,
  approvableReply,
  approvalReassurance,
  approvalSummary,
  canApproveTogether,
  freshActions,
  included,
  leftOutReason,
  leftOutSummary,
  leftOutWords,
  outcomes,
  pendingDependency,
  selectableKeys,
  stepsFor,
  type Included,
  type ItemKey,
  type Outcome,
  type PlanStep,
} from "../review/planModel";
import { replyErrorWords } from "../review/replyModel";
import { useReviewData, type ActionLoad, type ReviewData } from "../review/useReviewData";
import type { Reviewer } from "../reviewer";
import { ActivityRow } from "./ActivityList";
import { MailPreview, ReplyItem } from "./ReplyItem";
import { TopBar } from "./TopBar";

type PlanResult = components["schemas"]["PlanOut"];
type Report = components["schemas"]["ReportOut"];

const PRIORITY_WORD = { high: "High priority", medium: "Medium priority", low: "Low priority" } as const;
const CATEGORY_OF_STAGE = { to_decide: "", needs_attention: "?category=needs-attention", done: "?category=done" };
const EYEBROW = { to_decide: "LeadOps is ready to", needs_attention: "Needs review", done: "Completed" };

type Loaded = { row_id: number; detail: ActionDetail };
const isLoaded = (load: ActionLoad): load is Loaded => "detail" in load;

export function ReviewScreen({ reviewer, now = () => new Date() }: { reviewer: Reviewer; now?: () => Date }) {
  const { gmailId = "" } = useParams();
  const { state, reload } = useReviewData(gmailId);
  const data = state.kind === "ready" ? state.data : null;
  const sync = useSync(reviewer.reviewerId, () => void reload(), null);
  const today = now();
  const [busy, setBusy] = useState<Operation | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const back = `/enquiries${data ? CATEGORY_OF_STAGE[data.enquiry.stage] : ""}`;

  const act: Act = async (operation, action) => {
    setBusy(operation);
    setNotice(null);
    // While a plan runs, the stored state is read again so each step's progress shows.
    const progress = operation === "plan" ? setInterval(() => void reload(true), PROGRESS_INTERVAL_MS) : null;
    try {
      if (operation === "plan") {
        await postJson(`/api/enquiries/${encodeURIComponent(action.enquiry_id)}/plan/run`, {
          reviewer_id: reviewer.reviewerId,
          actions: freshActions(loadedActions(data)).map((item) => ({ row_id: item.row_id, payload_hash: item.payload_hash })),
        });
      } else {
        const body =
          operation === "reconcile"
            ? { payload_hash: action.payload_hash }
            : { payload_hash: action.payload_hash, reviewer_id: reviewer.reviewerId };
        await postJson(`/api/actions/${action.row_id}/${operation}`, body);
      }
    } catch (error) {
      const attempt = operation !== "reject" && operation !== "revoke";
      setNotice(decisionError(error instanceof ApiError ? error.code : "unexpected_response", attempt));
    } finally {
      if (progress !== null) clearInterval(progress);
      await reload(true);
      setBusy(null);
    }
  };

  /** One approval of the chosen proposals: each request names exactly the versions shown.
   * The Salesforce changes run first, in dependency order, and stop at the first one that
   * does not succeed; the reply has no Salesforce dependency, so a chosen reply is saved
   * whatever happened in Salesforce. */
  const approveChosen: ApproveChosen = async (enquiryId, steps) => {
    setBusy("plan");
    setNotice(null);
    const progress = setInterval(() => void reload(true), PROGRESS_INTERVAL_MS);
    const who = reviewer.reviewerId;
    const problems: string[] = [];
    let crmStopped = false;
    const failure = (error: unknown) => (error instanceof ApiError ? error : new ApiError("unexpected_response", null));
    try {
      for (const step of steps) {
        if (step.kind === "save_reply") {
          try {
            await postJson(`/api/enquiries/${encodeURIComponent(enquiryId)}/reply/save`, {
              row_id: step.version.row_id,
              payload_hash: step.version.payload_hash,
              reviewer_id: who,
              acknowledge_warnings: step.acknowledged,
            });
          } catch (error) {
            const refused = failure(error);
            problems.push(replyErrorWords(refused.code, refused.detail));
          }
          continue;
        }
        if (crmStopped) continue;
        try {
          if (step.kind === "plan") {
            const result = await postJson<PlanResult>(`/api/enquiries/${encodeURIComponent(enquiryId)}/plan/run`, {
              reviewer_id: who,
              actions: step.actions.map((item) => ({ row_id: item.row_id, payload_hash: item.payload_hash })),
            });
            crmStopped = result.outcome !== "completed";
          } else {
            const body = { payload_hash: step.action.payload_hash, reviewer_id: who };
            await postJson(`/api/actions/${step.action.row_id}/approve`, body);
            let report: Report;
            try {
              report = await postJson<Report>(`/api/actions/${step.action.row_id}/execute`, body);
            } catch (error) {
              // An approval whose attempt never started must not stay usable; the server
              // refuses this if the attempt did start.
              await postJson(`/api/actions/${step.action.row_id}/revoke`, body).catch(() => undefined);
              throw error;
            }
            crmStopped = report.status !== "succeeded";
          }
        } catch (error) {
          crmStopped = true;
          problems.push(decisionError(failure(error).code, true));
        }
      }
      if (problems.length) setNotice(problems.join(" "));
    } finally {
      clearInterval(progress);
      await reload(true);
      setBusy(null);
    }
  };
  const backLink = (
    <Link to={back} className="back-link" aria-label="Back to Enquiries">
      <span aria-hidden="true">←</span> Enquiries
    </Link>
  );

  return (
    <div className="workspace">
      <TopBar active="enquiries" runs={data?.runs ?? null} sync={sync.state} onSync={sync.start} now={today} />
      <main className="review">
        {data ? (
          <ReviewContent
            data={data}
            today={today}
            backLink={backLink}
            busy={busy}
            notice={notice}
            onAct={act}
            onApproveChosen={approveChosen}
            reviewer={reviewer}
            onReplyChanged={() => reload(true)}
          />
        ) : (
          <div className="review-body review-body--state">
            {backLink}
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
          </div>
        )}
      </main>
    </div>
  );
}

function ReviewContent({
  data,
  today,
  backLink,
  busy,
  notice,
  onAct,
  onApproveChosen,
  reviewer,
  onReplyChanged,
}: {
  data: ReviewData;
  today: Date;
  backLink: ReactNode;
  busy: Operation | null;
  notice: string | null;
  onAct: Act;
  onApproveChosen: ApproveChosen;
  reviewer: Reviewer;
  onReplyChanged: () => Promise<void>;
}) {
  const { enquiry, actions } = data;
  const current = actions.filter((load) => !isLoaded(load) || load.detail.status !== "superseded");
  const failed = enquiry.processing_status === "failed";
  const warnings = failed ? [] : risks(enquiry, current);
  const open =
    current.some((load) => isLoaded(load) && OPEN_STATUSES.has(load.detail.status)) || approvableReply(data.reply) !== null;
  return (
    <>
      <Hero enquiry={enquiry} today={today} backLink={backLink} />
      <div className="review-body">
        {warnings.length > 0 && (
          <section className="risk-strip" aria-labelledby="risk-heading">
            <h2 id="risk-heading" className="risk-strip__title">
              {open ? "Check before approving" : "Worth knowing"}
            </h2>
            <ul className="risk-strip__list">
              {warnings.map((warning) => (
                <li key={warning}>{warning}</li>
              ))}
            </ul>
          </section>
        )}
        <div className="review-grid">
          <div className="review-main">
            <PlanSection
              enquiry={enquiry}
              current={current}
              reply={data.reply}
              busy={busy}
              notice={notice}
              onAct={onAct}
              onApproveChosen={onApproveChosen}
              reviewer={reviewer}
              onReplyChanged={onReplyChanged}
            />
          </div>
          <aside className="review-aside" aria-label="Checks and details">
            {!failed && <QuickChecks enquiry={enquiry} />}
            <div className="disclosures">
              {failed ? <FailedDetails enquiry={enquiry} /> : <Details data={data} current={current} />}
            </div>
          </aside>
        </div>
      </div>
    </>
  );
}

function Hero({ enquiry, today, backLink }: { enquiry: Enquiry; today: Date; backLink: ReactNode }) {
  const priority = priorityOf(enquiry);
  const detail = customerDetail(enquiry);
  return (
    <header className="review-hero">
      <div className="review-hero__inner">
        {backLink}
        <div className="review-hero__top">
          <p className="review-hero__customer">
            {customerName(enquiry)}
            {detail && <span className="review-hero__detail"> · {detail}</span>}
          </p>
          {priority && (
            <span className={`priority-tag priority-tag--${priority}`}>
              <span className="priority-tag__dot" aria-hidden="true" />
              {PRIORITY_WORD[priority]}
            </span>
          )}
        </div>
        <h1 className="review-hero__title">{subjectOf(enquiry)}</h1>
        {enquiry.received_at && <p className="review-hero__meta">Received {timeLabel(enquiry.received_at, today)}</p>}
      </div>
    </header>
  );
}

/** Everything LeadOps prepared for the enquiry in one place: what it already did, the
 * Salesforce changes and the customer reply still waiting, and the one decision asked
 * for. When nothing is part-way, one approval covers the proposals the person keeps
 * included; otherwise each open move is offered on its own. */
function PlanSection({
  enquiry,
  current,
  reply,
  busy,
  notice,
  onAct,
  onApproveChosen,
  reviewer,
  onReplyChanged,
}: {
  enquiry: Enquiry;
  current: ActionLoad[];
  reply: Reply | null;
  busy: Operation | null;
  notice: string | null;
  onAct: Act;
  onApproveChosen: ApproveChosen;
  reviewer: Reviewer;
  onReplyChanged: () => Promise<void>;
}) {
  const loaded = current.filter(isLoaded).map((load) => load.detail);
  const failed = enquiry.processing_status === "failed";
  const unloadable = current.some((load) => !isLoaded(load));
  const together = !failed && !unloadable && canApproveTogether(loaded, reply);
  const [excluded, setExcluded] = useState<ReadonlySet<ItemKey>>(() => new Set());
  const [acknowledged, setAcknowledged] = useState(false);
  const [editing, setEditing] = useState(false);
  const onEditing = useCallback((value: boolean) => setEditing(value), []);
  const approvable = approvableReply(reply);
  useEffect(() => setAcknowledged(false), [approvable?.row_id, approvable?.payload_hash]);

  const chosen = included(loaded, reply, excluded);
  const done = outcomes(loaded, reply);
  const remaining = current.filter((load) => !isLoaded(load) || load.detail.status !== "succeeded");
  const showReply = reply !== null && reply.current?.status !== "succeeded";
  const choosing = together && selectableKeys(loaded, reply).length > 1;
  const decision: Decision | null = together ? null : nextDecision(enquiry, loaded);
  const open = loaded.filter((action) => OPEN_STATUSES.has(action.status));
  const ready = enquiry.stage === "to_decide" && (open.length > 0 || approvable !== null);
  // An action being added is ordinary progress, not a problem, even though the stage
  // lists it under needs attention.
  const inProgress = enquiry.next_step === "adding_in_progress" || enquiry.next_step === "saving_in_progress";
  const tone = inProgress || ready ? "to_decide" : enquiry.stage;
  const numbered = !choosing && current.length > 1;
  const steps = new Map(current.map((load, index) => [load.row_id, index + 1]));
  const locked = busy !== null;
  const items = remaining.length + (showReply ? 1 : 0);
  const toggle = (key: ItemKey) =>
    setExcluded((before) => {
      const next = new Set(before);
      if (next.has(key)) next.delete(key);
      else next.add(key);
      return next;
    });
  const check = (key: ItemKey, label: string, forced = false) => (
    <input
      type="checkbox"
      className="plan-check"
      aria-label={`Include: ${label}`}
      checked={!excluded.has(key) && !forced}
      disabled={locked || forced}
      onChange={() => toggle(key)}
    />
  );

  return (
    <section className={`recommendation recommendation--${tone}`} aria-labelledby="recommendation-heading">
      {ready ? (
        <h2 id="recommendation-heading" className="recommendation__eyebrow">
          <Sparkle className="recommendation__sparkle" />
          {EYEBROW.to_decide}
        </h2>
      ) : (
        <>
          <p className="recommendation__eyebrow">{inProgress ? "In progress" : EYEBROW[enquiry.stage]}</p>
          <h2 id="recommendation-heading" className="recommendation__title">
            {rowLine(enquiry)}
          </h2>
        </>
      )}

      {failed && (
        <p className="recommendation__text">
          {enquiry.attempts >= 3
            ? `Tried ${enquiry.attempts} times without success.`
            : `Tried ${enquiry.attempts === 1 ? "once" : `${enquiry.attempts} times`} so far.`}
        </p>
      )}
      {!failed && current.length === 0 && !reply && <NothingPrepared enquiry={enquiry} />}

      {done.length > 0 && <Outcomes items={done} reply={reply} finished={items === 0} />}

      {items > 0 && (
        <ol className={items === 1 ? "steps steps--single plan-items" : "steps plan-items"}>
          {remaining.map((load) => {
            const number = steps.get(load.row_id) ?? 0;
            if (!isLoaded(load)) {
              return (
                <li key={load.row_id}>
                  <ProblemStep step={numbered ? number : null} code={load.problem} />
                </li>
              );
            }
            const action = load.detail;
            const fresh = together && (action.status === "proposed" || action.status === "expired");
            const reason = fresh ? leftOutReason(action, loaded, excluded) : null;
            const hasTask = loaded.some((other) => pendingDependency(other, loaded)?.row_id === action.row_id);
            let marker: ReactNode = null;
            if (choosing && fresh) marker = check(action.row_id, stepTitle(enquiry, loaded, action), reason === "with_lead");
            else if (numbered) {
              marker = (
                <span className="step__number" aria-hidden="true">
                  {number}
                </span>
              );
            }
            return (
              <li key={action.row_id}>
                <Step
                  enquiry={enquiry}
                  actions={loaded}
                  action={action}
                  marker={marker}
                  leftOut={reason}
                  onDecline={fresh ? () => onAct("reject", action) : null}
                  declineNote={hasTask ? "The follow-up task for this lead can't go ahead without it." : null}
                  locked={locked}
                />
              </li>
            );
          })}
          {showReply && reply && (
            <li>
              <ReplyItem
                enquiry={enquiry}
                crm={loaded}
                reply={reply}
                reviewer={reviewer}
                together={together && approvable !== null}
                marker={choosing && approvable ? check(REPLY_ITEM, "the reply") : current.length > 0 ? <MailIcon /> : null}
                leftOut={together && approvable !== null && excluded.has(REPLY_ITEM)}
                acknowledged={acknowledged}
                onAcknowledge={setAcknowledged}
                onEditing={onEditing}
                locked={locked}
                onChanged={onReplyChanged}
              />
            </li>
          )}
        </ol>
      )}
      {!failed && current.length === 0 && reply && <p className="plan-quiet">No Salesforce changes for this enquiry.</p>}

      {loaded.length > 0 && <ExactChanges enquiry={enquiry} actions={loaded} />}

      {together && (
        <ApprovalFooter
          enquiry={enquiry}
          crm={loaded}
          reply={reply}
          chosen={chosen}
          anythingDone={done.length > 0}
          editing={editing}
          acknowledged={acknowledged}
          busy={busy}
          notice={notice}
          onApprove={() => void onApproveChosen(enquiry.gmail_id, stepsFor(loaded, chosen, acknowledged))}
        />
      )}
      {decision && (
        <DecisionFooter
          key={`${decision.action.row_id}:${decision.kind}`}
          enquiry={enquiry}
          current={loaded}
          decision={decision}
          allOpen={open.length === current.length}
          busy={busy}
          notice={notice}
          onAct={onAct}
        />
      )}
      {!together && !decision && notice && (
        <p className="approval-area__notice plan-notice" role="alert">
          {notice}
        </p>
      )}
    </section>
  );
}

/** What LeadOps did: only changes that succeeded, and where the saved reply is. */
function Outcomes({ items, reply, finished }: { items: Outcome[]; reply: Reply | null; finished: boolean }) {
  const saved = reply?.current?.status === "succeeded" ? reply : null;
  return (
    <section className="outcomes" aria-labelledby="outcomes-heading">
      <h3 id="outcomes-heading" className="outcomes__title">
        {finished ? "What LeadOps did" : "Done so far"}
      </h3>
      <ul className="outcomes__list">
        {items.map((item) => (
          <li key={item.key} className="outcome">
            <CheckIcon />
            <span className="outcome__text">
              <span className="outcome__title">{item.title}</span>
              {item.detail && <span className="outcome__detail">{item.detail}</span>}
            </span>
          </li>
        ))}
      </ul>
      {saved && (
        <div className="gmail-handoff">
          <p className="gmail-handoff__text">
            The response is waiting in your Gmail drafts, ready for you to review and send.
          </p>
          <a className="secondary-button" href={GMAIL_DRAFTS_URL} target="_blank" rel="noopener noreferrer">
            Open Gmail drafts
          </a>
          <details className="exact">
            <summary className="exact__summary">View the saved response</summary>
            <MailPreview reply={saved} body={<div className="mail-preview__text">{saved.current?.body}</div>} />
          </details>
        </div>
      )}
    </section>
  );
}

/** The one approval for the proposals kept included. */
function ApprovalFooter({
  enquiry,
  crm,
  reply,
  chosen,
  anythingDone,
  editing,
  acknowledged,
  busy,
  notice,
  onApprove,
}: {
  enquiry: Enquiry;
  crm: ActionDetail[];
  reply: Reply | null;
  chosen: Included;
  anythingDone: boolean;
  editing: boolean;
  acknowledged: boolean;
  busy: Operation | null;
  notice: string | null;
  onApprove: () => void;
}) {
  const running = busy === "plan";
  const nothing = chosen.actions.length === 0 && chosen.reply === null;
  let waitFor: string | null = null;
  if (chosen.reply && editing) waitFor = "Finish editing the reply first: save or cancel your changes.";
  else if (chosen.reply && chosen.reply.warnings.length > 0 && !acknowledged) waitFor = "Confirm the reply's check points first.";
  const label =
    chosen.actions.length === 0 && chosen.reply ? "Approve & save to Gmail drafts" : "Approve & let LeadOps handle it";
  const again = chosen.actions.some((action) => action.status === "expired");
  const leftOut = running ? null : leftOutSummary(crm, reply, chosen);
  return (
    <div className="approval-area">
      <div className="approval-area__text-block" aria-live="polite">
        <h3 className="approval-area__title">{running ? "LeadOps is handling it" : "Ready for your approval"}</h3>
        <p className="approval-area__text">
          {running
            ? "Working through the approved proposals one at a time. Each shows its result here."
            : approvalSummary(enquiry, crm, chosen, reply)}
        </p>
        {!running && !nothing && (
          <p className="approval-area__text">
            {again ? "An earlier approval expired, so this approves it again. " : ""}
            {approvalReassurance(chosen, anythingDone)}
          </p>
        )}
        {leftOut && <p className="approval-area__text">{leftOut}</p>}
        {waitFor && !running && <p className="approval-area__partial">{waitFor}</p>}
        {notice && (
          <p className="approval-area__notice" role="alert">
            {notice}
          </p>
        )}
      </div>
      <div className="approval-area__action">
        <button
          type="button"
          className="approve-button"
          disabled={busy !== null || nothing || waitFor !== null}
          onClick={onApprove}
        >
          {running ? "LeadOps is working…" : label}
        </button>
      </div>
    </div>
  );
}

type Operation = "plan" | "reject" | "revoke" | "execute" | "retry" | "reconcile";

const PROGRESS_INTERVAL_MS = 1000;

/** Every Salesforce action shown, with its verified detail. */
function loadedActions(data: ReviewData | null): ActionDetail[] {
  return data ? data.actions.filter(isLoaded).map((load) => load.detail) : [];
}

/** One request for one action: the person's explicit move. */
type Act = (operation: Operation, action: ActionDetail) => Promise<void>;

/** One approval of the chosen proposals, as the ordered requests it sends. */
type ApproveChosen = (enquiryId: string, steps: PlanStep[]) => Promise<void>;


interface DecisionProps {
  enquiry: Enquiry;
  current: ActionDetail[];
  decision: Decision;
  allOpen: boolean;
  busy: Operation | null;
  notice: string | null;
  onAct: Act;
}

/** The decision this page asks for, one action at a time. Approving and letting LeadOps
 * proceed are separate requests; nothing follows on automatically. */
function DecisionFooter({ enquiry, current, decision, allOpen, busy, notice, onAct }: DecisionProps) {
  const [confirming, setConfirming] = useState(false);
  const { action, step, kind } = decision;
  const partial = partialOutcome(enquiry, current, decision);
  const problem = kind === "retry" || kind === "reconcile" || kind === "blocked";
  const disabled = busy !== null;
  let title: string;
  let text: string;
  const running = busy === "plan";
  let primary: { label: string; working: string; operation: Operation } | null = null;
  let secondary: { label: string; operation: Operation | "confirm_decline" } | null = null;

  switch (kind) {
    case "approve":
      title = "Ready for your approval";
      text = decision.again
        ? "The earlier approval expired. Approve it again to continue."
        : allOpen
          ? "No Salesforce changes have been made."
          : "The remaining changes have not been made.";
      primary = { label: "Approve & let LeadOps handle it", working: "LeadOps is working…", operation: "plan" };
      secondary = { label: "Decline", operation: "confirm_decline" };
      break;
    case "decline_only":
      title = `Step ${step} can't go ahead`;
      text = "The new lead was declined, so this follow-up task can't be created.";
      secondary = { label: `Decline step ${step}`, operation: "confirm_decline" };
      break;
    case "proceed": {
      const grant = action.grant;
      const approval = `Approved by ${grant?.authorizer_id ?? "a person"}${grant ? `, valid until ${dateTime(grant.expires_at)}` : ""}.`;
      title = action.status === "retry_allowed" ? `Step ${step} can be tried again` : `Step ${step} approved`;
      text =
        action.status === "retry_allowed"
          ? `Salesforce has no record of it, so nothing was added. ${approval}`
          : `${approval} LeadOps makes this change in Salesforce when you say so.`;
      primary = { label: "Let LeadOps proceed", working: "LeadOps is working…", operation: "execute" };
      secondary = { label: "Withdraw approval", operation: "revoke" };
      break;
    }
    case "retry":
      title = `Step ${step} wasn't added`;
      text =
        action.status === "not_sent"
          ? "It wasn't sent to Salesforce, so nothing was added. You can try again."
          : "Salesforce didn't accept it this time, so nothing was added. You can try again.";
      primary = { label: "Try again", working: "LeadOps is working…", operation: "retry" };
      break;
    case "reconcile":
      title = `Step ${step} needs checking`;
      text =
        action.status === "outcome_unknown"
          ? "LeadOps couldn't confirm whether it was saved. It will look it up in Salesforce before anything else."
          : "Salesforce says a record with this reference may already exist. LeadOps will look it up before anything else.";
      primary = { label: "Check Salesforce", working: "Checking Salesforce…", operation: "reconcile" };
      break;
    case "in_progress":
      title = "LeadOps is working";
      text = "LeadOps is making this change in Salesforce. Reload the page in a moment to see the result.";
      break;
    case "blocked":
      title = `Step ${step} couldn't be completed`;
      text =
        action.status === "needs_review"
          ? "Something in Salesforce doesn't match what LeadOps expected. Please look at it in Salesforce; LeadOps won't retry it."
          : "Salesforce didn't accept it. Nothing was added, and LeadOps won't retry it.";
      break;
  }

  if (running) {
    title = "LeadOps is handling it";
    text = "Adding the changes to Salesforce, one step at a time. Each step shows its result here.";
  }

  return (
    <div className={problem ? "approval-area approval-area--problem" : "approval-area"}>
      <div className="approval-area__text-block" aria-live="polite">
        <h3 className="approval-area__title">{title}</h3>
        {partial && <p className="approval-area__partial">{partial}</p>}
        <p className="approval-area__text">{text}</p>
        {notice && (
          <p className="approval-area__notice" role="alert">
            {notice}
          </p>
        )}
      </div>
      <div className="approval-area__action">
        {confirming ? (
          <div className="decline-confirm" role="group" aria-label="Confirm declining">
            <span className="decline-confirm__question">Decline this step?</span>
            <button
              type="button"
              className="text-action text-action--danger"
              disabled={disabled}
              onClick={() => void onAct("reject", action).then(() => setConfirming(false))}
            >
              Yes, decline
            </button>
            <button type="button" className="text-action" disabled={disabled} onClick={() => setConfirming(false)}>
              Cancel
            </button>
          </div>
        ) : (
          <>
            {primary && (
              <button
                type="button"
                className="approve-button"
                disabled={disabled}
                onClick={() => void onAct(primary.operation, action)}
              >
                {busy === primary.operation ? primary.working : primary.label}
              </button>
            )}
            {secondary && !running && (
              <button
                type="button"
                className="text-action"
                disabled={disabled}
                onClick={() =>
                  secondary.operation === "confirm_decline" ? setConfirming(true) : void onAct(secondary.operation, action)
                }
              >
                {secondary.label}
              </button>
            )}
          </>
        )}
      </div>
    </div>
  );
}

function NothingPrepared({ enquiry }: { enquiry: Enquiry }) {
  const reasons = skipWords(enquiry);
  return (
    <div className="nothing-prepared">
      <p className="recommendation__text">LeadOps didn't prepare any Salesforce change for this enquiry.</p>
      {reasons.length > 0 && (
        <ul className="nothing-prepared__reasons">
          {reasons.map((reason) => (
            <li key={reason}>{reason}</li>
          ))}
        </ul>
      )}
    </div>
  );
}

function Step({
  enquiry,
  actions,
  action,
  marker,
  leftOut,
  onDecline,
  declineNote,
  locked,
}: {
  enquiry: Enquiry;
  actions: ActionDetail[];
  action: ActionDetail;
  marker: ReactNode;
  leftOut: "excluded" | "with_lead" | null;
  /** Offered while the change waits for a fresh decision within a joint approval. */
  onDecline: (() => Promise<void>) | null;
  declineNote: string | null;
  locked: boolean;
}) {
  const [confirming, setConfirming] = useState(false);
  const open = OPEN_STATUSES.has(action.status);
  const status = actionStatus(action);
  return (
    <article className={marker === null ? "step step--single" : "step"} aria-labelledby={`step-${action.row_id}`}>
      {marker !== null && <span className="plan-item__marker">{marker}</span>}
      <div className="step__body">
        <h3 id={`step-${action.row_id}`} className="step__title">
          {stepTitle(enquiry, actions, action)}
        </h3>
        <p className="step__summary">{stepLine(enquiry, actions, action)}</p>
        {action.dependency?.status === "rejected" && action.status !== "rejected" && (
          <p className="step__meta step__meta--problem">Can't be created, because the new lead was declined.</p>
        )}
        {!open && (
          <p className={`step-status step-status--${status.tone}`}>
            <span className="step-status__dot" aria-hidden="true" />
            {status.text}
          </p>
        )}
        {!open && action.grant && <p className="step__meta">Approved by {action.grant.authorizer_id}.</p>}
        {leftOut && (
          <p className="step-status step-status--closed">
            <span className="step-status__dot" aria-hidden="true" />
            {leftOutWords(leftOut)}
          </p>
        )}
        {onDecline && (
          <div className="item-actions">
            {confirming ? (
              <div className="decline-confirm" role="group" aria-label="Confirm declining">
                <span className="decline-confirm__question">Decline this change?</span>
                {declineNote && <span className="item-actions__note">{declineNote}</span>}
                <button
                  type="button"
                  className="text-action text-action--danger"
                  disabled={locked}
                  onClick={() => void onDecline().then(() => setConfirming(false))}
                >
                  Yes, decline
                </button>
                <button type="button" className="text-action" disabled={locked} onClick={() => setConfirming(false)}>
                  Cancel
                </button>
              </div>
            ) : (
              <button type="button" className="text-action" disabled={locked} onClick={() => setConfirming(true)}>
                Decline
              </button>
            )}
          </div>
        )}
      </div>
    </article>
  );
}

/** Every change LeadOps would make, in plain words. Technical keys are in Technical details. */
function ExactChanges({ enquiry, actions }: { enquiry: Enquiry; actions: ActionDetail[] }) {
  const grouped = actions.length > 1;
  return (
    <details className="exact">
      <summary className="exact__summary">View exactly what LeadOps will change</summary>
      <div className="exact__groups">
        {actions.map((action) => (
          <section key={action.row_id} className="exact__group" aria-label={actionTitle(action)}>
            {grouped && <h4 className="exact__heading">{action.sobject === "Lead" ? "New lead" : "Follow-up task"}</h4>}
            <dl className="exact__list">
              {readableChanges(enquiry, actions, action).map((row) => (
                <div key={row.label} className="exact__row">
                  <dt>{row.label}</dt>
                  <dd>{row.value}</dd>
                </div>
              ))}
            </dl>
          </section>
        ))}
      </div>
    </details>
  );
}

/** A small four-point sparkle marking AI assistance. */
function Sparkle({ className }: { className?: string }) {
  return (
    <svg className={className} viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <path d="M8 0.5c.4 3.6 2.4 5.6 7 6.5v2c-4.6.9-6.6 2.9-7 6.5h-.1c-.4-3.6-2.4-5.6-7-6.5V7c4.6-.9 6.6-2.9 7-6.5z" fill="currentColor" />
    </svg>
  );
}

/** An envelope marking the customer reply among the plan's steps. */
function MailIcon() {
  return (
    <svg className="plan-icon" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <rect x="1.5" y="3.5" width="13" height="9" rx="1.5" fill="none" stroke="currentColor" strokeWidth="1.4" />
      <path d="M2 4.5l6 4.5 6-4.5" fill="none" stroke="currentColor" strokeWidth="1.4" strokeLinejoin="round" />
    </svg>
  );
}

/** A filled check marking something LeadOps completed. */
function CheckIcon() {
  return (
    <svg className="outcome__check" viewBox="0 0 16 16" aria-hidden="true" focusable="false">
      <circle cx="8" cy="8" r="7.5" fill="currentColor" />
      <path
        d="M4.6 8.3l2.2 2.2 4.6-4.8"
        fill="none"
        stroke="#fcfbf7"
        strokeWidth="1.7"
        strokeLinecap="round"
        strokeLinejoin="round"
      />
    </svg>
  );
}

function ProblemStep({ step, code }: { step: number | null; code: string }) {
  return (
    <article className={step === null ? "step step--problem step--single" : "step step--problem"}>
      {step !== null && (
        <span className="plan-item__marker">
          <span className="step__number" aria-hidden="true">
            {step}
          </span>
        </span>
      )}
      <div className="step__body">
        <h3 className="step__title">This change can't be shown</h3>
        <p className="step__summary">
          {code === "integrity_failure"
            ? "It failed LeadOps' safety check, so it can't be shown or approved. Nothing will be sent to Salesforce."
            : "It couldn't be loaded. Nothing has been changed."}
        </p>
      </div>
    </article>
  );
}

function QuickChecks({ enquiry }: { enquiry: Enquiry }) {
  return (
    <section className="quick-checks" aria-labelledby="checks-heading">
      <h2 id="checks-heading" className="quick-checks__title">
        Quick checks
      </h2>
      <ul className="quick-checks__list">
        {quickChecks(enquiry).map((check) => (
          <li key={check.topic} className={`check check--${check.tone}`}>
            <span className="check__dot" aria-hidden="true" />
            <span className="check__text">
              <span className="check__title">{check.title}</span>
              {check.detail && <span className="check__detail">{check.detail}</span>}
            </span>
          </li>
        ))}
      </ul>
    </section>
  );
}

function Disclosure({ title, children }: { title: string; children: ReactNode }) {
  return (
    <details className="disclosure">
      <summary className="disclosure__summary">{title}</summary>
      <div className="disclosure__body">{children}</div>
    </details>
  );
}

function Details({ data, current }: { data: ReviewData; current: ActionLoad[] }) {
  const { enquiry } = data;
  const blocked = enquiry.extraction_status !== "ok";
  const classification = classificationWords(enquiry);
  const missing = missingWords(enquiry);
  const duplicates = duplicateWords(enquiry.duplicate_status, enquiry.duplicate_reason);
  const loaded = current.filter(isLoaded).map((load) => load.detail);
  const basis = loaded[0];
  return (
    <>
      <Disclosure title="What the AI read from the email">
        {blocked ? (
          <p>{blockWords(enquiry.block_reason)}</p>
        ) : (
          <dl className="facts">
            {enquiry.summary && <Fact label="Summary" value={enquiry.summary} />}
            <Fact label="Contact" value={enquiry.contact_name} />
            <Fact label="Company" value={enquiry.company} />
            <Fact label="Request" value={intentWords(enquiry.intent)} />
          </dl>
        )}
        <dl className="facts">
          {enquiry.sender && <Fact label="From" value={enquiry.sender} />}
          {enquiry.received_at && <Fact label="Received" value={dateTime(enquiry.received_at)} />}
        </dl>
        <p className="disclosure__note">LeadOps keeps only the summary. The full email stays in Gmail.</p>
      </Disclosure>

      {!blocked && (
        <Disclosure title="Why this assessment and priority">
          <dl className="facts">
            {classification && <Fact label="Assessment" value={classification.title} note={classification.reason} />}
            <Fact
              label="Your services"
              value={enquiry.services.length ? enquiry.services.join(", ") : "None of your services matched"}
            />
            {missing.length > 0 && <Fact label="Missing" value={missing.join(", ")} />}
            {enquiry.priority && (
              <Fact label="Priority" value={PRIORITY_WORD[priorityOf(enquiry) ?? "medium"]} note={priorityExplanation(enquiry)} />
            )}
          </dl>
          <p className="disclosure__note">Decided by fixed rules and your business profile, not by the AI.</p>
        </Disclosure>
      )}

      {!blocked && enquiry.classification !== "not_a_lead" && (
        <Disclosure title="How Salesforce was searched">
          <p className="disclosure__lead">{duplicates.title}</p>
          {duplicates.reason && <p>{duplicates.reason}</p>}
          {basis ? (
            <>
              <dl className="facts">
                {basis.searches.map((search) => (
                  <Fact key={`${search.criterion}:${search.value}`} label={searchLabel(search.criterion)} value={search.value} />
                ))}
                {basis.candidate_ids.map((id, index) => (
                  <Fact key={id} label={`Matching record ${index + 1}`} value={id} />
                ))}
              </dl>
              <p className="disclosure__note">The searches run again just before anything is added.</p>
            </>
          ) : (
            <p className="disclosure__note">The search details are kept only with a prepared change, and none was prepared.</p>
          )}
        </Disclosure>
      )}

      {enquiry.actions.length > 0 && <History enquiry={enquiry} />}

      <Disclosure title="Technical details">
        <dl className="facts facts--technical">
          <Fact label="Gmail message" value={enquiry.gmail_id} />
          {loaded.map((action) => (
            <TechnicalStep key={action.row_id} action={action} />
          ))}
        </dl>
      </Disclosure>
    </>
  );
}

type HistoryState = { kind: "loading" } | { kind: "error" } | { kind: "ready"; events: ActivityEvent[] };

/** Every recorded status change of this enquiry's proposed changes, newest first. Read
 * when the section is opened, and again whenever a change moves on while it is open. */
function History({ enquiry }: { enquiry: Enquiry }) {
  const [open, setOpen] = useState(false);
  const [state, setState] = useState<HistoryState>({ kind: "loading" });
  const version = enquiry.actions.map((action) => `${action.row_id}:${action.status}:${action.updated_at}`).join("|");

  useEffect(() => {
    if (!open) return;
    let current = true;
    getJson<ActivityEvent[]>(`/api/enquiries/${encodeURIComponent(enquiry.gmail_id)}/activity`).then(
      (events) => current && setState({ kind: "ready", events }),
      () => current && setState({ kind: "error" }),
    );
    return () => {
      current = false;
    };
  }, [open, version, enquiry.gmail_id]);

  return (
    <details className="disclosure" onToggle={(event) => setOpen(event.currentTarget.open)}>
      <summary className="disclosure__summary">History</summary>
      <div className="disclosure__body">
        {state.kind === "loading" && <p className="disclosure__note">Loading…</p>}
        {state.kind === "error" && <p className="disclosure__note">The history couldn't be loaded.</p>}
        {state.kind === "ready" && (
          <ul className="activity-list">
            {state.events.map((event) => {
              const line = eventLine(event);
              return (
                <ActivityRow key={event.event_id} tone={line.tone} time={dateTime(event.at)} dateTime={event.at} text={line.text} />
              );
            })}
          </ul>
        )}
      </div>
    </details>
  );
}

function TechnicalStep({ action }: { action: ActionDetail }) {
  const prefix = `${actionTitle(action)} ·`;
  return (
    <>
      <Fact label={`${prefix} Salesforce object`} value={action.sobject} />
      <Fact label={`${prefix} action`} value={`${action.row_id} (version ${action.version}), attempts ${action.attempts}`} />
      {action.who?.record_id && <Fact label={`${prefix} linked record`} value={action.who.record_id} />}
      {action.allow_duplicate_save !== null && (
        <Fact
          label={`${prefix} duplicate rule`}
          value={action.allow_duplicate_save ? "may be overridden" : "is respected"}
        />
      )}
      {action.external_id && <Fact label={`${prefix} Salesforce record`} value={action.external_id} />}
      {orderedFields(action).map((item) => (
        <Fact key={item.name} label={`${prefix} ${fieldLabel(action.sobject, item.name)} (${item.name})`} value={item.value} />
      ))}
      <Fact label={`${prefix} payload hash`} value={action.payload_hash} />
    </>
  );
}

function FailedDetails({ enquiry }: { enquiry: Enquiry }) {
  return (
    <Disclosure title="Technical details">
      <dl className="facts facts--technical">
        {enquiry.sender && <Fact label="From" value={enquiry.sender} />}
        {enquiry.received_at && <Fact label="Received" value={dateTime(enquiry.received_at)} />}
        <Fact label="What went wrong" value={enquiry.error_code} />
        <Fact label="Gmail message" value={enquiry.gmail_id} />
      </dl>
    </Disclosure>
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
