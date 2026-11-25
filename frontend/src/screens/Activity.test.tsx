import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Activity } from "../activity/model";
import { enquiry, syncRun } from "../test/factories";
import { ActivityScreen } from "./Activity";

const MARIA = { displayName: "Maria Holm", reviewerId: "maria.holm" };
const NOW = () => new Date(2026, 10, 21, 12, 0);
const local = (day: number, hour: number) => new Date(2026, 10, day, hour, 0).toISOString();

const EMMA = enquiry({ gmail_id: "emma1", contact_name: "Emma Larsen" });

const ACTIVITY: Activity = {
  events: [
    { event_id: 4, row_id: 1, kind: "crm.create_lead", enquiry_id: "emma1", from_status: "executing", to_status: "succeeded", actor: "executor", attempt: 1, error_code: null, at: local(21, 10) },
    { event_id: 3, row_id: 9, kind: "crm.create_lead", enquiry_id: "old-without-record", from_status: null, to_status: "proposed", actor: "proposer", attempt: 0, error_code: null, at: local(21, 9) },
    { event_id: 2, row_id: 1, kind: "crm.create_lead", enquiry_id: "emma1", from_status: "proposed", to_status: "approved", actor: "human:maria.holm", attempt: 0, error_code: null, at: local(20, 16) },
  ],
  sync_runs: [syncRun({ run_id: 5, processed: 1, started_at: local(21, 8), finished_at: local(21, 8) })],
};

function fakeApi(answer: { activity?: Activity; fail?: boolean }) {
  const calls: string[] = [];
  vi.stubGlobal(
    "fetch",
    vi.fn(async (path: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${path}`);
      const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
      if (answer.fail) return json(500, { error: { code: "internal_error" } });
      if (path.startsWith("/api/activity")) return json(200, answer.activity ?? { events: [], sync_runs: [] });
      if (path.startsWith("/api/enquiries")) return json(200, [EMMA]);
      return json(404, { error: { code: "not_found" } });
    }),
  );
  return calls;
}

function ReviewStub() {
  const { gmailId } = useParams();
  return <p>Review of {gmailId}</p>;
}

function renderActivity() {
  return render(
    <MemoryRouter initialEntries={["/activity"]}>
      <Routes>
        <Route path="/activity" element={<ActivityScreen reviewer={MARIA} now={NOW} />} />
        <Route path="/enquiries/:gmailId" element={<ReviewStub />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("Activity", () => {
  it("lists recent changes and Gmail checks by day, in plain words, reading only", async () => {
    const calls = fakeApi({ activity: ACTIVITY });
    renderActivity();

    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Activity");
    expect(screen.getByRole("link", { name: "Activity" })).toHaveAttribute("aria-current", "page");

    const today = (await screen.findByRole("heading", { name: "Today" })).closest("section")!;
    const todayLines = within(today).getAllByRole("listitem").map((item) => item.textContent);
    expect(todayLines).toEqual([
      "Emma Larsen · Lead added to Salesforce10:00",
      "Checked Gmail: 1 new enquiry read08:00",
    ]);
    const yesterday = screen.getByRole("heading", { name: "Yesterday" }).closest("section")!;
    expect(within(yesterday).getByRole("listitem")).toHaveTextContent("Emma Larsen · Lead approved, not added yetApproved by maria.holm");

    expect(screen.queryByText(/old-without-record/)).not.toBeInTheDocument();
    expect(screen.getAllByRole("listitem")).toHaveLength(3);
    expect(calls.every((call) => call.startsWith("GET "))).toBe(true);
  });

  it("shows one outcome per piece of work and its events only on request", async () => {
    const run = (id: number, row: number, kind: string, from: string, to: string, actor: string, minute: number) => ({
      event_id: id, row_id: row, kind, enquiry_id: "emma1", from_status: from, to_status: to, actor, attempt: to === "approved" ? 0 : 1, error_code: null,
      at: new Date(2026, 10, 21, 11, minute).toISOString(),
    });
    fakeApi({
      activity: {
        events: [
          run(16, 2, "crm.create_followup_task", "executing", "outcome_unknown", "executor", 1),
          run(15, 2, "crm.create_followup_task", "approved", "executing", "human:maria.holm", 1),
          run(14, 2, "crm.create_followup_task", "proposed", "approved", "human:maria.holm", 1),
          run(13, 1, "crm.create_lead", "executing", "succeeded", "executor", 0),
          run(12, 1, "crm.create_lead", "approved", "executing", "human:maria.holm", 0),
          run(11, 1, "crm.create_lead", "proposed", "approved", "human:maria.holm", 0),
        ],
        sync_runs: [],
      },
    });
    renderActivity();

    const item = (await screen.findAllByRole("listitem"))[0]!;
    expect(item).toHaveClass("activity-row--problem");
    expect(item).toHaveTextContent("Emma Larsen · Lead added to Salesforce · follow-up task not confirmed in Salesforce");
    expect(item).toHaveTextContent("Approved by maria.holm");
    const toggle = within(item).getByText("View 6 related events");
    expect(within(item).getByText(/maria\.holm approved the new lead/)).not.toBeVisible();

    await userEvent.click(toggle);
    expect(within(item).getByText(/It isn't confirmed whether the follow-up task was saved in Salesforce/)).toBeVisible();
    expect(within(item).getAllByRole("listitem")).toHaveLength(6);
  });

  it("opens the enquiry from its name", async () => {
    fakeApi({ activity: ACTIVITY });
    renderActivity();

    await userEvent.click((await screen.findAllByRole("link", { name: "Emma Larsen" }))[0]!);
    expect(screen.getByText("Review of emma1")).toBeInTheDocument();
  });

  it("says so when nothing has happened yet", async () => {
    fakeApi({});
    renderActivity();

    expect(await screen.findByText("Nothing has happened yet.")).toBeInTheDocument();
  });

  it("offers to try again when the activity can't be loaded", async () => {
    fakeApi({ fail: true });
    renderActivity();

    expect(await screen.findByRole("alert")).toHaveTextContent("We couldn't load the activity.");
    fakeApi({ activity: ACTIVITY });
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByRole("heading", { name: "Today" })).toBeInTheDocument();
  });
});
