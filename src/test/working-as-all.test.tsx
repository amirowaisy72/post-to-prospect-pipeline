import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";

function seedState(): AppState {
  const base = createSeedState();
  return {
    ...base,
    accounts: [
      {
        id: "acc-1",
        name: "BT1",
        facebookName: "Jerrell Corkery",
        status: "active",
        createdAt: "2026-12-07T00:00:00.000Z",
        facebookCreatedAt: null,
      },
      {
        id: "acc-2",
        name: "BT2",
        facebookName: "Second Person",
        status: "active",
        createdAt: "2026-12-07T00:00:00.000Z",
        facebookCreatedAt: null,
      },
    ],
    sources: [],
    posts: [],
    leads: [],
    activity: [],
    threads: [],
    chatMessages: [],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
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

const jsonResponse = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });

const AGENTS_VIEW = {
  multiAgent: true,
  backend: "bitbrowser",
  agents: ["acc-1", "acc-2"].map((accountId, i) => ({
    accountId,
    facebookName: "",
    profileId: `profile-${i + 1}`,
    port: 8001 + i,
    role: i === 0 ? "hub" : "sidecar",
    status: "running",
    activity: { state: "idle", detail: "", watching: true },
    browser: "alive",
    sendsToday: 0,
    lastError: null,
    startedAt: "2026-12-08T00:00:00.000Z",
    logFile: "",
    stableMode: null,
  })),
};

function fetchMock(opts?: {
  jobs?: unknown[];
  central?: Record<string, unknown>;
  orchestration?: unknown;
  agents?: unknown;
  controlRuns?: Record<string, unknown>;
}) {
  let centralState: Record<string, unknown> = opts?.central ?? {};
  return vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url);
    const method = init?.method ?? "GET";
    if (path.includes("/health")) return jsonResponse({ chat: { watching: true, threads: 0 } });
    if (path.endsWith("/jobs")) return jsonResponse({ jobs: opts?.jobs ?? [] });
    if (path.includes("/sources?")) {
      const accountId = new URL(path, "http://agent").searchParams.get("accountId");
      const source = accountId === "acc-1"
        ? { id: "s1", name: "BT1 Stock Group", postCount: 10, peopleCount: 15 }
        : { id: "s3", name: "BT2 Stock Group", postCount: 8, peopleCount: 9 };
      return jsonResponse({ sources: [{ ...source, type: "group", url: "https://facebook.com/groups/x", memberCount: 100, status: "joined", accountId, lastScrapedAt: null }] });
    }
    if (path.includes("/chat/threads")) return jsonResponse({ watching: true, threads: [] });
    if (path.endsWith("/agent/agents")) return jsonResponse(opts?.agents ?? AGENTS_VIEW);
    if (path.endsWith("/agent/orchestration") && method === "GET") {
      return opts?.orchestration
        ? jsonResponse(opts.orchestration)
        : jsonResponse({ detail: "not found" }, 404);
    }
    if (path.endsWith("/chat/friend-settings")) {
      return jsonResponse({ send: true, accept: false });
    }
    if (path.includes("/analysis/unchecked")) {
      const accountId = new URL(path, "http://agent").searchParams.get("accountId");
      return jsonResponse({
        sources: accountId === "acc-1"
          ? { s1: { people: 15, unchecked: 4 }, s2: { people: 5, unchecked: 1 } }
          : { s3: { people: 9, unchecked: 9 } },
      });
    }
    if (path.includes("/members/settings")) {
      return jsonResponse({ dailyCap: 30, usedToday: 0 });
    }
    if (path.endsWith("/telegram/config")) {
      return jsonResponse({ hasToken: true, tokenMasked: "…1234", chatId: "-1001", enabled: true });
    }
    if (path.endsWith("/agent/central") && method === "GET") return jsonResponse(centralState);
    if (/\/agent\/central\/(pause|resume|stop)-all$/.test(path) && method === "POST") {
      return jsonResponse(centralState);
    }
    const control = path.match(/\/agent\/central\/(sourcing|scraping|members|hunting)\/(pause|resume|stop|restart)$/);
    if (control && method === "POST") {
      const run = opts?.controlRuns?.[control[2]!];
      if (!run) return jsonResponse({ detail: "not found" }, 404);
      centralState = { ...centralState, [control[1]!]: run };
      return jsonResponse(run, 202);
    }
    if (path.includes("/agent/central/") && method === "POST") {
      const kind = path.split("/").pop()!;
      const run = {
        id: `run-${kind}`,
        kind,
        running: true,
        startedAt: "2026-12-08T00:00:00.000Z",
        finishedAt: null,
        accounts: ["acc-1", "acc-2"].map((accountId) => ({
          accountId,
          status: "queued",
          detail: "",
          jobId: null,
          runId: null,
        })),
      };
      centralState = { ...centralState, [kind]: run };
      return jsonResponse(run, 202);
    }
    return jsonResponse({}, 404);
  });
}

