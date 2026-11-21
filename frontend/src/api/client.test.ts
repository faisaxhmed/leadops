import { describe, expect, it, vi } from "vitest";

import { api, ApiError, getJson, postJson } from "./client";

function respond(status: number, body: unknown) {
  return vi.fn().mockResolvedValue(new Response(JSON.stringify(body), { status }));
}

describe("API client", () => {
  it("sends changes as JSON with the application's request header", async () => {
    const fetchMock = respond(202, { run_id: 1 });
    vi.stubGlobal("fetch", fetchMock);

    await postJson("/api/sync", { requested_by: "maria" });

    const [path, init] = fetchMock.mock.calls[0] as [string, RequestInit];
    expect(path).toBe("/api/sync");
    expect(init.method).toBe("POST");
    expect(init.headers).toMatchObject({ "Content-Type": "application/json", "X-LeadOps-Request": "1" });
    expect(init.body).toBe(JSON.stringify({ requested_by: "maria" }));
    expect(init.credentials).toBe("same-origin");
  });

  it("reads the API's error code", async () => {
    vi.stubGlobal("fetch", respond(409, { error: { code: "sync_running" } }));
    await expect(api.startSync("maria")).rejects.toMatchObject({ code: "sync_running", httpStatus: 409 });
  });

  it("reports a failed connection and an unusable answer", async () => {
    vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("offline")));
    await expect(getJson("/api/overview")).rejects.toEqual(new ApiError("network", null));

    vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response("<html>", { status: 500 })));
    await expect(getJson("/api/overview")).rejects.toMatchObject({ code: "unexpected_response", httpStatus: 500 });
  });
});
