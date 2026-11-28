import type { components } from "../api/schema";
import type { Enquiry, SyncRun } from "../api/client";
import { REPLY_KIND } from "../api/client";

export type ActivityEvent = components["schemas"]["ActivityEventOut"];
export type Activity = components["schemas"]["ActivityOut"];

/** done: something was added; problem: a person should look; plain: everything else. */
export type Tone = "done" | "problem" | "plain";

export interface Entry {
  key: string;
  at: string;
  tone: Tone;
  text: string;
  /** Who decided, when people did. */
  detail: string | null;
  /** The status changes summarised, newest first (none for a Gmail check). */
  events: ActivityEvent[];
  /** The enquiry the entry belongs to, when it is about one. */
  enquiry: Enquiry | null;
}

function thing(event: ActivityEvent): string {
  if (event.kind === REPLY_KIND) return "the reply draft";
  return event.kind === "crm.create_lead" ? "the new lead" : "the follow-up task";
}

/** One status change of a customer reply: saved to Gmail drafts, never sent. */
function replyEventLine(event: ActivityEvent, who: string | null): { text: string; tone: Tone } | null {
  switch (event.to_status) {
    case "executing":
      return { text: "LeadOps started saving the reply as a Gmail draft", tone: "plain" };
    case "succeeded":
      return { text: "The reply was saved as a Gmail draft (not sent)", tone: "done" };
    case "failed":
      return { text: "Gmail didn't accept the reply draft", tone: "problem" };
    case "not_sent":
      return { text: "The reply draft wasn't saved in Gmail", tone: "problem" };
    case "outcome_unknown":
      return { text: "It isn't confirmed whether the reply draft was saved in Gmail", tone: "problem" };
    case "retry_allowed":
      return who
        ? { text: `${who} allowed another try at the reply draft`, tone: "plain" }
        : { text: "Gmail has no copy of the reply draft, so it can be saved again", tone: "plain" };
    case "superseded":
      return { text: "The reply was replaced by an edited version", tone: "plain" };
    default:
      return null;
  }
}

function capitalised(text: string): string {
  return text.charAt(0).toUpperCase() + text.slice(1);
}

/** The person behind a status change, or null when LeadOps itself made it. */
function person(actor: string): string | null {
  return actor.startsWith("human:") ? actor.slice("human:".length) : null;
}

