import type { Enquiry, Reply, ReplyVersion } from "../api/client";
import { shortNameOf, type ActionDetail } from "./model";
import { EDITABLE } from "./replyModel";

// The enquiry's whole plan: the Salesforce changes and the customer reply, approved
// together or one by one. Every request still names the exact version (hash) shown; a
// proposal left out of an approval is never approved by it.

/** Salesforce statuses that wait for a fresh decision. One plan request covers exactly these. */
export const FRESH = new Set(["proposed", "expired"]);
const FINISHED = new Set(["succeeded", "rejected", "superseded"]);

export const REPLY_ITEM = "reply";
/** A proposal in the plan: a Salesforce action's row ID, or the reply. */
export type ItemKey = number | typeof REPLY_ITEM;

export function freshActions(crm: ActionDetail[]): ActionDetail[] {
  return crm.filter((action) => FRESH.has(action.status));
}

/** The reply version a person can approve now, or null. */
export function approvableReply(reply: Reply | null): ReplyVersion | null {
  const current = reply?.current;
  if (!reply || reply.recipient === null || !current || !EDITABLE.has(current.status)) return null;
  return current;
}

/** The new lead a task needs, while that lead still waits for a decision. */
export function pendingDependency(action: ActionDetail, crm: ActionDetail[]): ActionDetail | null {
  const id = action.dependency?.row_id;
  if (id === undefined || id === null) return null;
  return crm.find((candidate) => candidate.row_id === id && FRESH.has(candidate.status)) ?? null;
}

/** Whether one approval can cover the open proposals: no Salesforce change is part-way
 * (approved, being added, uncertain or failed), no task has lost its lead, and there
 * is something to approve. Otherwise each open move is offered on its own. */
export function canApproveTogether(crm: ActionDetail[], reply: Reply | null): boolean {
  if (crm.some((action) => !FRESH.has(action.status) && !FINISHED.has(action.status))) return false;
  const fresh = freshActions(crm);
  const usable = new Set(["succeeded", ...FRESH]);
  if (fresh.some((action) => action.dependency && !usable.has(action.dependency.status))) return false;
  return fresh.length > 0 || approvableReply(reply) !== null;
}

/** The proposals one approval can include. */
export function selectableKeys(crm: ActionDetail[], reply: Reply | null): ItemKey[] {
  const keys: ItemKey[] = freshActions(crm).map((action) => action.row_id);
  if (approvableReply(reply)) keys.push(REPLY_ITEM);
  return keys;
}

export interface Included {
  actions: ActionDetail[];
  reply: ReplyVersion | null;
}

/** What one approval covers, given what the person left out. A task is left out together
 * with the new lead it is linked to. */
export function included(crm: ActionDetail[], reply: Reply | null, excluded: ReadonlySet<ItemKey>): Included {
  const actions = freshActions(crm).filter((action) => {
    if (excluded.has(action.row_id)) return false;
    const lead = pendingDependency(action, crm);
    return !(lead && excluded.has(lead.row_id));
  });
  const version = approvableReply(reply);
  return { actions, reply: version && !excluded.has(REPLY_ITEM) ? version : null };
}

/** Why a proposal is not part of the approval, or null when it is. */
export function leftOutReason(
  action: ActionDetail,
  crm: ActionDetail[],
  excluded: ReadonlySet<ItemKey>,
): "excluded" | "with_lead" | null {
  if (!FRESH.has(action.status)) return null;
  if (excluded.has(action.row_id)) return "excluded";
  const lead = pendingDependency(action, crm);
  return lead && excluded.has(lead.row_id) ? "with_lead" : null;
}

export type PlanStep =
  | { kind: "plan"; actions: ActionDetail[] }
  | { kind: "approve_and_add"; action: ActionDetail }
  | { kind: "save_reply"; version: ReplyVersion; acknowledged: boolean };

/** The requests one approval sends, in order. When every waiting Salesforce change is
 * included, one plan request approves and runs them (it must list exactly those). When
 * some are left out, each included change is approved and added on its own. The reply
 * follows, approved and saved on its own; it does not depend on the Salesforce changes,
 * so it is sent even when one of them did not succeed. acknowledged confirms the check
 * warnings shown on a person's text. */
export function stepsFor(crm: ActionDetail[], chosen: Included, acknowledged: boolean): PlanStep[] {
  const steps: PlanStep[] = [];
  if (chosen.actions.length > 0) {
    if (chosen.actions.length === freshActions(crm).length) steps.push({ kind: "plan", actions: chosen.actions });
    else for (const action of chosen.actions) steps.push({ kind: "approve_and_add", action });
  }
  if (chosen.reply) steps.push({ kind: "save_reply", version: chosen.reply, acknowledged });
  return steps;
}

