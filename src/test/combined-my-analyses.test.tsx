import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";
const ACCOUNTS = [
  { id: "acc-1", name: "BT1", facebookName: "Jerrell Corkery" },
  { id: "acc-2", name: "BT2", facebookName: "BT2" },
  { id: "acc-3", name: "BT3", facebookName: "Ananya Sharma" },
].map((a) => ({ ...a, status: "active" as const, createdAt: "2026-12-07T00:00:00.000Z", facebookCreatedAt: null }));

function seedState(over: Partial<AppState> = {}): AppState {
  return { ...createSeedState(), accounts: ACCOUNTS, sources: [], posts: [], leads: [], activity: [], threads: [], chatMessages: [], settings: createDefaultSettings(), activeAccountId: "acc-3", defaultAccountId: "acc-1", workingAsAll: true, ...over };
}
async function renderAt(path: string) {
  const router = createRouter({ routeTree, context: { queryClient: new QueryClient() }, history: createMemoryHistory({ initialEntries: [path] }) });
  await router.load();
  return render(<RouterProvider router={router} />);
}
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

// Exact screenshot state: My analyses (4) separate strips with
// 10, 1, 0 and 9 matches (20 total), 1 rejected.
const run = (id: string, accountId: string, matches: number, rejected: number, status = "done") => ({
  id, accountId, status, createdAt: "2026-12-10T10:00:00.000Z", finishedAt: null,
  criteria: "People who interested in stock market", quantity: 5, provider: "ollama", model: "m",
  sourceIds: [`s-${accountId}`], progress: { people: 20, judged: 20, matches }, error: null,
  matchCount: matches, rejectedCount: rejected, live: false,
});
const RUNS: Record<string, ReturnType<typeof run>[]> = {
  "acc-1": [run("run-a", "acc-1", 10, 0, "stopped")],
  "acc-2": [run("run-b", "acc-2", 1, 0), run("run-c", "acc-2", 0, 0)],
  "acc-3": [run("run-d", "acc-3", 9, 1, "stopped")],
};
const ALL = Object.values(RUNS).flat();
const match = (runId: string, i: number) => ({
  personKey: `${runId}-p${i}`, name: `Person ${runId} ${i}`, profileUrl: `https://facebook.com/${runId}-${i}`,
  score: 85, bonus: 0, combined: 85, role: "member", reason: "Interested in stock market", quote: "Interested in stock market",
  where: "post", postId: "p", postUrl: "", postTitle: "", lastActiveAt: null, activityCount: 1,
});
function fetchMock() {
  return vi.fn(async (url: string) => {
    const path = String(url);
    if (path.includes("/health")) return json({ chat: { watching: true, threads: 0 } });
    if (path.endsWith("/jobs")) return json({ jobs: [] });
    if (path.includes("/sources?")) return json({ sources: [] });
    if (path.includes("/chat/threads")) return json({ watching: true, threads: [] });
    if (path.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
    if (path.endsWith("/agent/agents")) return json({ multiAgent: true, backend: "bitbrowser", agents: [] });
    if (path.includes("/analysis/unchecked")) return json({ sources: {} });
    if (path.includes("/analysis/runs?")) {
      const id = new URL(path, "http://agent").searchParams.get("accountId") ?? "";
      return json({ runs: RUNS[id] ?? [] });
    }
    const detail = ALL.find((r) => path.endsWith(`/analysis/runs/${r.id}`));
    if (detail) return json({ run: { ...detail, matches: Array.from({ length: detail.matchCount }, (_, i) => match(detail.id, i)), rejected: Array.from({ length: detail.rejectedCount }, (_, i) => match(`${detail.id}-rej`, i)) } });
    if (path.includes("/analysis/feedback")) return json({ labels: {} });
    return json({}, 404);
  });
}

describe("Working as all My analyses combined record", () => {
  afterEach(() => { vi.unstubAllGlobals(); vi.restoreAllMocks(); });
  beforeEach(() => { window.localStorage.clear(); vi.stubGlobal("fetch", fetchMock()); });

  it("4 analyses show as one combined total card opening one combined record with 20 matches", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderAt("/analysis");
    expect(await screen.findByText(/My analyses \(1\)/)).toBeInTheDocument();
    expect(screen.getByText(/20 matches/)).toBeInTheDocument();
    expect(screen.getByText(/1 rejected by the checks/)).toBeInTheDocument();
    const analysisLinks = screen.getAllByRole("link").filter((a) => (a.getAttribute("href") ?? "").startsWith("/analysis/"));
    expect(analysisLinks).toHaveLength(1);
    expect(analysisLinks[0]?.getAttribute("href")).toContain("/analysis/combined");
    fireEvent.click(analysisLinks[0]!);
    expect(await screen.findByText(/Matches \(20\)/)).toBeInTheDocument();
    expect(screen.getByText(/Rejected by checks \(1\)/)).toBeInTheDocument();
    expect(screen.getByText(/20 matches, 1 rejected by the checks/)).toBeInTheDocument();
  });

  it("Priya Sharma lead under another account shows in Working as all Leads with badge", async () => {
    const priya = { id: "lead-priya", name: "Priya Sharma", profileUrl: "https://facebook.com/priya", priority: "other", reason: "Interested in stock market", quotedComment: "", sourcePostId: "x", accountId: "acc-1", status: "new", firstMessageState: "pending" } as Lead;
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState({ activeAccountId: "acc-3", workingAsAll: true, leads: [priya] })));
    await renderAt("/leads");
    expect(await screen.findByText("Priya Sharma")).toBeInTheDocument();
    expect(screen.getByText(/Leads \(1\)/)).toBeInTheDocument();
    // sidebar badge syncs with the all-accounts list
    expect(screen.getAllByText("1")).toHaveLength(1);
  });

  it("individual account keeps its own separate analysis cards", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState({ activeAccountId: "acc-2", workingAsAll: false })));
    await renderAt("/analysis");
    expect(await screen.findByText(/My analyses \(1\)/)).toBeInTheDocument();
    const analysisLinks = screen.getAllByRole("link").filter((a) => (a.getAttribute("href") ?? "").startsWith("/analysis/"));
    expect(analysisLinks).toHaveLength(1);
    expect(analysisLinks.some((a) => (a.getAttribute("href") ?? "").includes("combined"))).toBe(false);
  });
});
