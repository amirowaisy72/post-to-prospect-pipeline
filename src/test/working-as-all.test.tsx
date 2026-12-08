import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

function fetchMock() {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const path = String(url);
    const method = init?.method ?? "GET";
    if (path.endsWith("/health")) return jsonResponse({ chat: { watching: true, threads: 0 } });
    if (path.endsWith("/chat/threads")) return jsonResponse({ watching: true, threads: [] });
    if (path.endsWith("/agent/agents")) return jsonResponse(AGENTS_VIEW);
    if (path.endsWith("/agent/central") && method === "GET") return jsonResponse({});
    if (path.includes("/agent/central/") && method === "POST") {
      const kind = path.split("/").pop();
      return jsonResponse(
        {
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
        },
        202,
      );
    }
    return jsonResponse({}, 404);
  });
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
    expect(await screen.findByText("BT1 · Jerrell Corkery")).toBeInTheDocument();
    expect(await screen.findByText("BT2 · Second Person")).toBeInTheDocument();
    expect(screen.getByLabelText("Category / topic")).toBeInTheDocument();
    expect(screen.getByLabelText("Country (optional)")).toBeInTheDocument();
    expect(screen.getByLabelText("Posts per source")).toBeInTheDocument();
    expect(screen.getByLabelText("Who are you looking for?")).toBeInTheDocument();
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}") as AppState;
    expect(saved.activeAccountId).toBe("acc-1");
  });

  it("starts central sourcing, scraping and hunting for all active accounts", async () => {
    const fetch = fetchMock();
    vi.stubGlobal("fetch", fetch);
    await renderAt("/all-accounts");

    fireEvent.change(await screen.findByLabelText("Category / topic"), {
      target: { value: "stock market Pakistan" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start sourcing for all accounts" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Start scraping for all accounts" })).not.toBeDisabled(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Start scraping for all accounts" }));
    await waitFor(() =>
      expect(screen.getByRole("button", { name: "Start hunting for all accounts" })).not.toBeDisabled(),
    );
    fireEvent.change(screen.getByLabelText("Who are you looking for?"), {
      target: { value: "people learning stock market" },
    });
    fireEvent.click(screen.getByRole("button", { name: "Start hunting for all accounts" }));

    await waitFor(() => {
      const centralCalls = fetch.mock.calls.filter(([url]) =>
        String(url).includes("/agent/central/"),
      );
      expect(centralCalls.map(([url]) => String(url).split("/").pop())).toEqual([
        "sourcing",
        "scraping",
        "hunting",
      ]);
      for (const [, init] of centralCalls) {
        const body = JSON.parse(String((init as RequestInit).body));
        expect(body.accountIds).toEqual(["acc-1", "acc-2"]);
      }
      const sourcingBody = JSON.parse(String((centralCalls[0]![1] as RequestInit).body));
      expect(sourcingBody.keyword).toBe("stock market Pakistan");
      expect(sourcingBody.type).toBe("group");
      expect(sourcingBody.maxNew).toBe(5);
    });
  });
});
