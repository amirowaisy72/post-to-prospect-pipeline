import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState } from "@/lib/types";

// Same harness as agent-control.test.tsx: the root route's shell
// renders a literal <html> element, which jsdom cannot render
// inside the test container.
(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";

const AGENTS_VIEW = {
  multiAgent: true,
  backend: "bitbrowser",
  agents: [
    {
      accountId: "acc-1",
      facebookName: "",
      profileId: "aaaaaaaa-1111-1111-1111-111111111111",
      port: 8001,
      role: "hub",
      status: "running",
      activity: { state: "idle", detail: "", watching: true },
      browser: "alive",
      sendsToday: 3,
      lastError: null,
      startedAt: "2026-12-07T03:00:00.000Z",
      logFile: "",
    },
    {
      accountId: "acc-2",
      facebookName: "",
      profileId: "bbbbbbbb-2222-2222-2222-222222222222",
      port: 8002,
      role: "sidecar",
      status: "running",
      activity: { state: "busy", detail: "scraping posts", watching: false },
      browser: "alive",
      sendsToday: 1,
      lastError: null,
      startedAt: "2026-12-07T03:01:00.000Z",
      logFile: "agent/logs/agent-acc-2.log",
    },
  ],
};

function seedState(): AppState {
  const base = createSeedState();
  return {
    ...base,
    accounts: [
      {
        id: "acc-1",
        name: "Master",
        facebookName: "Amir Owaisy",
        status: "active",
        createdAt: "2026-11-12T00:00:00.000Z",
        facebookCreatedAt: "2020-01-01",
      },
      {
        id: "acc-2",
        name: "Second",
        facebookName: "Priya Sharma",
        status: "active",
        createdAt: "2026-11-12T00:00:00.000Z",
        facebookCreatedAt: "2020-01-01",
      },
    ],
    sources: [],
    posts: [],
    leads: [],
    activity: [],
    threads: [],
    chatMessages: [],
    settings: { ...createDefaultSettings(), geminiApiKey: "test-key" },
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

/** Hub up with two agents; `agentsView` overrides fields of the
 * mocked /agent/agents response. */
const agentUpFetch = (agentsView: Record<string, unknown> = {}) =>
  vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? "GET";
    if (String(url).includes("/health")) {
      return jsonResponse({ chat: { watching: true, threads: 0 } });
    }
    if (String(url).includes("/chat/threads")) {
      return jsonResponse({ watching: true, threads: [] });
    }
    if (String(url).endsWith("/agent/agents") && method === "GET") {
      return jsonResponse({ ...AGENTS_VIEW, ...agentsView });
    }
    if (String(url).endsWith("/agent/agents/reconcile")) {
      return jsonResponse({ ...AGENTS_VIEW, ...agentsView });
    }
    if (String(url).endsWith("/agent/agents/acc-2/restart")) {
      return jsonResponse({ ...AGENTS_VIEW.agents[1], status: "starting" });
    }
    if (String(url).endsWith("/agent/agents/acc-2/stop")) {
      return jsonResponse({ ...AGENTS_VIEW.agents[1], status: "stopped" });
    }
    if (String(url).endsWith("/agent/agents/acc-1/restart")) {
      return jsonResponse({ ...AGENTS_VIEW.agents[0], status: "running" });
    }
    if (String(url).endsWith("/agent/agents/acc-1/stop")) {
      return jsonResponse({ ...AGENTS_VIEW.agents[0], status: "running" });
    }
    return jsonResponse({}, 404);
  });

describe("Agents page", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
  });

  it("renders the agents list with store names, statuses, ports and activity", async () => {
    vi.stubGlobal("fetch", agentUpFetch());
    await renderAt("/agents");

    expect(await screen.findByRole("heading", { name: "Agents" })).toBeInTheDocument();
    // Names come from the app store (name + Facebook name), not the hub.
    expect(await screen.findByText("Master · Amir Owaisy")).toBeInTheDocument();
    expect(await screen.findByText("Second · Priya Sharma")).toBeInTheDocument();
    expect((await screen.findAllByText("Running")).length).toBe(2);
    expect(await screen.findByText(/8001/)).toBeInTheDocument();
    expect(await screen.findByText(/8002/)).toBeInTheDocument();
    expect(await screen.findByText("scraping posts")).toBeInTheDocument();
    // Every account row has Restart/Stop, hub included.
    expect((await screen.findAllByRole("button", { name: "Restart" })).length).toBe(2);
    expect((await screen.findAllByRole("button", { name: "Stop" })).length).toBe(2);
  });

  it("says plainly when only one account is linked", async () => {
    vi.stubGlobal(
      "fetch",
      agentUpFetch({
        multiAgent: false,
        agents: [AGENTS_VIEW.agents[0]],
      }),
    );
    await renderAt("/agents");

    expect(
      await screen.findByText(/Only one BitBrowser account is linked/),
    ).toBeInTheDocument();
    expect(await screen.findByText("Master · Amir Owaisy")).toBeInTheDocument();
  });

  it("restarts a sidecar from its row", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agents");
    fireEvent.click((await screen.findAllByRole("button", { name: /^Restart/ }))[1]!);

    await waitFor(() => {
      const restart = fetchMock.mock.calls.find(([url]) =>
        String(url).endsWith("/agent/agents/acc-2/restart"),
      );
      expect(restart).toBeDefined();
      const init = (restart as unknown as [string, RequestInit | undefined])[1];
      expect(init?.method).toBe("POST");
    });
    expect(await screen.findByText(/Restarting Second/)).toBeInTheDocument();
  });

  it("hub row Restart and Stop buttons work", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agents");
    fireEvent.click((await screen.findAllByRole("button", { name: /^Restart/ }))[0]!);
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) =>
      String(url).endsWith("/agent/agents/acc-1/restart"))).toBe(true));
    fireEvent.click((await screen.findAllByRole("button", { name: /^Stop/ }))[0]!);
    await waitFor(() => expect(fetchMock.mock.calls.some(([url]) =>
      String(url).endsWith("/agent/agents/acc-1/stop"))).toBe(true));
  });

  it("starts all agents via reconcile", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agents");
    fireEvent.click(await screen.findByRole("button", { name: /Start all agents/ }));

    await waitFor(() => {
      const reconcile = fetchMock.mock.calls.find(([url]) =>
        String(url).endsWith("/agent/agents/reconcile"),
      );
      expect(reconcile).toBeDefined();
    });
    expect(await screen.findByText(/Starting all agents/)).toBeInTheDocument();
  });

  it("says plainly when the hub is down", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new Error("network down");
      }),
    );
    await renderAt("/agents");

    expect((await screen.findAllByText("Agent offline")).length).toBeGreaterThan(0);
    expect(await screen.findByText(/Check the agent window \(run-agent\.bat\)/)).toBeInTheDocument();
  });
});
