import { describe, expect, it } from "vitest";

import { detail, replyOut, taskDetail } from "../test/reviewFactories";
import {
  REPLY_ITEM,
  approvableReply,
  canApproveTogether,
  included,
  leftOutReason,
  outcomes,
  selectableKeys,
  stepsFor,
} from "./planModel";

const lead = detail();
const task = taskDetail();
const reply = replyOut();
const none = new Set<number | "reply">();

describe("what one approval covers", () => {
  it("includes every waiting proposal by default and sends one plan request, then the reply", () => {
    const chosen = included([lead, task], reply, none);
    expect(chosen.actions).toEqual([lead, task]);
    expect(chosen.reply).toBe(reply.current);
    expect(stepsFor([lead, task], chosen, false)).toEqual([
      { kind: "plan", actions: [lead, task] },
      { kind: "save_reply", version: reply.current, acknowledged: false },
    ]);
  });

  it("approves a Salesforce change on its own when another one is left out", () => {
    const chosen = included([lead, task], reply, new Set([task.row_id]));
    expect(chosen.actions).toEqual([lead]);
    expect(stepsFor([lead, task], chosen, false).map((step) => step.kind)).toEqual(["approve_and_add", "save_reply"]);
  });

  it("leaves a task out with the new lead it is linked to", () => {
    const excluded = new Set([lead.row_id]);
    expect(included([lead, task], reply, excluded).actions).toEqual([]);
    expect(leftOutReason(task, [lead, task], excluded)).toBe("with_lead");
    expect(leftOutReason(lead, [lead, task], excluded)).toBe("excluded");
  });

  it("does not tie a task to a lead that was already added", () => {
    const added = detail({ status: "succeeded" });
    const waiting = taskDetail({ dependency: { ...task.dependency!, status: "succeeded" } });
    const chosen = included([added, waiting], null, new Set([added.row_id]));
    expect(chosen.actions).toEqual([waiting]);
    expect(stepsFor([added, waiting], chosen, false)).toEqual([{ kind: "plan", actions: [waiting] }]);
  });

  it("never includes the reply once it is left out, and sends nothing when nothing is chosen", () => {
    const chosen = included([lead, task], reply, new Set<number | "reply">([lead.row_id, REPLY_ITEM]));
    expect(chosen).toEqual({ actions: [], reply: null });
    expect(stepsFor([lead, task], chosen, true)).toEqual([]);
  });

  it("carries the warning confirmation with the reply version", () => {
    const chosen = included([], reply, none);
    expect(stepsFor([], chosen, true)).toEqual([{ kind: "save_reply", version: reply.current, acknowledged: true }]);
  });
});

describe("when one approval is offered", () => {
  it("is offered while nothing is part-way", () => {
    expect(canApproveTogether([lead, task], reply)).toBe(true);
    expect(canApproveTogether([], reply)).toBe(true);
    expect(selectableKeys([lead, task], reply)).toEqual([lead.row_id, task.row_id, REPLY_ITEM]);
  });

  it.each(["approved", "executing", "outcome_unknown", "not_sent", "retry_allowed", "failed", "needs_review"])(
    "is not offered while a Salesforce change is %s",
    (status) => {
      expect(canApproveTogether([detail({ status }), task], reply)).toBe(false);
    },
  );

  it("is not offered for a task whose lead was declined", () => {
    const declined = detail({ status: "rejected" });
    const orphan = taskDetail({ dependency: { ...task.dependency!, status: "rejected" } });
    expect(canApproveTogether([declined, orphan], reply)).toBe(false);
  });

  it("is not offered when nothing waits", () => {
    expect(canApproveTogether([detail({ status: "succeeded" })], replyOut({}, { status: "succeeded" }))).toBe(false);
  });

  it("only offers a reply that has a recipient and an approvable version", () => {
    expect(approvableReply(replyOut({}, null))).toBeNull();
    expect(approvableReply(replyOut({ recipient: null }))).toBeNull();
    expect(approvableReply(replyOut({}, { status: "rejected" }))).toBeNull();
    expect(approvableReply(replyOut({}, { status: "executing" }))).toBeNull();
  });
});

describe("what LeadOps did", () => {
  it("lists only what succeeded", () => {
    expect(outcomes([lead, task], reply)).toEqual([]);
    const done = outcomes(
      [detail({ status: "succeeded" }), taskDetail({ status: "not_sent" })],
      replyOut({}, { status: "succeeded" }),
    );
    expect(done.map((outcome) => outcome.title)).toEqual(["Lead added to Salesforce", "Customer response saved to Gmail drafts"]);
  });
});
