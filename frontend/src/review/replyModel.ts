import type { Reply, ReplyVersion } from "../api/client";

/** Statuses in which the reply can still be edited and approved. */
export const EDITABLE = new Set(["proposed", "approved", "expired"]);

const WARNINGS: Record<string, string> = {
  number_not_stated: "contains a number the customer didn't give",
  currency_or_percent: "mentions a price, currency or percentage",
  date_not_stated: "mentions a day or date the customer didn't give",
  availability_or_commitment: "commits to availability, a start, a booking or a guarantee",
  follow_up_promise: "promises to get back to the customer or contact them",
  contact_details: "contains a link, an email address or a phone number",
  placeholder: "may contain an unfilled placeholder, such as [Name]",
  missing_required_question: "may not ask the question the customer still needs to answer",
};

/** One check warning on text a person wrote, as a phrase after "The reply …". */
export function warningWords(code: string): string {
  return WARNINGS[code] ?? `has a check finding (${code})`;
}

const BLOCKS: Record<string, string> = {
  empty_body: "The reply is empty.",
  body_too_long: "The reply is too long: 10,000 characters at most.",
  irregular_characters:
    "The reply contains invisible or control characters, which can hide or reorder text. Retype the affected part.",
};

/** Why an edit could not be kept (the API's reply_blocked detail, comma-separated). */
export function blockWords(detail: string | null): string {
  const codes = (detail ?? "").split(",").filter(Boolean);
  const words = codes.map((code) => BLOCKS[code] ?? "The reply did not pass a safety check.");
  return words.length ? words.join(" ") : "The reply did not pass a safety check.";
}

const SOURCES: Record<string, string> = {
  ai: "Written by LeadOps and checked",
  edited: "Edited by you",
  manual: "Written by you",
};

export function sourceWords(source: string | null | undefined): string | null {
  return source ? (SOURCES[source] ?? null) : null;
}

const TOPICS: Record<string, string> = {
  business_need: "which service they need",
  company: "their company name",
};

/** What a clarification asks the customer for. */
export function askingFor(reply: Reply): string | null {
  if (reply.draft_kind !== "clarification" || reply.required_topics.length === 0) return null;
  const topics = reply.required_topics.map((topic) => TOPICS[topic] ?? topic);
  return `This reply asks the customer for ${topics.join(" and ")}.`;
}

const NO_RECIPIENT: Record<string, string> = {
  multiple_reply_to: "The email asks for replies to several addresses, so LeadOps didn't pick one.",
  no_reply_address: "The email came from a no-reply address.",
  unusable_address: "The address the email came from can't be used for a reply.",
};

export function noRecipientWords(reason: string | null): string {
  const why = reason ? (NO_RECIPIENT[reason] ?? "LeadOps couldn't choose a reply address.") : "";
  return `${why} Reply from Gmail yourself if a reply is needed.`.trim();
}

/** Where the recipient comes from, in words. */
export function recipientNote(reply: Reply): string {
  return reply.recipient_source === "reply_to"
    ? "The Reply-To address the customer set"
    : "The address the email came from";
}

export function statedEmailNote(reply: Reply): string | null {
  return reply.stated_email_differs
    ? "The customer also wrote a different email address in their message. LeadOps replies to the address above; reply from Gmail if the other one is right."
    : null;
}

/** A problem with a saving attempt, and the move that resolves it. */
export interface ReplyProblem {
  text: string;
  action: "reconcile" | "retry" | null;
}

export function replyProblem(current: ReplyVersion): ReplyProblem | null {
  switch (current.status) {
    case "outcome_unknown":
      return {
        text: "It isn't confirmed whether the draft was saved in Gmail. Check Gmail before anything else.",
        action: "reconcile",
      };
    case "failed":
      return current.error_code === "draft_exists"
        ? { text: "A LeadOps draft for this reply is already in Gmail. Check it before anything else.", action: "reconcile" }
        : { text: "Gmail didn't accept the draft. Nothing was saved.", action: null };
    case "not_sent":
      return { text: "The draft wasn't saved: Gmail couldn't be reached. Nothing was created.", action: "retry" };
    case "retry_allowed":
      return { text: "Gmail has no copy of this draft, so it can be saved again.", action: "retry" };
    case "needs_review":
      return {
        text:
          current.error_code === "message_missing"
            ? "The customer's email is no longer in Gmail, so the draft wasn't saved."
            : "Gmail holds a different draft for this reply. Please look at it in Gmail.",
        action: null,
      };
    default:
      return null;
  }
}

const ERRORS: Record<string, string> = {
  warnings_not_acknowledged: "Confirm that you have checked the warnings first.",
  hash_mismatch: "This reply changed since the page loaded. It has been refreshed; check it again.",
  not_editable: "This reply can't be changed any more.",
  reply_exists: "There is already a reply for this enquiry.",
  mail_unavailable: "The Gmail connection couldn't be started. Nothing was saved or sent.",
  network: "LeadOps couldn't be reached. Nothing was changed.",
};

export function replyErrorWords(code: string, detail: string | null): string {
  if (code === "reply_blocked") return blockWords(detail);
  return ERRORS[code] ?? "That didn't work. Nothing was saved or sent.";
}
