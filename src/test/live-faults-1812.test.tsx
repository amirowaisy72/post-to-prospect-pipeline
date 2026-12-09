import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { AgentStatusBadge } from "@/components/agent-status-badge";
import { JobBanner } from "@/components/sourcing-shared";
import { listAnalyses } from "@/lib/analysis-client";
import { chatHealth } from "@/lib/chat-client";
import { startScrape, type AgentJob, type AgentSource } from "@/lib/sourcing-client";

vi.mock("@/lib/store", () => ({
  useStore: () => ({
    state: {
      settings: { agentUrl: "http://127.0.0.1:8001" },
      activeAccountId: "acc-b37fe7d3",
      workingAsAll: false,
      accounts: [
        { id: "acc-b37fe7d3", name: "Master" },
        { id: "acc-1", name: "BT1" },
        { id: "acc-2", name: "BT2" },
      ],
    },
  }),
}));

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

describe("1.8.12 live fault state matrix", () => {
  afterEach(() => vi.unstubAllGlobals());

  it("stale Master shows Agents online 2/2, never offline/free", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({
      state: "idle", detail: "", watching: true,
      watchingAccounts: ["acc-1", "acc-2"], agentsOnline: 2,
      agentsTotal: 2, staleAccount: true, accountId: "acc-b37fe7d3",
    })));
    render(<AgentStatusBadge />);
    expect(await screen.findByText(
      "Agents online 2/2 · idle · watching chats 2/2")).toBeTruthy();
    expect(screen.queryByText(/offline|free/i)).toBeNull();
  });

  it("header shows every busy agent in parallel", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => json({
      state: "busy", detail: "BT1: scraping · BT2: scraping",
      watching: true, busyAccounts: ["acc-1", "acc-2"],
      watchingAccounts: ["acc-1", "acc-2"], agentsOnline: 2, agentsTotal: 2,
    })));
    render(<AgentStatusBadge allAccounts />);
    expect(await screen.findByText(/Agents busy · BT1 \+ BT2/)).toBeTruthy();
  });

  it("one network drop in chat/analysis clients probes health and says busy", async () => {
    let calls = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      calls += 1;
      if (String(url).endsWith("/health")) return json({ ok: true, chat: { watching: true, threads: 0 } });
      throw new TypeError("fetch failed");
    }));
    const chat = await chatHealth("http://127.0.0.1:8001", "acc-2");
    expect(chat.ok).toBe(false);
    if (!chat.ok) expect(chat.error).toContain("busy");
    const analysis = await listAnalyses("http://127.0.0.1:8001", "acc-2");
    expect(analysis.ok).toBe(false);
    if (!analysis.ok) expect(analysis.error).not.toContain("not running");
    expect(calls).toBeGreaterThanOrEqual(4);
  });

  it("lost scrape-start response reconciles to starting job, no false down", async () => {
    const source: AgentSource = {
      id: "src-1", accountId: "acc-2", name: "Group", type: "group",
      url: "https://www.facebook.com/groups/example", memberCount: 10,
      status: "joined", postCount: 0,
    } as AgentSource;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      const path = String(url);
      if (path.endsWith("/scrape")) throw new TypeError("fetch failed");
      if (path.endsWith("/health")) return json({ ok: true });
      if (path.endsWith("/jobs")) return json({ jobs: [{
        id: "job-bt2", kind: "scrape", sourceId: "src-1", postId: null,
        accountId: "acc-2", status: "running", postsProcessed: 1,
        newPosts: 1, postsTotal: 20, startedAt: new Date().toISOString(),
        finishedAt: null, error: null, message: null,
      }] });
      return json({}, 404);
    }));
    const r = await startScrape("http://127.0.0.1:8001", {
      accountId: "acc-2", source, limit: 20,
    });
    expect(r).toEqual({ ok: true, value: { jobId: "job-bt2", starting: true } });
  });

  it("busy BT2 scraping banner keeps progress and working Stop", async () => {
    const fetch = vi.fn(async (_url: string, _init?: RequestInit) => json({ jobId: "job-bt2", status: "stopped" }));
    vi.stubGlobal("fetch", fetch);
    const job: AgentJob = {
      id: "job-bt2", kind: "scrape", sourceId: "src-1", postId: null,
      accountId: "acc-2", status: "running", postsProcessed: 1,
      newPosts: 1, postsTotal: 20, startedAt: null, finishedAt: null,
      error: null, message: null,
    };
    render(<JobBanner job={job} />);
    expect(screen.getByText(/1 \/ 20 posts/)).toBeTruthy();
    expect(screen.queryByText(/agent is not running/i)).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Stop/ }));
    await waitFor(() => expect(fetch).toHaveBeenCalled());
    expect(JSON.parse(String(fetch.mock.calls[0]![1]?.body))).toEqual({
      jobId: "job-bt2", accountId: "acc-2",
    });
  });
});
