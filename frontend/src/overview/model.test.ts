import { describe, expect, it } from "vitest";

import { action, enquiry, syncRun } from "../test/factories";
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
  readyLine,
  readyToCarryOut,
  recentlyCompleted,
  REVIEW_BUTTON_LABEL,
  reviewLine,
  subjectOf,
} from "./model";

const task = action({ row_id: 2, kind: "crm.create_followup_task", depends_on: 1 });

describe("action line", () => {
  it.each([
    ["approve", "crm.create_lead", "Approve adding Emma as a new lead"],
    ["approve", "crm.create_followup_task", "Approve a follow-up task about office cleaning"],
    ["approve_again", "crm.create_lead", "Approval expired. Approve adding Emma as a new lead again"],
    ["add_to_salesforce", "crm.create_lead", "Approved. Ready to add Emma as a new lead"],
    ["add_to_salesforce", "crm.create_followup_task", "Approved. Ready to add a follow-up task about office cleaning"],
    ["try_again", "crm.create_lead", "Ready to try adding Emma as a new lead again"],
  ])("%s for %s", (step, kind, expected) => {
    const subject = enquiry({ next_step: step, next_row_id: 7, actions: [action({ row_id: 7, kind })] });
    expect(actionLine(subject)).toBe(expected);
  });

  it("names a task without a matched service plainly", () => {
    const subject = enquiry({ services: [], next_row_id: 2, actions: [action(), task] });
    expect(actionLine(subject)).toBe("Approve a follow-up task");
  });

  it("never mentions email, replies or Salesforce", () => {
    for (const step of ["approve", "approve_again", "add_to_salesforce", "try_again"]) {
      for (const kind of ["crm.create_lead", "crm.create_followup_task"]) {
        const line = actionLine(enquiry({ next_step: step, actions: [action({ kind })] }));
        expect(line).not.toMatch(/email|reply|send|salesforce/i);
      }
    }
  });
});

describe("enquiries awaiting a decision", () => {
  it("lists only enquiries to decide, high priority first, then newest", () => {
    const list = awaitingDecision([
      enquiry({ gmail_id: "old-high", priority: "high", received_at: "2026-11-20T09:00:00Z" }),
      enquiry({ gmail_id: "attention", stage: "needs_attention" }),
      enquiry({ gmail_id: "new-medium", priority: "medium", received_at: "2026-11-21T09:00:00Z" }),
      enquiry({ gmail_id: "new-high", priority: "high", received_at: "2026-11-21T08:00:00Z" }),
      enquiry({ gmail_id: "none", priority: null }),
      enquiry({ gmail_id: "low", priority: "low" }),
      enquiry({ gmail_id: "done", stage: "done", next_step: null }),
    ]);
    expect(list.map((item) => item.gmail_id)).toEqual(["new-high", "old-high", "new-medium", "low", "none"]);
  });
});

describe("recently completed", () => {
  it("shows only work that was added, newest first, never rejected proposals", () => {
    const rows = recentlyCompleted([
      enquiry({
        gmail_id: "lead",
        contact_name: "Ingrid Holm",
        stage: "done",
        actions: [action({ status: "succeeded", updated_at: "2026-11-21T09:00:00Z" })],
      }),
      enquiry({ gmail_id: "declined", stage: "done", actions: [action({ status: "rejected" })] }),
      enquiry({
        gmail_id: "both",
        contact_name: "Oskar Lind",
        stage: "done",
        actions: [
          action({ status: "succeeded", updated_at: "2026-11-21T10:00:00Z" }),
          { ...task, status: "succeeded", updated_at: "2026-11-21T10:05:00Z" },
        ],
      }),
      enquiry({
        gmail_id: "partly",
        contact_name: "Kari Nordmann",
        stage: "done",
        actions: [action({ status: "succeeded", updated_at: "2026-11-21T08:00:00Z" }), { ...task, status: "rejected" }],
      }),
    ]);
    expect(rows.map((row) => [row.customer, row.outcome])).toEqual([
      ["Oskar Lind", "Added as a new lead · Follow-up task added"],
      ["Ingrid Holm", "Added as a new lead"],
      ["Kari Nordmann", "Added as a new lead"],
    ]);
  });

  it("keeps the newest few", () => {
    const many = Array.from({ length: 6 }, (_, index) =>
      enquiry({ gmail_id: `m${index}`, actions: [action({ status: "succeeded", updated_at: `2026-11-21T0${index}:00:00Z` })] }),
    );
    expect(recentlyCompleted(many).map((row) => row.gmailId)).toEqual(["m5", "m4", "m3", "m2"]);
  });
});