/** One status change of one proposed Salesforce change, in plain words. */
export function eventLine(event: ActivityEvent): { text: string; tone: Tone } {
  const what = thing(event);
  const who = person(event.actor);
  if (event.kind === REPLY_KIND) {
    const line = replyEventLine(event, who);
    if (line) return line;
  }
  switch (event.to_status) {
    case "proposed":
      return { text: `LeadOps proposed ${what}`, tone: "plain" };
    case "approved":
      return { text: `${who ?? "Someone"} approved ${what}`, tone: "plain" };
    case "rejected":
      return { text: `${who ?? "Someone"} declined ${what}`, tone: "plain" };
    case "superseded":
      return { text: `${capitalised(what)} was replaced by an updated version`, tone: "plain" };
    case "expired":
      return event.from_status === "approved"
        ? { text: `The approval of ${what} ran out before it was added`, tone: "plain" }
        : { text: `${capitalised(what)} ran out before it was approved`, tone: "plain" };
    case "executing":
      return {
        text: event.attempt > 1 ? `LeadOps tried again to add ${what} to Salesforce` : `LeadOps started adding ${what} to Salesforce`,
        tone: "plain",
      };
    case "succeeded":
      return { text: `${capitalised(what)} was added to Salesforce`, tone: "done" };
    case "failed":
      return { text: `Salesforce didn't accept ${what}`, tone: "problem" };
    case "not_sent":
      return { text: `${capitalised(what)} wasn't sent to Salesforce`, tone: "problem" };
    case "outcome_unknown":
      return { text: `It isn't confirmed whether ${what} was saved in Salesforce`, tone: "problem" };
    case "retry_allowed":
      return who
        ? { text: `${who} allowed another try at ${what}`, tone: "plain" }
        : { text: `Salesforce has no record of ${what}, so it can be tried again`, tone: "plain" };
    case "needs_review":
      return { text: `${capitalised(what)} needs a person to check it`, tone: "problem" };
    default:
      return { text: `${capitalised(what)} changed status`, tone: "plain" };
  }
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** One Gmail check, in plain words. */
export function syncLine(run: SyncRun): { text: string; tone: Tone } {
  if (run.status === "running") return { text: "Checking Gmail for new enquiries", tone: "plain" };
  if (run.status !== "completed") return { text: "A Gmail check didn't finish", tone: "problem" };
  const parts = [run.processed > 0 ? `${plural(run.processed, "new enquiry", "new enquiries")} read` : "nothing new"];
  if (run.failed > 0) parts.push(`${plural(run.failed, "email", "emails")} couldn't be read`);
  return { text: `Checked Gmail: ${parts.join(", ")}`, tone: run.failed > 0 ? "problem" : "plain" };
}

// Grouping: the status changes of one piece of work become one summary line.

/** Events further apart than this belong to different pieces of work. */
const GAP_MS = 2 * 60_000;

const PROBLEM = new Set(["failed", "not_sent", "outcome_unknown", "needs_review"]);

function isProposal(event: ActivityEvent): boolean {
  return event.to_status === "proposed" || event.to_status === "superseded";
}

function isRetryAllowedByPerson(event: ActivityEvent): boolean {
  return event.to_status === "retry_allowed" && (event.from_status === "failed" || event.from_status === "not_sent");
}

/** Whether event belongs to the same piece of work as the group so far (oldest first). */
function continues(group: ActivityEvent[], event: ActivityEvent): boolean {
  const previous = group[group.length - 1]!;
  if (previous.enquiry_id !== event.enquiry_id) return false;
  if (Date.parse(event.at) - Date.parse(previous.at) > GAP_MS) return false;
  if (isProposal(previous) !== isProposal(event)) return false;
  // Each of these is its own step: checking Salesforce after an unconfirmed outcome,
  // an approval running out, a person allowing another attempt, and a decline after work.
  if (event.from_status === "outcome_unknown" || event.to_status === "expired" || isRetryAllowedByPerson(event)) return false;
  if (event.to_status === "rejected" && group.some((item) => item.to_status !== "rejected")) return false;
  // A further attempt belongs only to the retry a person allowed just before it.
  if (event.to_status === "executing" && event.attempt > 1) {
    return isRetryAllowedByPerson(previous) && previous.row_id === event.row_id;
  }
  return true;
}

function thingName(kind: string): string {
  if (kind === REPLY_KIND) return "reply draft";
  return kind === "crm.create_lead" ? "lead" : "follow-up task";
}

const REPLY_OUTCOMES: Record<string, string> = {
  succeeded: "saved in Gmail (not sent)",
  failed: "not accepted by Gmail",
  not_sent: "not saved in Gmail",
  outcome_unknown: "not confirmed in Gmail",
  executing: "being saved in Gmail",
  approved: "approved, not saved yet",
};

/** Where one change ended up within the group, in words. */
function outcome(last: ActivityEvent): string {
  if (last.kind === REPLY_KIND && REPLY_OUTCOMES[last.to_status]) return REPLY_OUTCOMES[last.to_status]!;
  switch (last.to_status) {
    case "succeeded":
      return "added to Salesforce";
    case "failed":
      return "not accepted by Salesforce";
    case "not_sent":
      return "not sent to Salesforce";
    case "outcome_unknown":
      return "not confirmed in Salesforce";
    case "needs_review":
      return "needs checking";
    case "rejected":
      return "declined";
    case "executing":
      return "being added to Salesforce";
    case "approved":
      return "approved, not added yet";
    case "retry_allowed":
      return last.actor.startsWith("human:") ? "can be tried again" : "not found in Salesforce, can be tried again";
    case "expired":
      return last.from_status === "approved" ? "approval ran out" : "ran out before it was approved";
    default:
      return "changed";
  }
}

function people(group: ActivityEvent[], test: (event: ActivityEvent) => boolean): string[] {
  return [...new Set(group.filter((event) => test(event) && event.actor.startsWith("human:")).map((event) => person(event.actor)!))];
}

/** The summary of one group of events (oldest first). */
export function summary(group: ActivityEvent[]): { text: string; tone: Tone; detail: string | null } {
  if (isProposal(group[0]!)) {
    const proposed = new Set(group.filter((event) => event.to_status === "proposed").map((event) => event.row_id)).size;
    return proposed === 0
      ? { text: "A proposed change was replaced", tone: "plain", detail: null }
      : { text: `Enquiry processed · ${plural(proposed, "change", "changes")} proposed`, tone: "plain", detail: null };
  }
  const last = new Map<number, ActivityEvent>();
  for (const event of group) last.set(event.row_id, event);
  const rows = [...last.values()].sort((a, b) => a.row_id - b.row_id);
  const phrases = rows.map(outcome);
  const text =
    new Set(phrases).size === 1
      ? `${capitalised(rows.map((row) => thingName(row.kind)).join(" and "))} ${phrases[0]}`
      : capitalised(rows.map((row, index) => `${thingName(row.kind)} ${phrases[index]}`).join(" · "));
  const tone: Tone = rows.some((row) => PROBLEM.has(row.to_status))
    ? "problem"
    : rows.every((row) => row.to_status === "succeeded")
      ? "done"
      : "plain";
  const details: string[] = [];
  const approvers = people(group, (event) => event.to_status === "approved");
  const decliners = people(group, (event) => event.to_status === "rejected");
  const retriers = people(group, isRetryAllowedByPerson);
  if (approvers.length) details.push(`Approved by ${approvers.join(", ")}`);
  if (decliners.length) details.push(`Declined by ${decliners.join(", ")}`);
  if (retriers.length) details.push(`Tried again by ${retriers.join(", ")}`);
  if (group.some((event) => event.from_status === "outcome_unknown" && !event.actor.startsWith("human:"))) {
    details.push("LeadOps checked Salesforce");
  }
  return { text, tone, detail: details.length ? details.join(" · ") : null };
}

/** Recent activity, newest first: one entry per piece of work and per Gmail check.
 * Events of actions without a stored enquiry are left out, so the screen only names
 * enquiries it can open; they stay in the audit trail. When the event list reached its
 * limit, the oldest group may be missing events, so it is left out rather than
 * summarised wrongly. */
export function entries(activity: Activity, enquiries: Enquiry[], limit = Infinity): Entry[] {
  const byId = new Map(enquiries.map((enquiry) => [enquiry.gmail_id, enquiry]));
  const oldestFirst = [...activity.events].sort((a, b) => a.event_id - b.event_id);
  const groups: ActivityEvent[][] = [];
  for (const event of oldestFirst) {
    const current = groups[groups.length - 1];
    if (current && continues(current, event)) current.push(event);
    else groups.push([event]);
  }
  if (activity.events.length >= limit) groups.shift();
  const work: Entry[] = groups.flatMap((group) => {
    const enquiry = byId.get(group[0]!.enquiry_id);
    if (!enquiry) return [];
    const newest = group[group.length - 1]!;
    return [{ key: `group-${group[0]!.event_id}`, at: newest.at, enquiry, events: [...group].reverse(), ...summary(group) }];
  });
  const runs: Entry[] = activity.sync_runs.map((run) => ({
    key: `run-${run.run_id}`,
    at: run.finished_at ?? run.started_at,
    enquiry: null,
    events: [],
    detail: null,
    ...syncLine(run),
  }));
  return [...work, ...runs].sort((a, b) => Date.parse(b.at) - Date.parse(a.at));
}

export interface Day {
  label: string;
  entries: Entry[];
}

const DAY = new Intl.DateTimeFormat("en-GB", { weekday: "long", day: "numeric", month: "long" });
const DAY_YEAR = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "long", year: "numeric" });
const CLOCK = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false });

function localDay(date: Date): number {
  return new Date(date.getFullYear(), date.getMonth(), date.getDate()).getTime();
}

/** "Today", "Yesterday", "Friday 20 November", or "20 November 2025" for another year. */
export function dayLabel(value: string, now: Date): string {
  const date = new Date(value);
  const days = Math.round((localDay(now) - localDay(date)) / 86_400_000);
  if (days === 0) return "Today";
  if (days === 1) return "Yesterday";
  return date.getFullYear() === now.getFullYear() ? DAY.format(date) : DAY_YEAR.format(date);
}

export function clock(value: string): string {
  return CLOCK.format(new Date(value));
}

/** Entries grouped by local day, keeping their order. */
export function byDay(list: Entry[], now: Date): Day[] {
  const days: Day[] = [];
  for (const entry of list) {
    const label = dayLabel(entry.at, now);
    const last = days[days.length - 1];
    if (last && last.label === label) last.entries.push(entry);
    else days.push({ label, entries: [entry] });
  }
  return days;
}