function sourcingRun(overrides: Record<string, unknown>) {
  return {
    id: "run-sourcing",
    kind: "sourcing",
    running: true,
    live: true,
    startedAt: "2026-12-08T00:00:00.000Z",
    finishedAt: null,
    accounts: [
      { accountId: "acc-1", status: "running", detail: "", jobId: null, runId: null, queuePosition: 1 },
      { accountId: "acc-2", status: "queued", detail: "", jobId: null, runId: null, queuePosition: 2 },
    ],
    ...overrides,
  };
}

describe("Working as all dashboard", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
  });

  it("renders all accounts and central controls without changing active account", async () => {
    vi.stubGlobal("fetch", fetchMock());
    await renderAt("/all-accounts");

    expect(await screen.findByRole("heading", { name: "Working as all" })).toBeInTheDocument();
    expect((await screen.findAllByText("BT1 · Jerrell Corkery")).length).toBeGreaterThan(0);
    expect((await screen.findAllByText("BT2 · Second Person")).length).toBeGreaterThan(0);
    // Daily/outreach status is shown gracefully when the agent does
    // not report it yet, with the global settings as fallback.
    expect(screen.getByText("Daily posts, stories and outreach")).toBeInTheDocument();
    expect(screen.getAllByText("Not reported yet").length).toBeGreaterThan(0);
    expect(
      await screen.findByText("Friend requests (all accounts): sending On, accepting Off."),
    ).toBeInTheDocument();
    expect(
      screen.getByText("Telegram report (all accounts): On, configured."),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Data sourcing" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Scraping" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Scan members" })).toBeInTheDocument();
    expect(await screen.findByText(/20 sourced people · 15 AI checked · 5 new/)).toBeInTheDocument();
    expect(await screen.findByText(/9 sourced people · 0 AI checked · 9 new/)).toBeInTheDocument();
    expect(screen.getByLabelText("Posts per source")).toBeInTheDocument();
    expect(screen.getByLabelText("Who are you looking for?")).toBeInTheDocument();
    expect(await screen.findByText("1. Which data?")).toBeInTheDocument();
    expect(await screen.findByText("BT1 Stock Group")).toBeInTheDocument();
    expect(await screen.findByText("BT2 Stock Group")).toBeInTheDocument();
    expect(screen.getByText("Recheck people already checked for this query")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Data sourcing" }));
    expect(await screen.findByLabelText("Category / topic")).toBeInTheDocument();
    expect(screen.getByLabelText("Country (optional)")).toBeInTheDocument();
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}") as AppState;
    expect(saved.activeAccountId).toBe("acc-1");
    expect(saved.workingAsAll).toBe(true);
  });

  it("starts Data sourcing modal, Scraping, Scan members and hunting for all active accounts", async () => {
    const fetch = fetchMock();
    vi.stubGlobal("fetch", fetch);
    await renderAt("/all-accounts");

    fireEvent.click(await screen.findByRole("button", { name: "Data sourcing" }));
    fireEvent.change(await screen.findByLabelText("Category / topic"), {
      target: { value: "stock market Pakistan" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start search" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Scraping" })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Scraping" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Scan members" })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Scan members" }));
    const scanDialog = await screen.findByRole("dialog");
    fireEvent.change(within(scanDialog).getByLabelText("Who are you looking for?"), {
      target: { value: "People interested stock market" },
    });
    fireEvent.click(within(scanDialog).getByRole("button", { name: "Start reading members" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Start a new analysis for all accounts" })).not.toBeDisabled(),
    );
    fireEvent.change(screen.getByLabelText("Who are you looking for?"), {
      target: { value: "people learning stock market" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start a new analysis for all accounts" }));

    await waitFor(() => {
      const centralCalls = fetch.mock.calls.filter(([url]) =>
        String(url).includes("/agent/central/"),
      );
      expect(centralCalls.map(([url]) => String(url).split("/").pop())).toEqual([
        "sourcing",
        "scraping",
        "members",
        "hunting",
      ]);
      for (const [, init] of centralCalls) {
        const body = JSON.parse(String((init as RequestInit).body));
        expect(body.accountIds).toEqual(["acc-1", "acc-2"]);
      }
      const bodies = centralCalls.map(([, init]) =>
        JSON.parse(String((init as RequestInit).body)));
      for (const body of bodies) {
        expect(body.mode).toBe("once");
        expect(body.natural).toBe(false);
        expect(body.continuous).toBe(false);
        expect(body.rounds).toBe(1);
        expect(body.dailyCap).toBe(0);
      }
      expect(bodies[3].criteria).toBe("people learning stock market");
      expect(bodies[3].sourceIdsByAccount).toEqual({ "acc-1": ["s1"], "acc-2": ["s3"] });
      expect(bodies[3].rescan).toBe(false);
      expect(bodies[0].keyword).toBe("stock market Pakistan");
      expect(bodies[0].type).toBe("group");
      expect(bodies[0].maxNew).toBe(5);
      expect(bodies[1].allSources).toBe(true);
      expect(bodies[2].query).toBe("People interested stock market");
      expect(bodies[2].limit).toBe(15);
    });
  });

  it("shows Pause/Stop while sourcing waits for BitBrowser, then pause, resume, stop and clean restart", async () => {
    const waiting = sourcingRun({
      currentAccountId: "acc-1",
      nextAccountId: "acc-2",
      accounts: [
        {
          accountId: "acc-1",
          status: "waiting",
          detail: "BitBrowser unreachable, will retry",
          jobId: null,
          runId: null,
          queuePosition: 1,
          attempt: 2,
          retryAt: "2026-12-08T01:00:00.000Z",
        },
        { accountId: "acc-2", status: "queued", detail: "", jobId: null, runId: null, queuePosition: 2 },
      ],
    });
    const fetch = fetchMock({
      central: { sourcing: waiting },
      controlRuns: {
        pause: sourcingRun({ status: "paused", paused: true, running: true }),
        resume: sourcingRun({ status: "running" }),
        stop: sourcingRun({
          status: "stopped",
          running: false,
          live: false,
          finishedAt: "2026-12-08T02:00:00.000Z",
          accounts: [
            { accountId: "acc-1", status: "stopped", detail: "", jobId: null, runId: null },
            { accountId: "acc-2", status: "stopped", detail: "", jobId: null, runId: null },
          ],
        }),
        restart: sourcingRun({ status: "queued" }),
      },
    });
    vi.stubGlobal("fetch", fetch);
    await renderAt("/all-accounts");

    // Overall + per-account waiting/retry status, not "Failed".
    expect((await screen.findAllByText("Retrying BitBrowser connection")).length).toBe(2);
    expect(screen.queryByText("Failed")).not.toBeInTheDocument();
    expect(screen.getByText(/Waiting for BitBrowser to become reachable/)).toBeInTheDocument();
    expect(screen.getByText(/Current account: BT1/)).toBeInTheDocument();
    expect(screen.getByText(/Attempt 2/)).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Sourcing in progress" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "Pause all" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop all" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Pause sourcing" }));
    expect(await screen.findByRole("button", { name: "Resume sourcing" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Stop sourcing" })).toBeInTheDocument();
    expect(screen.getAllByText("Paused").length).toBeGreaterThan(0);

    fireEvent.click(screen.getByRole("button", { name: "Resume sourcing" }));
    expect(await screen.findByRole("button", { name: "Pause sourcing" })).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Stop sourcing" }));
    expect(await screen.findByRole("button", { name: "Restart sourcing" })).toBeInTheDocument();
    expect(screen.getByText(/Restart starts again cleanly/)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Restart sourcing" }));
    expect(await screen.findByRole("button", { name: "Pause sourcing" })).toBeInTheDocument();

    const controlCalls = fetch.mock.calls
      .map(([url]) => String(url))
      .filter((url) => /\/agent\/central\/sourcing\/(pause|resume|stop|restart)$/.test(url));
    expect(controlCalls.map((url) => url.split("/").pop())).toEqual([
      "pause",
      "resume",
      "stop",
      "restart",
    ]);
  });

  it("shows sourcing checked/found progress per account and total when both run", async () => {
    const run = sourcingRun({
      progress: { checked: 19, found: 5, target: 10, targetPerAccount: 5 },
      accounts: [
        {
          accountId: "acc-1", status: "running", detail: "Running.",
          jobId: "job-1", runId: null, phase: "finding groups/pages",
          checked: 12, found: 3, target: 5, attempts: 1,
        },
        {
          accountId: "acc-2", status: "running", detail: "Running.",
          jobId: "job-2", runId: null, phase: "finding groups/pages",
          checked: 7, found: 2, target: 5, attempts: 1,
        },
      ],
    });
    vi.stubGlobal("fetch", fetchMock({ central: { sourcing: run } }));
    await renderAt("/all-accounts");

    expect(await screen.findByText(/2 running/)).toBeInTheDocument();
    expect(screen.getByText(/Total progress: 19 checked, 5 found/)).toBeInTheDocument();
    expect(screen.getByText(/target 10 total \(5 per account\)/)).toBeInTheDocument();
    expect(screen.getByText(/12 checked, 3 found \/ target 5/)).toBeInTheDocument();
    expect(screen.getByText(/7 checked, 2 found \/ target 5/)).toBeInTheDocument();
    expect(screen.getAllByText("finding groups/pages")).toHaveLength(2);
  });

  it("shows the Data Sourcing strip at the top of All accounts for three sourcing accounts", async () => {
    const state = seedState();
    state.accounts.push({
      id: "acc-3",
      name: "BT3",
      facebookName: "Ananya Sharma",
      status: "active",
      createdAt: "2026-12-09T00:00:00.000Z",
      facebookCreatedAt: null,
    });
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
    const run = sourcingRun({
      progress: { checked: 0, found: 0, target: 9, targetPerAccount: 3 },
      accounts: [
        {
          accountId: "acc-1", status: "waiting", waitingFor: "agent",
          detail: "Waiting to retry — agent is not answering yet (attempt 5)",
          checked: 0, found: 0, target: 3, attempts: 5,
        },
        {
          accountId: "acc-2", status: "skipped",
          detail: "Daily limit reached (6 starts today).",
          checked: 0, found: 0, target: 3, attempts: 1,
        },
        {
          accountId: "acc-3", status: "waiting", waitingFor: "bitbrowser",
          detail: "Waiting to retry — interrupted (agent restarted) (attempt 4)",
          checked: 0, found: 0, target: 3, attempts: 4,
        },
      ],
    });
    vi.stubGlobal("fetch", fetchMock({ central: { sourcing: run } }));
    await renderAt("/all-accounts");

    const strip = await screen.findByTestId("central-top-progress");
    expect(strip).toHaveTextContent("Finding new groups/pages");
    expect(strip).toHaveTextContent("0 checked, 0 found");
    expect(strip).toHaveTextContent("· waiting in the queue");
    expect(strip).toHaveTextContent("BT1 · Jerrell Corkery: 0 checked, 0 found · Retrying");
    expect(strip).toHaveTextContent("BT2 · Second Person: 0 checked, 0 found · Skipped");
    expect(strip).toHaveTextContent("BT3 · Ananya Sharma: 0 checked, 0 found · Retrying BitBrowser connection");
    // The strip is above the All accounts card, not buried in the
    // sourcing card further down the page.
    const allAccountsHeading = screen.getByText(
      "Every account, its agent, current activity, stable mode and errors.",
    );
    expect(
      strip.compareDocumentPosition(allAccountsHeading) &
        Node.DOCUMENT_POSITION_FOLLOWING,
    ).toBeTruthy();
  });

  it("shows scraping sources/posts progress per account and total when both run", async () => {
    const run = {
      id: "run-scraping", kind: "scraping", running: true, live: true,
      startedAt: "2026-12-09T18:20:00+05:00", finishedAt: null,
      mode: "natural", round: 1,
      progress: {
        checked: 3, found: 62, target: 7, sourcesChecked: 3,
        sourcesTotal: 7, postsScraped: 62, postsTarget: 140,
      },
      accounts: [
        {
          accountId: "acc-1", status: "running", detail: "Running.",
          phase: "scraping sources", attempts: 1, sourcesChecked: 2,
          sourcesTotal: 4, postsScraped: 37, postsTarget: 80,
        },
        {
          accountId: "acc-2", status: "running", detail: "Running.",
          phase: "Stock Talk: scraping post 4/20", attempts: 1,
          sourcesChecked: 1,
          sourcesTotal: 3, postsScraped: 25, postsTarget: 60,
        },
      ],
    };
    vi.stubGlobal("fetch", fetchMock({ central: { scraping: run } }));
    await renderAt("/all-accounts");

    expect(await screen.findByText(/Total progress: 3\/7 sources checked · 62 posts scraped/)).toBeInTheDocument();
    expect(screen.getByText(/up to 140 posts/)).toBeInTheDocument();
    expect(screen.getAllByText(/2\/4 sources checked · 37 posts scraped/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/1\/3 sources checked · 25 posts scraped/).length).toBeGreaterThan(0);
    expect(screen.getAllByText("scraping sources")).toHaveLength(1);
    expect(screen.getByTestId("central-top-progress")).toHaveTextContent(
      "Stock Talk: scraping post 4/20",
    );
    expect(screen.queryByText("queued")).not.toBeInTheDocument();
  });

  it("shows hunting people/matches progress strip per account and total, no stale queued", async () => {
    const run = {
      id: "run-hunting", kind: "hunting", running: true, live: true,
      startedAt: "2026-12-09T18:20:00+05:00", finishedAt: null,
      mode: "natural", round: 1,
      progress: {
        checked: 42, found: 3, target: 100, peopleChecked: 42,
        peopleTotal: 100, matchesFound: 3, matchesTarget: 20,
      },
      accounts: [
        {
          accountId: "acc-1", status: "running", detail: "queued",
          phase: "queued", attempts: 1, peopleChecked: 42,
          peopleTotal: 100, matchesFound: 3, matchesTarget: 20,
        },
        {
          accountId: "acc-2", status: "waiting",
          detail: "Waiting for the current analysis to finish.",
          phase: "waiting for current analysis", attempts: 1,
          queuePosition: 1, peopleChecked: 0, peopleTotal: null,
          matchesFound: 0, matchesTarget: 20,
        },
      ],
    };
    vi.stubGlobal("fetch", fetchMock({ central: { hunting: run } }));
    await renderAt("/all-accounts");

    expect((await screen.findAllByText(/42\/100 people checked · 3 matches found/)).length).toBeGreaterThan(0);
    expect(screen.getByText(/Total progress: 42\/100 people checked · 3 matches found/)).toBeInTheDocument();
    expect(screen.getAllByText(/42\/100 people checked · 3 matches/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/0\/\? people checked · 0 matches/).length).toBeGreaterThan(0);
    expect(screen.getByText("waiting for current analysis")).toBeInTheDocument();
    expect(screen.queryByText("queued")).not.toBeInTheDocument();
  });

  it("shows Scan members collective and per-account progress at the top", async () => {
    const run = {
      id: "run-members", kind: "members", running: true, live: true,
      startedAt: "2026-12-10T01:31:00+05:00", finishedAt: null,
      progress: {
        sourcesChecked: 3, sourcesTotal: 7, peopleChecked: 45,
        peopleTotal: 105, matchesFound: 4,
      },
      accounts: [
        {
          accountId: "acc-1", status: "running", detail: "Running.",
          phase: "scanning members", sourcesChecked: 2, sourcesTotal: 4,
          peopleChecked: 30, peopleTotal: 60, matchesFound: 3,
        },
        {
          accountId: "acc-2", status: "running", detail: "Running.",
          phase: "scanning members", sourcesChecked: 1, sourcesTotal: 3,
          peopleChecked: 15, peopleTotal: 45, matchesFound: 1,
        },
      ],
    };
    vi.stubGlobal("fetch", fetchMock({ central: { members: run } }));
    await renderAt("/all-accounts");
    const strip = await screen.findByTestId("central-top-progress");
    expect(strip).toHaveTextContent("Scanning members");
    expect(strip).toHaveTextContent("3/7 groups scanned · 45 people read · 4 matches");
    expect(strip).toHaveTextContent("BT1 · Jerrell Corkery: 2/4 groups scanned · 30 people read · 3 matches");
    expect(strip).toHaveTextContent("BT2 · Second Person: 1/3 groups scanned · 15 people read · 1 matches");
  });

  it("shows daily unique post/story and outreach status per account when reported", async () => {
    const now = new Date().toISOString();
    const agents = {
      ...AGENTS_VIEW,
      agents: AGENTS_VIEW.agents.map((a) =>
        a.accountId === "acc-2"
          ? {
              ...a,
              stableMode: {
                accountId: "acc-2",
                enabled: true,
                topic: "stock market",
                state: "scheduled",
                nextPostAt: null,
                nextStoryAt: new Date(Date.now() + 3600_000).toISOString(),
                nextDueAt: null,
                pausedUntil: null,
                lastError: "",
                lastPostAt: now,
                lastStoryAt: null,
                fails: 0,
              },
            }
          : a,
      ),
    };
    vi.stubGlobal(
      "fetch",
      fetchMock({
        agents,
        orchestration: {
          updatedAt: now,
          accounts: [
            {
              accountId: "acc-1",
              daily: {
                date: now.slice(0, 10),
                post: { status: "done", at: now, unique: true },
                story: { status: "scheduled", at: now, unique: true },
              },
              outreach: {
                strategy: "Comment first, then message",
                friendRequests: { state: "running", sentToday: 3, cap: 20, queued: 1 },
                priorityReplies: { state: "waiting", queued: 2 },
                telegramReport: { enabled: true, lastSentAt: now },
              },
            },
          ],
        },
      }),
    );
    await renderAt("/all-accounts");

    expect(await screen.findByText(/Done · unique today/)).toBeInTheDocument();
    expect(screen.getByText(/Scheduled · unique today/)).toBeInTheDocument();
    expect(screen.getByText("Comment first, then message")).toBeInTheDocument();
    expect(screen.getByText(/3 of 20 sent today/)).toBeInTheDocument();
    expect(screen.getByText(/2 queued/)).toBeInTheDocument();
    expect(screen.getByText(/On · Last sent/)).toBeInTheDocument();
    // Second account: daily status derived from stable mode, the
    // rest honestly not reported yet.
    expect(screen.getByText(/Done today/)).toBeInTheDocument();
    expect(screen.getByText(/Not yet today/)).toBeInTheDocument();
    expect(screen.getAllByText("Not reported yet").length).toBeGreaterThan(0);
  });
  it("Data Sourcing strip matches All accounts central scraping figures, not single-job 0", async () => {
    const seed = seedState();
    seed.accounts.push({
      id: "acc-3", name: "BT3", facebookName: "Ananya Sharma",
      status: "active", createdAt: "2026-12-09T00:00:00.000Z",
      facebookCreatedAt: null,
    });
    seed.workingAsAll = true;
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    const run = {
      id: "run-scraping", kind: "scraping", running: true, live: true,
      startedAt: "2026-12-10T13:44:00+05:00", finishedAt: null,
      progress: { sourcesChecked: 19, sourcesTotal: 29, postsScraped: 2 },
      accounts: [
        { accountId: "acc-1", status: "running", detail: "", sourcesChecked: 8, sourcesTotal: 10, postsScraped: 1 },
        { accountId: "acc-2", status: "done", detail: "", sourcesChecked: 3, sourcesTotal: 3, postsScraped: 1 },
        { accountId: "acc-3", status: "running", detail: "", sourcesChecked: 8, sourcesTotal: 16, postsScraped: 0 },
      ],
    };
    vi.stubGlobal("fetch", fetchMock({
      central: { scraping: run },
      jobs: [{
        id: "job-1", kind: "scrape", sourceId: "s1", postId: null,
        status: "running", postsProcessed: 0, newPosts: 0,
        startedAt: null, finishedAt: null, error: null, message: null,
        accountId: "acc-3",
      }],
    }));
    await renderAt("/data-sourcing");

    const strip = await screen.findByTestId("central-top-progress");
    expect(strip).toHaveTextContent("19/29 sources checked · 2 posts scraped");
    expect(strip).toHaveTextContent("BT1 · Jerrell Corkery: 8/10 sources checked · 1 posts scraped");
    expect(strip).toHaveTextContent("BT2 · Second Person: 3/3 sources checked · 1 posts scraped");
    expect(strip).toHaveTextContent("BT3 · Ananya Sharma: 8/16 sources checked · 0 posts scraped");
    expect(screen.queryByText("0 posts", { exact: true })).not.toBeInTheDocument();
  });
});
