import { useEffect, useState, type ReactNode } from "react";

import { ApiError, postJson, type Enquiry, type Reply, type SaveReplyResult } from "../api/client";
import { isDemo } from "../demo";
import type { ActionDetail } from "../review/model";
import { approvableReply, replyTitle } from "../review/planModel";
import {
  askingFor,
  noRecipientWords,
  recipientNote,
  replyErrorWords,
  replyProblem,
  sourceWords,
  statedEmailNote,
  warningWords,
} from "../review/replyModel";
import type { Reviewer } from "../reviewer";

type Busy = "save" | "approve" | "decline" | "compose" | "reconcile" | "retry";

/** The customer reply as an email: fixed recipient and subject, the text to read, and
 * an explicit edit. Inside a joint approval its own approval is the plan's button;
 * otherwise it carries its own. Approving saves a Gmail draft; LeadOps never sends. */
export function ReplyItem({
  enquiry,
  crm,
  reply,
  reviewer,
  together,
  marker,
  leftOut,
  acknowledged,
  onAcknowledge,
  onEditing,
  locked,
  onChanged,
}: {
  enquiry: Enquiry;
  crm: ActionDetail[];
  reply: Reply;
  reviewer: Reviewer;
  /** Part of a joint approval: approved with the plan's button. */
  together: boolean;
  marker: ReactNode;
  leftOut: boolean;
  acknowledged: boolean;
  onAcknowledge: (value: boolean) => void;
  onEditing: (value: boolean) => void;
  /** Another request for this enquiry is running. */
  locked: boolean;
  onChanged: () => Promise<void> | void;
}) {
  const current = reply.current;
  const [text, setText] = useState(current?.body ?? "");
  const [editing, setEditing] = useState(false);
  const [composing, setComposing] = useState(false);
  const [busy, setBusy] = useState<Busy | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [confirmingDecline, setConfirmingDecline] = useState(false);

  // A new version (after an edit or a refresh) replaces what is in the editor.
  useEffect(() => {
    setText(current?.body ?? "");
    setEditing(false);
  }, [current?.row_id, current?.payload_hash, current?.body]);

  const approvable = approvableReply(reply);
  const writing = reply.recipient !== null && current === null && reply.can_compose;
  const showComposer = writing || composing;
  const open = editing || showComposer;
  useEffect(() => {
    onEditing(open);
    return () => onEditing(false);
  }, [open, onEditing]);

  const base = `/api/enquiries/${encodeURIComponent(enquiry.gmail_id)}/reply`;
  const run = async (operation: Busy, call: () => Promise<unknown>) => {
    setBusy(operation);
    setNotice(null);
    try {
      await call();
      setComposing(false);
      setEditing(false);
      setConfirmingDecline(false);
      await onChanged();
    } catch (error) {
      const failure = error instanceof ApiError ? error : new ApiError("unexpected_response", null);
      setNotice(replyErrorWords(failure.code, failure.detail));
      if (failure.code === "hash_mismatch") await onChanged();
    } finally {
      setBusy(null);
    }
  };

  const reviewerId = reviewer.reviewerId;
  const problem = current ? replyProblem(current) : null;
  const declined = current?.status === "rejected";
  const executing = current?.status === "executing";
  const warnings = approvable && !editing ? approvable.warnings : [];
  const disabled = busy !== null || locked;
  const dirty = editing && text.trim() !== (current?.body ?? "").trim();
  const asking = askingFor(reply);
  const stated = statedEmailNote(reply);
  const title = replyTitle(enquiry, crm, reply);
  // The demonstration's replies are hand-written examples, never model output.
  const source =
    current?.source === "ai" && isDemo()
      ? "Hand-written demo example standing in for the AI, checked by LeadOps"
      : sourceWords(current?.source);

  let summary: string;
  if (reply.recipient === null) summary = noRecipientWords(reply.no_recipient_reason);
  else if (writing && reply.ai_draft_status === "blocked") {
    summary =
      `${isDemo() ? "The demo's example AI draft" : "LeadOps wrote a reply, but it"} didn't pass the safety checks, so it was discarded. Write the response yourself; it is checked before you approve it.`;
  } else if (showComposer) summary = "Write the response yourself; it is checked before you approve it.";
  else if (approvable) {
    summary =
      reply.draft_kind === "clarification"
        ? "A clarification email. Save to your Gmail drafts for you to review and send."
        : "Save to your Gmail drafts for you to review and send.";
  } else summary = reply.draft_kind === "clarification" ? "A clarification email for your Gmail drafts" : "A reply for your Gmail drafts";

  return (
    <article className={marker ? "step step--reply" : "step step--single step--reply"} aria-labelledby="reply-heading">
      {marker && <span className="plan-item__marker">{marker}</span>}
      <div className="step__body">
        <h3 id="reply-heading" className="step__title">
          {title}
        </h3>
        <p className="step__summary">{summary}</p>
        {leftOut && (
          <p className="step-status step-status--closed">
            <span className="step-status__dot" aria-hidden="true" />
            Left out of this approval
          </p>
        )}
        {executing && (
          <p className="step-status">
            <span className="step-status__dot" aria-hidden="true" />
            Saving to Gmail drafts now
          </p>
        )}
        {declined && !composing && (
          <p className="step-status step-status--closed">
            <span className="step-status__dot" aria-hidden="true" />
            Declined. Nothing was saved.
          </p>
        )}
        {problem && (
          <p className="step-status step-status--problem">
            <span className="step-status__dot" aria-hidden="true" />
            {problem.text}
          </p>
        )}

        {reply.recipient !== null && (
          <MailPreview
            reply={reply}
            body={
              open ? (
                <label className="reply-editor">
                  <span className="reply-editor__label">{showComposer ? "Your reply" : "Message"}</span>
                  <textarea
                    className="reply-editor__text"
                    value={text}
                    rows={Math.min(18, Math.max(8, text.split("\n").length + 2))}
                    disabled={disabled}
                    onChange={(event) => setText(event.target.value)}
                  />
                </label>
              ) : current?.body && !declined ? (
                <div className="mail-preview__text">{current.body}</div>
              ) : null
            }
            footer={!open && current && source && !declined ? (
              <>
                {source}
                {current.version > 1 ? ` · version ${current.version}` : ""}
              </>
            ) : null}
          />
        )}

        {stated && reply.recipient !== null && <p className="reply-note">{stated}</p>}
        {asking && reply.recipient !== null && <p className="reply-note">{asking}</p>}

        {warnings.length > 0 && (
          <div className="reply-warnings" role="group" aria-label="Check before approving">
            <p className="reply-warnings__title">Check before approving. The reply:</p>
            <ul>
              {warnings.map((code) => (
                <li key={code}>{warningWords(code)}</li>
              ))}
            </ul>
            <label className="reply-warnings__confirm">
              <input
                type="checkbox"
                checked={acknowledged}
                disabled={disabled}
                onChange={(event) => onAcknowledge(event.target.checked)}
              />
              I've checked these points and want to keep them
            </label>
          </div>
        )}

        {notice && (
          <p className="approval-area__notice" role="alert">
            {notice}
          </p>
        )}

        <div className="item-actions">
          {confirmingDecline && approvable ? (
            <div className="decline-confirm" role="group" aria-label="Confirm declining the reply">
              <span className="decline-confirm__question">Decline this reply?</span>
              <button
                type="button"
                className="text-action text-action--danger"
                disabled={disabled}
                onClick={() =>
                  void run("decline", () =>
                    postJson(`/api/actions/${approvable.row_id}/reject`, {
                      payload_hash: approvable.payload_hash,
                      reviewer_id: reviewerId,
                    }),
                  )
                }
              >
                Yes, decline
              </button>
              <button type="button" className="text-action" disabled={disabled} onClick={() => setConfirmingDecline(false)}>
                Cancel
              </button>
            </div>
          ) : editing && approvable ? (
            <>
              <button
                type="button"
                className="secondary-button"
                disabled={disabled || !dirty}
                onClick={() =>
                  void run("save", () =>
                    postJson<Reply>(`${base}/revise`, {
                      row_id: approvable.row_id,
                      payload_hash: approvable.payload_hash,
                      body: text,
                      reviewer_id: reviewerId,
                    }),
                  )
                }
              >
                {busy === "save" ? "Saving changes…" : "Save changes"}
              </button>
              <button
                type="button"
                className="text-action"
                disabled={disabled}
                onClick={() => {
                  setText(current?.body ?? "");
                  setEditing(false);
                }}
              >
                Cancel
              </button>
              <span className="item-actions__note">Approving covers exactly the saved text.</span>
            </>
          ) : approvable ? (
            <>
              {!together && (
                <button
                  type="button"
                  className="approve-button"
                  disabled={disabled || (warnings.length > 0 && !acknowledged)}
                  onClick={() =>
                    void run("approve", () =>
                      postJson<SaveReplyResult>(`${base}/save`, {
                        row_id: approvable.row_id,
                        payload_hash: approvable.payload_hash,
                        reviewer_id: reviewerId,
                        acknowledge_warnings: acknowledged,
                      }),
                    )
                  }
                >
                  {busy === "approve" ? "Saving to Gmail…" : "Approve & save to Gmail drafts"}
                </button>
              )}
              <button type="button" className="secondary-button" disabled={disabled} onClick={() => setEditing(true)}>
                Edit response
              </button>
              <button type="button" className="text-action" disabled={disabled} onClick={() => setConfirmingDecline(true)}>
                Decline
              </button>
            </>
          ) : showComposer ? (
            <>
              <button
                type="button"
                className="secondary-button"
                disabled={disabled || text.trim() === ""}
                onClick={() =>
                  void run("compose", () => postJson<Reply>(`${base}/compose`, { body: text, reviewer_id: reviewerId }))
                }
              >
                {busy === "compose" ? "Saving…" : "Save reply"}
              </button>
              {composing && (
                <button type="button" className="text-action" disabled={disabled} onClick={() => setComposing(false)}>
                  Cancel
                </button>
              )}
              <span className="item-actions__note">Nothing is sent. You approve the saved text next.</span>
            </>
          ) : declined && reply.can_compose ? (
            <button
              type="button"
              className="text-action"
              disabled={disabled}
              onClick={() => {
                setText("");
                setComposing(true);
              }}
            >
              Write a reply yourself
            </button>
          ) : problem?.action && current ? (
            <button
              type="button"
              className="approve-button"
              disabled={disabled}
              onClick={() =>
                void run(problem.action!, () =>
                  problem.action === "reconcile"
                    ? postJson(`/api/actions/${current.row_id}/reconcile`, { payload_hash: current.payload_hash })
                    : postJson(`/api/actions/${current.row_id}/retry`, {
                        payload_hash: current.payload_hash,
                        reviewer_id: reviewerId,
                      }),
                )
              }
            >
              {problem.action === "reconcile" ? "Check Gmail" : "Try again"}
            </button>
          ) : null}
        </div>
      </div>
    </article>
  );
}

/** The reply as the customer would receive it: recipient, subject and text. */
export function MailPreview({ reply, body, footer }: { reply: Reply; body: ReactNode; footer?: ReactNode }) {
  return (
    <div className="mail-preview" role="group" aria-label="Email preview">
      <dl className="mail-preview__head">
        <div className="mail-preview__row">
          <dt>To</dt>
          <dd>
            <span className="mail-preview__value">{reply.recipient}</span>
            <span className="mail-preview__note">{recipientNote(reply)}</span>
          </dd>
        </div>
        <div className="mail-preview__row">
          <dt>Subject</dt>
          <dd>
            <span className="mail-preview__value">{reply.subject}</span>
          </dd>
        </div>
      </dl>
      {body && <div className="mail-preview__body">{body}</div>}
      {footer && <p className="mail-preview__foot">{footer}</p>}
    </div>
  );
}
