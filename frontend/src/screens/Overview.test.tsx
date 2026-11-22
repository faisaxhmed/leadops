import { act, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useParams } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import type { Enquiry, Overview, SyncRun } from "../api/client";
import { action, enquiry, overview, syncRun } from "../test/factories";
import { OverviewScreen } from "./Overview";

const MARIA = { displayName: "Maria Holm", reviewerId: "maria.holm" };
const MORNING = () => new Date(2026, 10, 21, 8, 30);

interface FakeApi {
  overview: Overview;
  enquiries: Enquiry[];
  runs: SyncRun[];
  syncAnswer?: { status: number; body: unknown };
  runAnswers?: SyncRun[];
  fail?: boolean;
}

function fakeApi(state: FakeApi) {
  const calls: { method: string; path: string; body?: unknown; headers?: HeadersInit }[] = [];
  const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    calls.push({ method, path, body: init?.body ? JSON.parse(String(init.body)) : undefined, headers: init?.headers });
    const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
    if (state.fail) return json(500, { error: { code: "internal_error" } });
    if (path === "/api/overview") return json(200, state.overview);
    if (path.startsWith("/api/enquiries")) return json(200, state.enquiries);
    if (path.startsWith("/api/sync/runs/")) return json(200, state.runAnswers?.shift() ?? syncRun());
    if (path.startsWith("/api/sync/runs")) return json(200, state.runs);
    if (path === "/api/sync" && method === "POST") {
      const answer = state.syncAnswer ?? { status: 202, body: syncRun({ status: "running", finished_at: null }) };
      return json(answer.status, answer.body);
    }
    return json(404, { error: { code: "not_found" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

function ShowEnquiry() {
  return <p>Enquiry page {useParams().gmailId}</p>;
}

function renderOverview() {
  return render(
    <MemoryRouter initialEntries={["/"]}>
      <Routes>
        <Route path="/" element={<OverviewScreen reviewer={MARIA} now={MORNING} />} />
        <Route path="/enquiries" element={<p>Enquiries page</p>} />
        <Route path="/enquiries/:gmailId" element={<ShowEnquiry />} />
      </Routes>
    </MemoryRouter>,
  );
}

const EMMA = enquiry({ gmail_id: "emma1", priority: "high", subject: "Catering for a company lunch, about 40 people" });
const JONAS = enquiry({
  gmail_id: "jonas1",
  contact_name: "Jonas Berg",
  subject: "Can you deliver to Bergen next Friday?",
  next_row_id: 2,
  actions: [action({ status: "succeeded" }), action({ row_id: 2, kind: "crm.create_followup_task" })],
  services: ["Window cleaning"],
});
const INGRID = enquiry({
  gmail_id: "ingrid1",
  contact_name: "Ingrid Holm",
  subject: "Could we book a tasting in December?",
  stage: "done",
  next_step: null,
  next_row_id: null,
  resolution: "added",
  actions: [action({ kind: "crm.create_followup_task", status: "succeeded" })],
});
const DECLINED = enquiry({
  gmail_id: "declined1",
  contact_name: "Per Rejected",
  stage: "done",
  next_step: null,
  resolution: "declined",
  actions: [action({ status: "rejected" })],
});

describe("Overview", () => {
  it("greets the owner and shows what needs their decision, from the API", async () => {
    fakeApi({ overview: overview(2), enquiries: [JONAS, DECLINED, INGRID, EMMA], runs: [syncRun({ finished_at: new Date(2026, 10, 21, 7, 42).toISOString() })] });
    renderOverview();

    expect(screen.getByRole("heading", { level: 1 })).toHaveTextContent("Morning, Maria.");
    expect(await screen.findByText("2 enquiries")).toBeInTheDocument();
    expect(screen.getByText("Saturday, 21 November")).toBeInTheDocument();
    expect(screen.getByText("Last checked 07:42")).toBeInTheDocument();

    expect(screen.getByText(/are awaiting your approval\./)).toBeInTheDocument();
    const attention = screen.getByRole("heading", { name: "Ready for action" }).closest("section")!;
    const cards = within(attention).getAllByRole("link", { name: /Approve/ });
    expect(cards).toHaveLength(2);
    expect(cards[0]).toHaveAccessibleName(
      "Emma Larsen: Catering for a company lunch, about 40 people. Approve adding Emma as a new lead. High priority",
    );
    expect(cards[1]).toHaveAccessibleName(
      "Jonas Berg: Can you deliver to Bergen next Friday?. Approve a follow-up task about window cleaning. Medium priority",
    );
    expect(within(cards[0]!).getByText("High priority")).toBeInTheDocument();

    const completed = screen.getByRole("heading", { name: "Recently completed" }).parentElement!;
    expect(within(completed).getByText("Ingrid Holm")).toBeInTheDocument();
    expect(within(completed).getByText("Follow-up task added")).toBeInTheDocument();
    expect(within(completed).queryByText("Per Rejected")).not.toBeInTheDocument();
    expect(document.body).not.toHaveTextContent(/salesforce|email draft|send/i);
  });

  it("opens the enquiries ready for action from the review button", async () => {
    fakeApi({ overview: overview(2), enquiries: [JONAS, EMMA], runs: [] });
    renderOverview();

    await userEvent.click(await screen.findByRole("link", { name: "Review enquiries" }));

    expect(screen.getByText("Enquiries page")).toBeInTheDocument();
  });

  it("does not say an approved action is awaiting approval", async () => {
    const approved = enquiry({ gmail_id: "ok1", contact_name: "Ola Approved", next_step: "add_to_salesforce" });
    fakeApi({ overview: overview(1), enquiries: [approved], runs: [] });
    renderOverview();

    expect(await screen.findByText("Nothing is awaiting your approval.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "1 approved, ready to carry out" })).toHaveAttribute("href", "/enquiries");
    expect(screen.queryByText(/awaiting your approval\.$/, { selector: "strong" })).toBeNull();
  });

  it("opens an enquiry from its card and all enquiries from See all", async () => {
    fakeApi({ overview: overview(2), enquiries: [JONAS, EMMA], runs: [] });
    const { unmount } = renderOverview();
    await userEvent.click(await screen.findByRole("link", { name: /^Jonas Berg/ }));
    expect(screen.getByText("Enquiry page jonas1")).toBeInTheDocument();
    unmount();

    renderOverview();
    await userEvent.click(await screen.findByRole("link", { name: "See all" }));
    expect(screen.getByText("Enquiries page")).toBeInTheDocument();
  });

  it("is calm when nothing needs a decision", async () => {
    fakeApi({ overview: overview(0), enquiries: [INGRID], runs: [] });
    renderOverview();

    expect(await screen.findByText("You're all caught up.")).toBeInTheDocument();
    expect(screen.getByText("Nothing is ready for action right now.")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: /^Review/ })).not.toBeInTheDocument();
    expect(screen.getByText("Not checked yet")).toBeInTheDocument();
  });

  it("links to enquiries that need review", async () => {
    fakeApi({
      overview: overview(2, {
        enquiries_by_stage: [
          { stage: "to_decide", count: 2 },
          { stage: "needs_attention", count: 3 },
          { stage: "done", count: 0 },
        ],
      }),
      enquiries: [JONAS, EMMA],
      runs: [],
    });
    renderOverview();

    const line = await screen.findByRole("link", { name: "3 enquiries need review" });
    expect(line).toHaveAttribute("href", "/enquiries?category=needs-attention");
    expect(line).not.toHaveClass("primary-button");
    expect(screen.getByText("2 enquiries")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Review enquiries" })).toHaveAttribute("href", "/enquiries");
  });

  it("does not claim all is done while something needs review", async () => {
    fakeApi({
      overview: overview(0, {
        enquiries_by_stage: [
          { stage: "to_decide", count: 0 },
          { stage: "needs_attention", count: 1 },
          { stage: "done", count: 4 },
        ],
      }),
      enquiries: [],
      runs: [],
    });
    renderOverview();

    expect(await screen.findByText("Nothing is awaiting your approval.")).toBeInTheDocument();
    expect(screen.queryByText("You're all caught up.")).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "1 enquiry needs review" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Review enquiries" })).toHaveAttribute("href", "/enquiries?category=needs-attention");
  });

  it("shows no review line when nothing needs review", async () => {
    fakeApi({ overview: overview(1), enquiries: [EMMA], runs: [] });
    renderOverview();

    await screen.findByText("1 enquiry");
    expect(screen.queryByRole("link", { name: /need(s)? review/ })).not.toBeInTheDocument();
  });

  it("hides the completed list when nothing has been added", async () => {
    fakeApi({ overview: overview(0), enquiries: [DECLINED], runs: [] });
    renderOverview();

    await screen.findByText("You're all caught up.");
    expect(screen.queryByRole("heading", { name: "Recently completed" })).not.toBeInTheDocument();
  });

  it("uses the singular for one enquiry", async () => {
    fakeApi({ overview: overview(1), enquiries: [EMMA], runs: [] });
    renderOverview();

    expect(await screen.findByText("1 enquiry")).toBeInTheDocument();
    expect(screen.getByText(/is awaiting your approval\./)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Review enquiries" })).toBeInTheDocument();
  });

  it("shows at most three cards", async () => {
    const many = ["a1", "b2", "c3", "d4"].map((id) => enquiry({ gmail_id: id, contact_name: `Person ${id}` }));
    fakeApi({ overview: overview(4), enquiries: many, runs: [] });
    renderOverview();

    await screen.findByText("4 enquiries");
    expect(screen.getAllByRole("link", { name: /^Person/ })).toHaveLength(3);
  });

  it("shows loading, then a problem with a way to try again", async () => {
    const state: FakeApi = { overview: overview(1), enquiries: [EMMA], runs: [], fail: true };
    fakeApi(state);
    renderOverview();

    expect(screen.getByText("Loading your enquiries…")).toBeInTheDocument();
    expect(await screen.findByRole("alert")).toHaveTextContent("We couldn't load your enquiries.");
    expect(screen.queryByRole("link", { name: /^Review/ })).not.toBeInTheDocument();

    state.fail = false;
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("1 enquiry")).toBeInTheDocument();
  });

  it("syncs in the background, follows the run and reloads when it finishes", async () => {
    const state: FakeApi = {
      overview: overview(0),
      enquiries: [],
      runs: [],
      runAnswers: [syncRun({ run_id: 1, status: "running", finished_at: null }), syncRun({ run_id: 1 })],
    };
    const calls = fakeApi(state);
    vi.useFakeTimers({ shouldAdvanceTime: true });
    renderOverview();
    await screen.findByText("You're all caught up.");
    state.overview = overview(1);
    state.enquiries = [EMMA];
    state.runs = [syncRun({ finished_at: new Date(2026, 10, 21, 8, 31).toISOString() })];

    await userEvent.click(screen.getByRole("button", { name: "Sync now" }));

    expect(await screen.findByRole("button", { name: "Checking…" })).toBeDisabled();
    expect(screen.getByText("Checking Gmail for new enquiries…")).toBeInTheDocument();
    const post = calls.find((call) => call.method === "POST");
    expect(post).toMatchObject({ path: "/api/sync", body: { requested_by: "maria.holm" } });
    expect(post?.headers).toMatchObject({ "X-LeadOps-Request": "1" });

    await act(async () => {
      await vi.advanceTimersByTimeAsync(2000);
    });
    expect(await screen.findByText("1 enquiry")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sync now" })).toBeEnabled();
    expect(screen.getByText("Last checked 08:31")).toBeInTheDocument();
  });

  it("follows a check that is already running instead of starting another", async () => {
    const running = syncRun({ run_id: 5, status: "running", finished_at: null });
    const calls = fakeApi({ overview: overview(0), enquiries: [], runs: [running], syncAnswer: { status: 409, body: { error: { code: "sync_running" } } }, runAnswers: [syncRun({ run_id: 5 })] });
    renderOverview();
    await screen.findByText("You're all caught up.");

    await userEvent.click(screen.getByRole("button", { name: "Sync now" }));

    await waitFor(() => expect(calls.some((call) => call.path === "/api/sync/runs/5")).toBe(true));
    expect(calls.filter((call) => call.method === "POST")).toHaveLength(1);
  });

  it("picks up a check that was running when the page opened", async () => {
    const calls = fakeApi({
      overview: overview(0, { sync_running: true, latest_sync: syncRun({ run_id: 9, status: "running", finished_at: null }) }),
      enquiries: [],
      runs: [],
      runAnswers: [syncRun({ run_id: 9 })],
    });
    renderOverview();

    await waitFor(() => expect(calls.some((call) => call.path === "/api/sync/runs/9")).toBe(true));
    expect(calls.some((call) => call.method === "POST")).toBe(false);
  });

  it.each([
    [{ status: 503, body: { error: { code: "sync_not_configured" } } }, "Gmail checking isn't set up yet."],
    [{ status: 500, body: { error: { code: "internal_error" } } }, "The last check didn't finish. Try again."],
  ])("explains a sync that could not run", async (answer, message) => {
    fakeApi({ overview: overview(0), enquiries: [], runs: [], syncAnswer: answer });
    renderOverview();
    await screen.findByText("You're all caught up.");

    await userEvent.click(screen.getByRole("button", { name: "Sync now" }));

    expect(await screen.findByText(message)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sync now" })).toBeEnabled();
  });

  it("says when the last check did not finish", async () => {
    fakeApi({ overview: overview(0), enquiries: [], runs: [syncRun({ status: "failed", error_code: "McpError" })] });
    renderOverview();

    expect(await screen.findByText("The last check didn't finish. Try again.")).toBeInTheDocument();
  });
});
