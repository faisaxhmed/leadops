import { describe, expect, it } from "vitest";

import { enquiry, syncRun } from "../test/factories";
import { byDay, dayLabel, entries, eventLine, syncLine, type ActivityEvent } from "./model";

const NOW = new Date(2026, 10, 21, 12, 0);
const local = (day: number, hour: number) => new Date(2026, 10, day, hour, 0).toISOString();

function event(overrides: Partial<ActivityEvent> = {}): ActivityEvent {
  return {
    event_id: 1,
    row_id: 1,
    kind: "crm.create_lead",
    enquiry_id: "m1",
    from_status: null,
    to_status: "proposed",
    actor: "proposer",
    attempt: 0,
    error_code: null,
    at: local(21, 9),
    ...overrides,
  };
}

describe("activity lines", () => {
  it.each([
    [{ to_status: "proposed" }, "LeadOps proposed the new lead", "plain"],
    [{ to_status: "approved", actor: "human:faisa" }, "faisa approved the new lead", "plain"],
    [{ to_status: "rejected", actor: "human:faisa", kind: "crm.create_followup_task" }, "faisa declined the follow-up task", "plain"],
    [{ to_status: "executing", actor: "human:faisa", attempt: 1 }, "LeadOps started adding the new lead to Salesforce", "plain"],
    [{ to_status: "executing", attempt: 2 }, "LeadOps tried again to add the new lead to Salesforce", "plain"],
    [{ to_status: "succeeded", actor: "executor" }, "The new lead was added to Salesforce", "done"],
    [{ to_status: "failed" }, "Salesforce didn't accept the new lead", "problem"],
    [{ to_status: "not_sent" }, "The new lead wasn't sent to Salesforce", "problem"],
    [{ to_status: "outcome_unknown" }, "It isn't confirmed whether the new lead was saved in Salesforce", "problem"],
    [{ to_status: "retry_allowed", actor: "executor" }, "Salesforce has no record of the new lead, so it can be tried again", "plain"],
    [{ to_status: "retry_allowed", actor: "human:faisa" }, "faisa allowed another try at the new lead", "plain"],
    [{ to_status: "expired", from_status: "approved", actor: "system" }, "The approval of the new lead ran out before it was added", "plain"],
    [{ to_status: "superseded" }, "The new lead was replaced by an updated version", "plain"],
    [{ to_status: "needs_review" }, "The new lead needs a person to check it", "problem"],
  ] as const)("%o reads as a plain sentence", (overrides, text, tone) => {
    expect(eventLine(event(overrides))).toEqual({ text, tone });
  });

  it("describes Gmail checks without technical terms", () => {
    expect(syncLine(syncRun({ status: "completed", processed: 2, failed: 0 })).text).toBe("Checked Gmail: 2 new enquiries read");
    expect(syncLine(syncRun({ status: "completed", processed: 0, failed: 0 })).text).toBe("Checked Gmail: nothing new");
    expect(syncLine(syncRun({ status: "completed", processed: 1, failed: 1 }))).toEqual({
      text: "Checked Gmail: 1 new enquiry read, 1 email couldn't be read",
      tone: "problem",
    });
    expect(syncLine(syncRun({ status: "interrupted" })).tone).toBe("problem");
  });
});

const at = (minute: number, second = 0) => new Date(2026, 10, 21, 10, minute, second).toISOString();
const LEAD = { row_id: 1, kind: "crm.create_lead" };
const TASK = { row_id: 2, kind: "crm.create_followup_task" };
let nextId = 0;
function step(row: typeof LEAD, from: string | null, to: string, actor: string, time: string, attempt = 0): ActivityEvent {
  return event({ event_id: ++nextId, ...row, from_status: from, to_status: to, actor, at: time, attempt });
}
const proposals = () => [step(LEAD, null, "proposed", "proposer", at(0)), step(TASK, null, "proposed", "proposer", at(0))];
function planRun(taskEnd: string) {
  return [
    step(LEAD, "proposed", "approved", "human:faisa", at(5, 1)),
    step(LEAD, "approved", "executing", "human:faisa", at(5, 1), 1),
    step(LEAD, "executing", "succeeded", "executor", at(5, 3), 1),
    step(TASK, "proposed", "approved", "human:faisa", at(5, 3)),
    step(TASK, "approved", "executing", "human:faisa", at(5, 3), 1),
    step(TASK, "executing", taskEnd, "executor", at(5, 5), 1),
  ];
}
/** Entries for these events (given oldest first, sent newest first as the API does). */
function grouped(events: ActivityEvent[], limit = Infinity) {
  return entries({ events: [...events].reverse(), sync_runs: [] }, [enquiry({ gmail_id: "m1" })], limit);
}

