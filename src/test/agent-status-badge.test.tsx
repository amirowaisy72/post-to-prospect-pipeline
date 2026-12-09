import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentStatusBadge } from "@/components/agent-status-badge";
import { JobBanner } from "@/components/sourcing-shared";
import type { AgentJob } from "@/lib/sourcing-client";

vi.mock("@/lib/store", () => ({
  useStore: () => ({
    state: {
      settings: { agentUrl: "http://127.0.0.1:8001" },
      activeAccountId: "acc-2",
      workingAsAll: false,
      accounts: [
        { id: "acc-1", name: "BT1" },
        { id: "acc-2", name: "BT2" },
      ],
    },
  }),
}));

const json = (body: unknown) =>
  new Response(JSON.stringify(body), {
    status: 200,
    headers: { "Content-Type": "application/json" },
  });

describe("agent status badge watcher accuracy", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("asks the active account's agent and shows watching", async () => {
    const fetch = vi.fn(async (_url: string) =>
      json({ state: "idle", detail: "", watching: true }),
    );
    vi.stubGlobal("fetch", fetch);
    render(<AgentStatusBadge />);
    expect(await screen.findByText("Agent online · idle · watching chats")).toBeTruthy();
    expect(String(fetch.mock.calls[0]![0])).toContain(
      "/agent/activity?accountId=acc-2",
    );
  });

  it("Working as all uses the aggregate (no accountId)", async () => {
    const fetch = vi.fn(async (_url: string) =>
      json({ state: "idle", detail: "", watching: true, watchingAccounts: ["acc-2"] }),
    );
    vi.stubGlobal("fetch", fetch);
    render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText("Agent online · idle · watching chats")).toBeTruthy();
    expect(String(fetch.mock.calls[0]![0])).toBe(
      "http://127.0.0.1:8001/agent/activity",
    );
  });
  it("502 detail body never reads free/not watching or offline", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      new Response(JSON.stringify({ detail: "sidecar unreachable" }), { status: 502 }),
    ));
    render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText(/sidecar unreachable/)).toBeTruthy();
    expect(screen.queryByText(/Agent online/)).toBeNull();
    expect(screen.queryByText(/Agent offline/)).toBeNull();
  });

  it("success then 502 clears stale watching", async () => {
    let calls = 0;
    vi.stubGlobal("fetch", vi.fn(async () => (++calls === 1
      ? json({ state: "idle", detail: "", watching: true })
      : new Response(JSON.stringify({ detail: "sidecar unreachable" }), { status: 502 }))));
    const { rerender } = render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText(/watching/)).toBeTruthy();
    rerender(<AgentStatusBadge />);
    expect(await screen.findByText(/sidecar unreachable/)).toBeTruthy();
    expect(screen.queryByText(/watching/)).toBeNull();
  });

  it("Working as all BT2 running idle says agents online, not free", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      json({ state: "idle", detail: "stable mode retry scheduled", watching: false,
             watchingAccounts: [], agentsOnline: 2, agentsTotal: 2,
             unreachableAccounts: [] }),
    ));
    render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText(
      "Agents online 2/2 · idle · not watching chats · stable mode retry scheduled",
    )).toBeTruthy();
  });

  it("aggregate busy names the busy account", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      json({ state: "busy", detail: "Sourcing", watching: true,
             busyAccounts: ["acc-2"], watchingAccounts: ["acc-1", "acc-2"],
             agentsOnline: 2, agentsTotal: 2 }),
    ));
    render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText(/BT2 · Sourcing/)).toBeTruthy();
  });

  it("parallel sourcing header hides raw stale third account", async () => {
    vi.stubGlobal("fetch", vi.fn(async () =>
      json({ state: "busy", detail: "acc-1: finding groups/pages · acc-2: finding groups/pages · acc-5d89862b: finding groups/pages",
             watching: true,
             busyAccounts: ["acc-1", "acc-2", "acc-5d89862b"],
             watchingAccounts: ["acc-1", "acc-2", "acc-5d89862b"],
             agentsOnline: 3, agentsTotal: 3 }),
    ));
    render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText(/Agents busy · BT1 \+ BT2/)).toBeTruthy();
    expect(screen.queryByText(/acc-5d89862b/)).toBeNull();
  });
});

describe("sourcing stop banner", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("sends the job account with Stop and shows recovery text while stopping", async () => {
    const fetch = vi.fn(async (_url: string, _init?: RequestInit) =>
      json({ jobId: "job-1", status: "stop-requested" }),
    );
    vi.stubGlobal("fetch", fetch);
    const job: AgentJob = {
      id: "job-1",
      kind: "collect",
      sourceId: null,
      postId: null,
      accountId: "acc-2",
      status: "running",
      postsProcessed: 11,
      newPosts: 1,
      postsTotal: 0,
      commentsDone: 0,
      startedAt: null,
      finishedAt: null,
      error: null,
      message: null,
    };
    const { rerender } = render(<JobBanner job={job} />);
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    const body = JSON.parse(String(fetch.mock.calls[0]![1]?.body));
    expect(body).toEqual({ jobId: "job-1", accountId: "acc-2" });
    rerender(
      <JobBanner
        job={{
          ...job,
          status: "stop-requested",
          message:
            "Stop requested 45s ago — restart this account's agent from the Agents page.",
        }}
      />,
    );
    expect(screen.getByText(/restart this account's agent/)).toBeTruthy();
    expect(screen.getByRole("button", { name: /Stopping/ })).toBeTruthy();
  });
});