describe("names and subjects", () => {
  it("falls back from the person to the company to the address", () => {
    expect(customerName(enquiry())).toBe("Emma Larsen");
    expect(customerName(enquiry({ contact_name: null }))).toBe("Larsen AS");
    expect(customerName(enquiry({ contact_name: " ", company: null }))).toBe("emma@example.com");
    expect(customerName(enquiry({ contact_name: null, company: null, sender: null }))).toBe("Unknown sender");
    expect(subjectOf(enquiry({ subject: "" }))).toBe("Lunch for 40");
  });
});

describe("wording", () => {
  it("counts approvals, ready work and problems in plain language", () => {
    expect(approvalSentence(0)).toBeNull();
    expect(approvalSentence(1)).toEqual({ strong: "1 enquiry", rest: " is awaiting your approval." });
    expect(approvalSentence(2)).toEqual({ strong: "2 enquiries", rest: " are awaiting your approval." });
    expect(readyLine(0)).toBeNull();
    expect(readyLine(2)).toBe("2 approved, ready to carry out");
    expect(reviewLine(0)).toBeNull();
    expect(reviewLine(1)).toBe("1 enquiry needs review");
    expect(reviewLine(3)).toBe("3 enquiries need review");
    expect(REVIEW_BUTTON_LABEL).toBe("Review enquiries");
  });

  it("never counts an approved action as awaiting approval", () => {
    const waiting = enquiry({ gmail_id: "w1", next_step: "approve" });
    const expired = enquiry({ gmail_id: "x1", next_step: "approve_again" });
    const approved = enquiry({ gmail_id: "a1", next_step: "add_to_salesforce" });
    const retry = enquiry({ gmail_id: "r1", next_step: "try_again" });
    const all = [waiting, expired, approved, retry];
    expect(awaitingApproval(all).map((item) => item.gmail_id).sort()).toEqual(["w1", "x1"]);
    expect(readyToCarryOut(all).map((item) => item.gmail_id).sort()).toEqual(["a1", "r1"]);
  });

  it("greets by the time of day", () => {
    expect(greetingWord(new Date(2026, 10, 21, 8, 0))).toBe("Morning");
    expect(greetingWord(new Date(2026, 10, 21, 12, 0))).toBe("Afternoon");
    expect(greetingWord(new Date(2026, 10, 21, 18, 0))).toBe("Evening");
    expect(longDate(new Date(2026, 10, 21, 8, 0))).toBe("Saturday, 21 November");
  });

  it("says when Gmail was last checked", () => {
    const now = new Date("2026-11-21T12:00:00");
    const today = syncRun({ finished_at: new Date("2026-11-21T08:42:00").toISOString() });
    const yesterday = syncRun({ finished_at: new Date("2026-11-20T17:05:00").toISOString() });
    expect(lastCheckedLabel([today], now)).toBe("Last checked 08:42");
    expect(lastCheckedLabel([yesterday], now)).toBe("Last checked 20 Nov, 17:05");
    expect(lastCheckedLabel([syncRun({ status: "failed", finished_at: today.finished_at }), yesterday], now)).toBe(
      "Last checked 20 Nov, 17:05",
    );
    expect(lastCheckedLabel([], now)).toBeNull();
    expect(lastCheckFailed([syncRun({ status: "interrupted" }), today])).toBe(true);
    expect(lastCheckFailed([today])).toBe(false);
  });
});
