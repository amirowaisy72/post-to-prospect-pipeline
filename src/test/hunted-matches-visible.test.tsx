import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";

const ACCOUNTS = [
  { id: "acc-1", name: "BT1", facebookName: "Jerrell Corkery" },
  { id: "acc-2", name: "BT2", facebookName: "BT2" },
  { id: "acc-3", name: "BT3", facebookName: "Ananya Sharma" },
].map((a) => ({
  ...a,
  status: "active" as const,
  createdAt: "2026-12-07T00:00:00.000Z",
  facebookCreatedAt: null,
}));

function seedState(over: Partial<AppState> = {}): AppState {
  return {
    ...createSeedState(),
    accounts: ACCOUNTS,
    sources: [],
    posts: [],
    leads: [],
    activity: [],
    threads: [],
    chatMessages: [],
    settings: createDefaultSettings(),
    activeAccountId: "acc-3",
    defaultAccountId: "acc-1",
    workingAsAll: true,
    ...over,
  };
}

async function renderAt(path: string) {
  const router = createRouter({
    routeTree,
    context: { queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  await router.load();
  return render(<RouterProvider router={router} />);
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

// Exact reported state: 71/221 checked, 3 matches found, target 15;
// BT1 34/135 0 matches, BT2 8/8 1 match, BT3 29/78 2 matches.
const HUNTING_RUN = {
  id: "central-hunting",
  kind: "hunting",
  running: false,
  live: false,
  status: "stopped",
  startedAt: "2026-12-10T10:00:00.000Z",
  finishedAt: "2026-12-10T10:30:00.000Z",
  progress: { peopleChecked: 71, peopleTotal: 221, matchesFound: 3, matchesTarget: 15 },
  accounts: [
    { accountId: "acc-1", status: "stopped", detail: "Done — 0 match(es).", jobId: null, runId: "run-bt1", peopleChecked: 34, peopleTotal: 135, matchesFound: 0, matchesTarget: 5, attempt: 1 },
    { accountId: "acc-2", status: "done", detail: "Done — 1 match(es).", jobId: null, runId: "run-bt2", peopleChecked: 8, peopleTotal: 8, matchesFound: 1, matchesTarget: 5, attempt: 1 },
    { accountId: "acc-3", status: "stopped", detail: "Done — 2 match(es).", jobId: null, runId: "run-bt3", peopleChecked: 29, peopleTotal: 78, matchesFound: 2, matchesTarget: 5, attempt: 1 },
  ],
};

const match = (name: string) => ({
  personKey: name.toLowerCase().replace(/\s+/g, "-"),
  name,
  profileUrl: `https://www.facebook.com/${name.toLowerCase().replace(/\s+/g, ".")}`,
  score: 90,
  bonus: 0,
  combined: 90,
  role: "commenter",
  reason: "Interested in stock market",
  quote: "I want to learn stocks",
  where: "comment",
  postId: "p1",
  postUrl: "https://www.facebook.com/groups/x/posts/1",
  postTitle: "Stock post",
  lastActiveAt: null,
  activityCount: 1,
});

const RUNS: Record<string, unknown> = {
  "acc-2": [
    {
      id: "run-bt2", accountId: "acc-2", status: "done",
      createdAt: "2026-12-10T10:00:00.000Z", finishedAt: "2026-12-10T10:10:00.000Z",
      criteria: "People interested stock market", quantity: 5, provider: "ollama", model: "m",
      sourceIds: [], progress: { people: 8, judged: 8, matches: 1 }, error: null,
      matchCount: 1, live: false,
    },
  ],
};

function fetchMock() {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url);
    const method = init?.method ?? "GET";
    if (path.includes("/health")) return json({ chat: { watching: true, threads: 0 } });
    if (path.endsWith("/jobs")) return json({ jobs: [] });
    if (path.includes("/sources?")) return json({ sources: [] });
    if (path.includes("/chat/threads")) return json({ watching: true, threads: [] });
    if (path.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
    if (path.endsWith("/agent/agents")) {
      return json({
        multiAgent: true, backend: "bitbrowser",
        agents: ACCOUNTS.map((a, i) => ({
          accountId: a.id, facebookName: a.facebookName, profileId: `profile-${i + 1}`,
          port: 8001 + i, role: i === 0 ? "hub" : "sidecar", status: "running",
          activity: { state: "idle", detail: "", watching: true }, browser: "alive",
          sendsToday: 0, lastError: null, startedAt: "2026-12-10T09:00:00.000Z",
          logFile: "", stableMode: null,
        })),
      });
    }
    if (path.endsWith("/agent/orchestration")) return json({ detail: "not found" }, 404);
    if (path.endsWith("/chat/friend-settings")) return json({ send: true, accept: false });
    if (path.includes("/analysis/unchecked")) return json({ sources: {} });
    if (path.includes("/members/settings")) return json({ dailyCap: 30, usedToday: 0 });
    if (path.endsWith("/telegram/config")) return json({ hasToken: false, tokenMasked: "", chatId: "", enabled: false });
    if (path.endsWith("/agent/central") && method === "GET") return json({ hunting: HUNTING_RUN });
    if (path.includes("/analysis/runs?")) {
      const accountId = new URL(path, "http://agent").searchParams.get("accountId") ?? "";
      return json({ runs: RUNS[accountId] ?? [] });
    }
    if (path.endsWith("/analysis/runs/run-bt2")) {
      const summary = (RUNS["acc-2"] as Record<string, unknown>[])[0]!;
      return json({ run: { ...summary, matches: [match("BT2 Match Person")], rejected: [] } });
    }
    if (path.includes("/analysis/feedback") && method === "GET") return json({ labels: {} });
    if (path.includes("/analysis/feedback")) return json({ ok: true });
    return json({}, 404);
  });
}

describe("hunted matches are visible per account", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });
  beforeEach(() => {
    window.localStorage.clear();
    vi.stubGlobal("fetch", fetchMock());
  });

  it("Working as all hunting panel links each account's matches (BT2 1, BT3 2)", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderAt("/all-accounts");

    expect(await screen.findByText(/71\/221 people checked · 3 matches found · target 15 matches/)).toBeInTheDocument();
    const bt2 = await screen.findByRole("link", { name: /View 1 matches/ });
    expect(bt2.getAttribute("href")).toContain("/analysis/run-bt2");
    expect(bt2.getAttribute("href")).toContain("account=acc-2");
    const bt3 = screen.getByRole("link", { name: /View 2 matches/ });
    expect(bt3.getAttribute("href")).toContain("/analysis/run-bt3");
    expect(bt3.getAttribute("href")).toContain("account=acc-3");
    // Plainly says where the people are and that Leads needs the Add click.
    expect(screen.getByText(/not added to Leads automatically/)).toBeInTheDocument();
  });

  it("analysis run page shows BT2's match even while BT3 is the active account, and Add puts it in Leads under BT2", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderAt("/analysis/run-bt2?account=acc-2");

    expect(await screen.findByText("BT2 Match Person")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Add to Leads/ }));
    await waitFor(() => {
      const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}") as AppState;
      expect(saved.leads).toHaveLength(1);
      expect(saved.leads[0]!.name).toBe("BT2 Match Person");
      expect(saved.leads[0]!.accountId).toBe("acc-2");
    });
  });

  it("Leads tab in Working as all lists leads from every account with its account label", async () => {
    const lead = (name: string, accountId: string): Lead => ({
      id: `lead-${name}`, name, profileUrl: `https://www.facebook.com/${name}`,
      priority: "other", reason: "Match 90%", quotedComment: "hi",
      sourcePostId: "agent:p", accountId, status: "new",
      firstMessage: "Hi", firstMessageState: "ready", firstMessageVersion: "fm7",
    });
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(seedState({
        activeAccountId: "acc-1",
        leads: [lead("BT2Lead", "acc-2"), lead("BT3LeadOne", "acc-3"), lead("BT3LeadTwo", "acc-3")],
      })),
    );
    await renderAt("/leads");

    expect(await screen.findByText("BT2Lead")).toBeInTheDocument();
    expect(screen.getByText("BT3LeadOne")).toBeInTheDocument();
    expect(screen.getByText("BT3LeadTwo")).toBeInTheDocument();
    expect(screen.getByText(/BT2 · BT2/)).toBeInTheDocument();
    expect(screen.getAllByText(/BT3 · Ananya Sharma/).length).toBeGreaterThanOrEqual(2);
  });
});
