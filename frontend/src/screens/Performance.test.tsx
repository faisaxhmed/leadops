import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi } from "vitest";

import { metrics, metricsWindow, overview, syncRun } from "../test/factories";
import { OverviewScreen } from "./Overview";
import { OperationsSection, PerformanceScreen, ScenarioSection } from "./Performance";

type Answer = { status: number; body: unknown };

function stubMetrics(...answers: Answer[]) {
  const fetchMock = vi.fn(async (path: string) => {
    const answer = answers.length > 1 ? answers.shift()! : answers[0]!;
    if (path !== "/api/metrics") return new Response(JSON.stringify({ error: { code: "not_found" } }), { status: 404 });
    return new Response(JSON.stringify(answer.body), { status: answer.status });
  });
  vi.stubGlobal("fetch", fetchMock);
  return fetchMock;
}

const outcomes = (lead: object, task: object = {}, reply: object = {}) => {
  const base = metricsWindow().actions;
  return [
    { ...base[0]!, ...lead },
    { ...base[1]!, ...task },
    { ...base[2]!, ...reply },
  ];
};

const RECENT = metricsWindow({
  since: "2026-10-22T08:30:00.000000Z",
  processed: 4,
  retrying: 1,
  latency: { measured: 4, mean_ms: 5400, median_ms: 4200 },
  cost: {
    ...metricsWindow().cost,
    enquiries: 5,
    fully_measured: 5,
    input_tokens: 12_000,
    output_tokens: 3_000,
    estimated_cost_usd: 0.0046,
    cost_per_enquiry_usd: 0.00092,
    priced_enquiries: 5,
  },
  actions: outcomes({ succeeded: 2, pending: 1 }, { failed: 1 }, { succeeded: 3, declined: 1 }),
  extraction_blocked: 1,
  ai_drafts_blocked: 2,
});

const ALL_TIME = metricsWindow({
  processed: 9,
  latency: { measured: 6, mean_ms: 800, median_ms: 750 },
  cost: {
    ...metricsWindow().cost,
    enquiries: 9,
    fully_measured: 5,
    partly_measured: 1,
    unmeasured: 3,
    estimated_cost_usd: 0.0055,
    cost_per_enquiry_usd: 0.0011,
    priced_enquiries: 5,
    unpriced_enquiries: 1,
    partial: true,
  },
  actions: outcomes({ succeeded: 6 }),
});

function card(label: string) {
  return screen.getByText(label).closest(".metric") as HTMLElement;
}