// Words

function joinWords(words: string[]): string {
  if (words.length <= 1) return words[0] ?? "";
  return `${words.slice(0, -1).join(", ")} and ${words.at(-1)}`;
}

/** The reply's title in the plan, read after "LeadOps is ready to". */
export function replyTitle(enquiry: Enquiry, crm: ActionDetail[], reply: Reply): string {
  const name = shortNameOf(enquiry, crm);
  if (reply.recipient === null) return `Reply to ${name}`;
  if (!reply.current && reply.can_compose) return `Write a reply to ${name}`;
  if (reply.draft_kind === "clarification") {
    const topics = reply.required_topics.map((topic) => TOPICS[topic] ?? topic);
    return topics.length ? `Ask ${name} for ${joinWords(topics)}` : `Ask ${name} for the missing details`;
  }
  return `Reply to ${name}`;
}

const TOPICS: Record<string, string> = {
  business_need: "the service they need",
  company: "their company name",
};

/** What one approval will do, as one sentence. */
export function approvalSummary(enquiry: Enquiry, crm: ActionDetail[], chosen: Included, reply: Reply | null): string {
  const name = shortNameOf(enquiry, crm);
  const parts: string[] = [];
  for (const action of chosen.actions) {
    parts.push(action.sobject === "Lead" ? `add ${name} to Salesforce` : "create the follow-up task");
  }
  if (chosen.reply) {
    parts.push(
      reply?.draft_kind === "clarification"
        ? "save the clarification email to your Gmail drafts"
        : "save the reply to your Gmail drafts",
    );
  }
  if (parts.length === 0) return "Choose at least one proposal to approve.";
  return `LeadOps will ${joinWords(parts)}.`;
}

/** What stays untouched by this approval, in words. */
export function approvalReassurance(chosen: Included, anythingDone: boolean): string {
  const nothingYet = anythingDone ? "The other changes have not been made yet." : "Nothing has been changed yet.";
  return chosen.reply
    ? `${nothingYet} No email is sent: you review and send the reply from Gmail.`
    : nothingYet;
}

/** The proposals left out, in words, or null. */
export function leftOutSummary(crm: ActionDetail[], reply: Reply | null, chosen: Included): string | null {
  const names: string[] = [];
  for (const action of freshActions(crm)) {
    if (!chosen.actions.includes(action)) names.push(action.sobject === "Lead" ? "the new lead" : "the follow-up task");
  }
  if (approvableReply(reply) && !chosen.reply) names.push("the reply");
  if (names.length === 0) return null;
  return `Left out: ${joinWords(names)}. ${names.length === 1 ? "It stays" : "They stay"} here for later; nothing is declined.`;
}

export interface Outcome {
  key: string;
  title: string;
  detail: string | null;
}

function field(action: ActionDetail, name: string): string | null {
  return action.fields.find((candidate) => candidate.name === name)?.value ?? null;
}

/** What LeadOps actually did for this enquiry: only changes that succeeded. */
export function outcomes(crm: ActionDetail[], reply: Reply | null): Outcome[] {
  const done: Outcome[] = [];
  for (const action of crm) {
    if (action.status !== "succeeded") continue;
    if (action.sobject === "Lead") {
      const name = [field(action, "FirstName"), field(action, "LastName")].filter(Boolean).join(" ");
      done.push({
        key: String(action.row_id),
        title: "Lead added to Salesforce",
        detail: [name, field(action, "Company")].filter(Boolean).join(" · ") || null,
      });
    } else {
      const subject = field(action, "Subject");
      done.push({ key: String(action.row_id), title: "Follow-up task created", detail: subject ? `“${subject}”` : null });
    }
  }
  if (reply?.current?.status === "succeeded") {
    done.push({
      key: REPLY_ITEM,
      title: "Customer response saved to Gmail drafts",
      detail: reply.recipient ? `To ${reply.recipient}` : null,
    });
  }
  return done;
}

/** The status line of a Salesforce change left out of the approval. */
export function leftOutWords(reason: "excluded" | "with_lead"): string {
  return reason === "excluded"
    ? "Left out of this approval"
    : "Left out with the new lead it belongs to";
}

/** Gmail's drafts folder for the signed-in account. */
export const GMAIL_DRAFTS_URL = "https://mail.google.com/mail/#drafts";