describe("activity entries", () => {
  it("sums up processing and a fully successful plan in two entries, newest first", () => {
    const list = grouped([...proposals(), ...planRun("succeeded")]);
    expect(list.map((entry) => [entry.text, entry.tone, entry.detail, entry.events.length])).toEqual([
      ["Lead and follow-up task added to Salesforce", "done", "Approved by faisa", 6],
      ["Enquiry processed · 2 changes proposed", "plain", null, 2],
    ]);
    expect(list[0]!.at).toBe(at(5, 5));
    expect(list[0]!.events[0]!.to_status).toBe("succeeded");
  });

  it.each([
    ["outcome_unknown", "Lead added to Salesforce · follow-up task not confirmed in Salesforce"],
    ["failed", "Lead added to Salesforce · follow-up task not accepted by Salesforce"],
    ["not_sent", "Lead added to Salesforce · follow-up task not sent to Salesforce"],
  ])("never reports a partial outcome (%s) as success and marks it for attention", (taskEnd, text) => {
    const [entry] = grouped(planRun(taskEnd));
    expect(entry).toMatchObject({ text, tone: "problem", detail: "Approved by faisa" });
  });

  it("keeps a check of Salesforce and a later attempt apart from the first attempt", () => {
    const list = grouped([
      ...planRun("outcome_unknown"),
      step(TASK, "outcome_unknown", "retry_allowed", "executor", at(6)),
      step(TASK, "retry_allowed", "executing", "human:faisa", at(6, 30), 2),
      step(TASK, "executing", "succeeded", "executor", at(6, 31), 2),
    ]);
    expect(list.map((entry) => [entry.text, entry.tone, entry.detail, entry.events.length])).toEqual([
      ["Follow-up task added to Salesforce", "done", null, 2],
      ["Follow-up task not found in Salesforce, can be tried again", "plain", "LeadOps checked Salesforce", 1],
      ["Lead added to Salesforce · follow-up task not confirmed in Salesforce", "problem", "Approved by faisa", 6],
    ]);
  });

  it("groups a retry a person allowed with its attempt", () => {
    const list = grouped([
      step(LEAD, "approved", "executing", "human:faisa", at(1), 1),
      step(LEAD, "executing", "not_sent", "executor", at(1, 1), 1),
      step(LEAD, "not_sent", "retry_allowed", "human:faisa", at(1, 30)),
      step(LEAD, "retry_allowed", "executing", "human:faisa", at(1, 30), 2),
      step(LEAD, "executing", "succeeded", "executor", at(1, 31), 2),
    ]);
    expect(list.map((entry) => [entry.text, entry.tone, entry.detail])).toEqual([
      ["Lead added to Salesforce", "done", "Tried again by faisa"],
      ["Lead not sent to Salesforce", "problem", null],
    ]);
  });

  it("separates work that is further apart in time, and declines from earlier work", () => {
    const list = grouped([
      step(LEAD, "proposed", "rejected", "human:faisa", at(1)),
      step(TASK, "proposed", "rejected", "human:faisa", at(1, 10)),
      step(LEAD, "approved", "expired", "system", at(2)),
      step(TASK, "proposed", "approved", "human:kari", at(30)),
    ]);
    expect(list.map((entry) => [entry.text, entry.detail])).toEqual([
      ["Follow-up task approved, not added yet", "Approved by kari"],
      ["Lead approval ran out", null],
      ["Lead and follow-up task declined", "Declined by faisa"],
    ]);
  });

  it("leaves out an oldest group that may be cut off by the event limit", () => {
    const events = [...proposals(), ...planRun("succeeded")];
    expect(grouped(events, events.length).map((entry) => entry.text)).toEqual(["Lead and follow-up task added to Salesforce"]);
    expect(grouped(events, events.length + 1)).toHaveLength(2);
  });

  it("leaves out events of actions without a stored enquiry and merges Gmail checks by time", () => {
    const list = entries(
      {
        events: [
          event({ event_id: 3, to_status: "succeeded", at: local(21, 10) }),
          event({ event_id: 2, enquiry_id: "no-record", at: local(21, 9) }),
          event({ event_id: 1, at: local(20, 8) }),
        ],
        sync_runs: [syncRun({ run_id: 7, status: "completed", processed: 1, finished_at: local(21, 9), started_at: local(21, 9) })],
      },
      [enquiry({ gmail_id: "m1" })],
    );
    expect(list.map((entry) => entry.key)).toEqual(["group-3", "run-7", "group-1"]);
    expect(list[0]!.enquiry?.gmail_id).toBe("m1");
    expect(list[1]!.enquiry).toBeNull();
  });

  it("groups by local day with friendly labels", () => {
    expect(dayLabel(local(21, 1), NOW)).toBe("Today");
    expect(dayLabel(local(20, 23), NOW)).toBe("Yesterday");
    expect(dayLabel(local(18, 9), NOW)).toBe("Wednesday 18 November");
    expect(dayLabel(new Date(2025, 10, 18).toISOString(), NOW)).toBe("18 November 2025");
    const entry = (key: string, time: string) => ({ key, at: time, tone: "plain" as const, text: "", detail: null, events: [], enquiry: null });
    const days = byDay([entry("a", local(21, 10)), entry("b", local(21, 9)), entry("c", local(20, 9))], NOW);
    expect(days.map((day) => [day.label, day.entries.length])).toEqual([
      ["Today", 2],
      ["Yesterday", 1],
    ]);
  });
});