describe("Operational performance", () => {
  it("shows the last 30 days by default and all time on request", async () => {
    stubMetrics({ status: 200, body: metrics({ all_time: ALL_TIME, last_30_days: RECENT }) });
    render(<OperationsSection />);

    expect(screen.getByRole("status")).toHaveTextContent("Loading measurements…");
    expect(await screen.findByText("Enquiries processed")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Last 30 days" })).toHaveAttribute("aria-pressed", "true");

    expect(card("Enquiries processed")).toHaveTextContent("4");
    expect(card("Enquiries processed")).toHaveTextContent("1 retrying");
    expect(card("Processing time")).toHaveTextContent("4.2 s");
    expect(card("Processing time")).toHaveTextContent("median · mean 5.4 s");
    expect(card("AI cost (estimate)")).toHaveTextContent("$0.0046");
    expect(card("AI cost (estimate)")).toHaveTextContent("$0.0009 per enquiry");
    expect(card("AI cost (estimate)")).not.toHaveTextContent("partial");
    expect(card("Held back by checks")).toHaveTextContent("3");
    expect(card("Held back by checks")).toHaveTextContent("1 email the AI couldn't read · 2 AI reply drafts");
    expect(screen.getByText(/15,000 measured tokens/)).toHaveTextContent("Prices used: USD per million tokens");
    expect(screen.getByText(/15,000 measured tokens/)).toHaveTextContent("checked 2026-11-26");

    await userEvent.click(screen.getByRole("button", { name: "All time" }));
    expect(screen.getByRole("button", { name: "All time" })).toHaveAttribute("aria-pressed", "true");
    expect(card("Enquiries processed")).toHaveTextContent("9");
    expect(card("Enquiries processed")).toHaveTextContent("None failing");
    expect(card("Processing time")).toHaveTextContent("750 ms");
    expect(card("AI cost (estimate)")).toHaveTextContent("$0.0011 per enquiry · partial");
    expect(card("Held back by checks")).toHaveTextContent("No AI output held back");
    expect(screen.getByText(/^Processing time is measured for 6 of 9 processed enquiries;/)).toBeInTheDocument();
    expect(screen.getByText(/^AI cost is partial: it covers 5 of 9 enquiries\./)).toBeInTheDocument();
  });

  it("names only the kinds of AI output that were held back", async () => {
    stubMetrics({ status: 200, body: metrics({ last_30_days: metricsWindow({ processed: 1, ai_drafts_blocked: 1 }) }) });
    render(<OperationsSection />);

    expect(await screen.findByText("Held back by checks")).toBeInTheDocument();
    expect(card("Held back by checks")).toHaveTextContent(/^Held back by checks11 AI reply draft$/);
  });

  it("puts every outcome in its own column", async () => {
    stubMetrics({ status: 200, body: metrics({ last_30_days: RECENT }) });
    render(<OperationsSection />);

    const table = await screen.findByRole("table", { name: "What happened to proposed changes" });
    const headers = within(table)
      .getAllByRole("columnheader")
      .map((cell) => cell.textContent);
    expect(headers).toEqual(["Change", "Done", "Failed", "Blocked", "Uncertain", "Declined", "Waiting"]);
    const rows = within(table)
      .getAllByRole("row")
      .slice(1)
      .map((row) => within(row).getAllByRole("cell").map((cell) => cell.textContent));
    expect(rows).toEqual([
      ["2", "0", "0", "0", "0", "1"],
      ["0", "1", "0", "0", "0", "0"],
      ["3", "0", "0", "0", "1", "0"],
    ]);
    expect(within(table).getAllByRole("rowheader").map((cell) => cell.textContent)).toEqual([
      "New leads",
      "Follow-up tasks",
      "Reply drafts",
    ]);
  });

  it("says when nothing was measured instead of showing zero cost or time", async () => {
    stubMetrics({ status: 200, body: metrics() });
    render(<OperationsSection />);

    expect(await screen.findByText(/Nothing to measure in this period yet/)).toBeInTheDocument();
    expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
    expect(screen.queryByRole("table")).not.toBeInTheDocument();
  });

  it("shows no cost for enquiries recorded before usage was measured", async () => {
    const window = metricsWindow({
      processed: 2,
      cost: { ...metricsWindow().cost, enquiries: 2, unmeasured: 2, partial: true },
    });
    stubMetrics({ status: 200, body: metrics({ last_30_days: window }) });
    render(<OperationsSection />);

    expect(await screen.findByText("Enquiries processed")).toBeInTheDocument();
    expect(card("AI cost (estimate)")).toHaveTextContent("–");
    expect(card("AI cost (estimate)")).toHaveTextContent("Not measured yet");
    expect(card("Processing time")).toHaveTextContent("Not measured yet");
    expect(
      screen.getByText("AI cost: no enquiry in this period has usage recorded, so no cost is shown."),
    ).toBeInTheDocument();
    expect(screen.getByText(/^Processing time is measured for 0 of 2 processed enquiries;/)).toBeInTheDocument();
  });

  it("reports a loading problem and loads again on request", async () => {
    stubMetrics({ status: 500, body: { error: { code: "internal_error" } } }, { status: 200, body: metrics({ last_30_days: RECENT }) });
    render(<OperationsSection />);

    expect(await screen.findByText(/The measurements couldn't be loaded/)).toBeInTheDocument();
    expect(screen.getByRole("alert")).toHaveTextContent("The measurements couldn't be loaded.");
    await userEvent.click(screen.getByRole("button", { name: "Try again" }));
    expect(await screen.findByText("Enquiries processed")).toBeInTheDocument();
  });

  it("treats an unexpected answer as a loading problem instead of breaking", async () => {
    stubMetrics({ status: 200, body: [] });
    render(<OperationsSection />);

    expect(await screen.findByText(/The measurements couldn't be loaded/)).toBeInTheDocument();
  });

  it("loads again when the refresh key changes", async () => {
    const fetchMock = stubMetrics({ status: 200, body: metrics() }, { status: 200, body: metrics({ last_30_days: RECENT }) });
    const { rerender } = render(<OperationsSection refreshKey={0} />);
    expect(await screen.findByText(/Nothing to measure/)).toBeInTheDocument();

    rerender(<OperationsSection refreshKey={1} />);
    expect(await screen.findByText("Enquiries processed")).toBeInTheDocument();
    expect(fetchMock).toHaveBeenCalledTimes(2);
  });
});

describe("Potential business value", () => {
  it("states its assumptions and that it is not measured", () => {
    const fetchMock = stubMetrics({ status: 200, body: metrics() });
    render(<ScenarioSection />);

    const section = screen.getByRole("region", { name: "Potential business value" });
    expect(section).toHaveTextContent("Illustrative estimate · not measured");
    expect(section).toHaveTextContent("10 minutes");
    expect(section).toHaveTextContent("2 minutes");
    expect(section).toHaveTextContent("8 minutes per enquiry (80% less manual effort)");
    expect(section).toHaveTextContent("LeadOps has not measured them");
    expect(section).not.toHaveTextContent(/\bsend|sent\b/i);
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it("works out potential hours per month from the volume entered", async () => {
    stubMetrics({ status: 200, body: metrics() });
    render(<ScenarioSection />);
    const input = screen.getByRole("spinbutton", { name: "Enquiries per month" });

    expect(input).toHaveValue(100);
    expect(screen.getByText("13.3 hours per month")).toBeInTheDocument();

    await userEvent.clear(input);
    expect(screen.getByText("0 hours per month")).toBeInTheDocument();
    await userEvent.type(input, "450");
    expect(screen.getByText("60 hours per month")).toBeInTheDocument();
    expect(screen.queryByText(/maximum/)).not.toBeInTheDocument();

    await userEvent.clear(input);
    await userEvent.type(input, "250000");
    expect(screen.getByText("13,333.3 hours per month")).toBeInTheDocument();
    expect(screen.getByText("Worked out for the maximum of 100,000 enquiries")).toBeInTheDocument();
  });
});

const MARIA = { displayName: "Maria Holm", reviewerId: "maria.holm" };

function stubApp(measured = metrics()) {
  const calls: string[] = [];
  const fetchMock = vi.fn(async (path: string, init?: RequestInit) => {
    calls.push(`${init?.method ?? "GET"} ${path}`);
    const json = (status: number, body: unknown) => new Response(JSON.stringify(body), { status });
    if (path === "/api/metrics") return json(200, measured);
    if (path === "/api/overview") return json(200, overview(0));
    if (path.startsWith("/api/enquiries")) return json(200, []);
    if (path.startsWith("/api/sync/runs/")) return json(200, syncRun({ run_id: 1 }));
    if (path.startsWith("/api/sync/runs")) return json(200, []);
    if (path === "/api/sync") return json(202, syncRun({ run_id: 1, status: "running", finished_at: null }));
    return json(404, { error: { code: "not_found" } });
  });
  vi.stubGlobal("fetch", fetchMock);
  return calls;
}

describe("Performance page", () => {
  it("has its own heading, navigation entry and two separate sections", async () => {
    stubApp(metrics({ last_30_days: RECENT }));
    render(
      <MemoryRouter initialEntries={["/performance"]}>
        <PerformanceScreen reviewer={MARIA} />
      </MemoryRouter>,
    );

    expect(screen.getByRole("heading", { level: 1, name: "Performance" })).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Performance" })).toHaveAttribute("aria-current", "page");
    const measured = screen.getByRole("region", { name: "Operational performance" });
    const value = screen.getByRole("region", { name: "Potential business value" });
    expect(measured).toHaveTextContent("Measured");
    expect(await within(measured).findByText("Enquiries processed")).toBeInTheDocument();
    expect(within(measured).queryByText(/minutes/)).not.toBeInTheDocument();
    expect(value).not.toContainElement(measured);
    expect(measured).not.toContainElement(value);
    expect(within(measured).getByRole("heading", { name: "How these figures are measured" })).toBeInTheDocument();
  });

  it("loads the measurements again when a Gmail check finishes", async () => {
    const calls = stubApp();
    render(
      <MemoryRouter initialEntries={["/performance"]}>
        <PerformanceScreen reviewer={MARIA} />
      </MemoryRouter>,
    );
    expect(await screen.findByText(/Nothing to measure in this period yet/)).toBeInTheDocument();

    await userEvent.click(screen.getByRole("button", { name: "Sync now" }));

    await vi.waitFor(() => expect(calls.filter((call) => call === "GET /api/metrics")).toHaveLength(2));
  });

  it("is reached from the Overview, which itself shows no measurements", async () => {
    const calls = stubApp(metrics({ last_30_days: RECENT }));
    render(
      <MemoryRouter initialEntries={["/"]}>
        <OverviewScreen reviewer={MARIA} />
      </MemoryRouter>,
    );

    expect(await screen.findByText("You're all caught up.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Performance" })).toHaveAttribute("href", "/performance");
    expect(screen.queryByText("Operational performance")).not.toBeInTheDocument();
    expect(screen.queryByText("Potential business value")).not.toBeInTheDocument();
    expect(calls).not.toContain("GET /api/metrics");
  });
});
