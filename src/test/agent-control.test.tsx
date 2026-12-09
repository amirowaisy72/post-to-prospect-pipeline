import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState } from "@/lib/types";

// Same harness as inbox-retry.test.tsx: the root route's shell
// renders a literal <html> element, which jsdom cannot render
// inside the test container.
(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";

const STATUS = {
  online: true,
  profile: "G:\\Web Apps\\post-to-prospect-pipeline\\agent\\profiles\\acc-1",
  profileExists: true,
  headed: false,
  browser: "alive",
  watching: true,
  watchedThreads: 1,
  chatStartBusy: false,
  lastSessionCheck: {
    state: "ok",
    at: "2026-11-13T03:00:00.000Z",
    detail: {
      url: "https://www.facebook.com/messages",
      title: "Messenger",
      body_len: 12345,
      links_count: 87,
      selectors: { "Your profile": 1, Account: 1, "/me/": 1, Messenger: 1 },
    },
  },
  sendsToday: 3,
  sendsTodayDate: "2026-11-13",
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
    ],
    sources: [],
    posts: [],
    leads: [],
    activity: [],
    threads: [
      {
        id: "thread-1",
        accountId: "acc-1",
        profileUrl: "https://www.facebook.com/zainab.ansari",
        profileName: "Zainab",
        sourceType: "comment",
        sourceText: "I'm new in Stock Market and Trading.",
        sourceUrl: "",
        shortlistNote: "Beginner",
        status: "active",
        createdAt: "2026-11-13T02:19:00.000Z",
      },
    ],
    chatMessages: [
      {
        id: "msg-1",
        threadId: "thread-1",
        role: "agent",
        text: "Hi Zainab! I read your comment.",
        createdAt: "2026-11-13T02:19:00.000Z",
        delivery: "pending-messenger",
        sendStage: "checking session",
        sendStageSince: new Date(Date.now() - 45000).toISOString(),
        sendStageDetail: null,
      },
    ],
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

/** Agent up; session-check outcome is the caller's choice.
 * `bitbrowserView` overrides fields of the mocked
 * /agent/bitbrowser response. */
const agentUpFetch = (sessionState = "ok", bitbrowserView: Record<string, unknown> = {}) =>
  vi.fn(async (url: string) => {
    if (String(url).includes("/health")) {
      return jsonResponse({ chat: { watching: true, threads: 1 } });
    }
    if (String(url).includes("/chat/threads")) {
      return jsonResponse({ watching: true, threads: [] });
    }
    if (String(url).startsWith("http://127.0.0.1:8001/agent/status")) {
      return jsonResponse(STATUS);
    }
    if (String(url).endsWith("/agent/logs")) {
      return jsonResponse({ lines: ["2026-11-13T03:00:00Z session check: ok (url=https://www.facebook.com/messages, body_len=12345)"] });
    }
    if (String(url).endsWith("/agent/signin")) {
      return jsonResponse({
        ok: true,
        accountId: "acc-1",
        profile: "G:\\Web Apps\\post-to-prospect-pipeline\\agent\\profiles\\acc-1",
        detail: "Browser opened — sign in to Facebook yourself in that window, then press Relaunch browser.",
      });
    }
    if (String(url).endsWith("/agent/session-check")) {
      return jsonResponse({
        state: sessionState,
        at: "2026-11-13T03:05:00.000Z",
        detail: {
          url: "https://www.facebook.com/messages",
          title: sessionState === "empty" ? "?" : "Messenger",
          body_len: sessionState === "empty" ? -1 : 12345,
          links_count: sessionState === "empty" ? -1 : 87,
          selectors:
            sessionState === "empty"
              ? { "Your profile": "error", Account: "error", "/me/": "error", Messenger: "error" }
              : { "Your profile": 1, Account: 1, "/me/": 1, Messenger: 1 },
        },
      });
    }
    if (String(url).endsWith("/agent/browser-relaunch")) {
      return jsonResponse({ relaunched: true, browser: "alive", profile: STATUS.profile, headed: false });
    }
    if (String(url).endsWith("/agent/reload")) {
      return jsonResponse({ reloaded: true, state: "ok", at: "2026-11-13T03:05:00.000Z", detail: STATUS.lastSessionCheck.detail });
    }
    if (String(url).endsWith("/agent/unwatch")) {
      return jsonResponse({ watching: false });
    }
    if (String(url).endsWith("/chat/watch")) {
      return jsonResponse({ watching: true, threads: 1 });
    }
    if (String(url).endsWith("/agent/bitbrowser")) {
      return jsonResponse({
        backend: "chromium",
        apiUrl: "http://127.0.0.1:54345",
        apiKeyConfigured: false,
        profiles: {},
        available: true,
        availableError: null,
        profileCount: 1,
        profilesFound: [{ id: "11111111-1111-1111-1111-111111111111", name: "acc-1" }],
        listError: null,
        ...bitbrowserView,
      });
    }
    return jsonResponse({}, 404);
  });

describe("Agent Control page", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
  });

  it("shows the agent status: profile, headless, browser, watching, session, sends today", async () => {
    vi.stubGlobal("fetch", agentUpFetch());
    await renderAt("/agent-control");

    expect(await screen.findByRole("heading", { name: "Agent Control" })).toBeInTheDocument();
    expect(await screen.findByText(/G:\\Web Apps\\post-to-prospect-pipeline\\agent\\profiles\\acc-1/)).toBeInTheDocument();
    expect(await screen.findByText(/Headless \(silent\)/)).toBeInTheDocument();
    expect(await screen.findByText("Alive")).toBeInTheDocument();
    expect(await screen.findByText(/3 \/ 45/)).toBeInTheDocument();
    // Session from the last check — badge in the status card + the
    // verdict box below the controls.
    expect((await screen.findAllByText("Session OK")).length).toBe(2);
    expect(await screen.findByText(/Checking session/)).toBeInTheDocument();
    expect(await screen.findByText(/session check: ok/)).toBeInTheDocument();
  });

  it("re-checks the session and shows Session OK", async () => {
    const fetchMock = agentUpFetch("ok");
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");
    fireEvent.click(await screen.findByRole("button", { name: /Re-check session/ }));

    await waitFor(() => {
      const check = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/agent/session-check"));
      expect(check).toBeDefined();
    });
    expect((await screen.findAllByText("Session OK")).length).toBe(2);
    // body_len 12345 in the session detail + in the log line.
    expect((await screen.findAllByText(/12345/)).length).toBe(2);
  });

  it("shows the empty verdict with the browser-restart fix when the session is still empty", async () => {
    const fetchMock = agentUpFetch("empty");
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");
    fireEvent.click(await screen.findByRole("button", { name: /Re-check session/ }));

    expect(await screen.findByText("Still empty — restart the browser")).toBeInTheDocument();
    expect(await screen.findByText(/Click Relaunch browser/)).toBeInTheDocument();
    // The empty detail is visible too (body_len -1 and links_count -1).
    expect((await screen.findAllByText("-1")).length).toBe(2);
  });

  it("relaunches the browser and tells the user to re-check the session", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");
    fireEvent.click(await screen.findByRole("button", { name: /Relaunch browser/ }));

    await waitFor(() => {
      const relaunch = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/agent/browser-relaunch"));
      expect(relaunch).toBeDefined();
    });
    expect(await screen.findByText(/Browser relaunched \(alive\)/)).toBeInTheDocument();
    expect(await screen.findByText(/Now click Re-check session/)).toBeInTheDocument();
  });

  it("reloads the Messenger page and re-checks the session", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");
    fireEvent.click(await screen.findByRole("button", { name: /Reload Messenger page/ }));

    await waitFor(() => {
      const reload = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/agent/reload"));
      expect(reload).toBeDefined();
    });
    expect(await screen.findByText(/Messenger page reloaded/)).toBeInTheDocument();
  });

  it("stops watching via the unwatch endpoint", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");
    fireEvent.click(await screen.findByRole("button", { name: /Stop watching/ }));

    await waitFor(() => {
      const unwatch = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/agent/unwatch"));
      expect(unwatch).toBeDefined();
    });
    expect(await screen.findByText(/Watching stopped/)).toBeInTheDocument();
  });

  it("says plainly when the agent is down — and what cannot be done from the UI", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new Error("network down");
      }),
    );
    await renderAt("/agent-control");

    expect((await screen.findAllByText("Agent offline")).length).toBeGreaterThan(0);
    expect(await screen.findByText(/Check the agent window \(run-agent\.bat\)/)).toBeInTheDocument();
    // The honest limits box is always visible, agent up or down.
    expect(await screen.findByText(/What the UI can NOT do/)).toBeInTheDocument();
    expect(await screen.findByText(/Press Ctrl\+C in that window/)).toBeInTheDocument();
    expect(await screen.findByText(/Sign in only once/)).toBeInTheDocument();
  });

  it("opens the sign-in window and tells the user to sign in himself", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");
    fireEvent.click(await screen.findByRole("button", { name: /Sign in to Facebook/ }));

    await waitFor(() => {
      const signin = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/agent/signin"));
      expect(signin).toBeDefined();
      // The agent opens the window for the ACTIVE account — no
      // password, no other app's profile.
      const init = (signin as unknown as [string, RequestInit | undefined])[1];
      expect(JSON.parse(String(init?.body ?? "{}"))).toEqual({ accountId: "acc-1" });
    });
    expect(await screen.findByText(/Chrome window opened/)).toBeInTheDocument();
    expect(await screen.findByText(/click Relaunch browser/)).toBeInTheDocument();
  });

  it("shows the BitBrowser card and saves the profile mapping", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");

    // The card loads the saved setup: Chromium by default, one
    // BitBrowser profile found, and a row for the seeded account.
    expect(await screen.findByText("BitBrowser")).toBeInTheDocument();
    expect(await screen.findByText(/Connected · 1 profile found/)).toBeInTheDocument();
    const profileInput = await screen.findByLabelText(/BitBrowser profile id for Master/);
    expect(profileInput).toBeInTheDocument();

    fireEvent.change(profileInput, {
      target: { value: "11111111-1111-1111-1111-111111111111" },
    });
    fireEvent.click(await screen.findByRole("button", { name: /Save BitBrowser settings/ }));

    await waitFor(() => {
      // The mount GET to /agent/bitbrowser is recorded first — the
      // save is the POST to the same URL.
      const save = fetchMock.mock.calls.find((call) => {
        const [url, init] = call as unknown as [string, RequestInit | undefined];
        return String(url).endsWith("/agent/bitbrowser") && init?.method === "POST";
      });
      expect(save).toBeDefined();
      const init = (save as unknown as [string, RequestInit | undefined])[1];
      expect(JSON.parse(String(init?.body ?? "{}"))).toEqual({
        backend: "chromium",
        apiUrl: "http://127.0.0.1:54345",
        profiles: { "acc-1": "11111111-1111-1111-1111-111111111111" },
        // Current account ids: deleted/orphan mappings cannot resurrect.
        accountIds: ["acc-1"],
      });
    });
    expect(await screen.findByText(/Saved — back to the agent's own Chrome/)).toBeInTheDocument();
  });

  it("sends the Local API token with the settings when one is typed", async () => {
    const fetchMock = agentUpFetch();
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");

    const tokenInput = await screen.findByLabelText(/Local API token/);
    expect(tokenInput).toBeInTheDocument();
    fireEvent.change(tokenInput, { target: { value: "tok-123" } });
    fireEvent.click(await screen.findByRole("button", { name: /Save BitBrowser settings/ }));

    await waitFor(() => {
      const save = fetchMock.mock.calls.find((call) => {
        const [url, init] = call as unknown as [string, RequestInit | undefined];
        return String(url).endsWith("/agent/bitbrowser") && init?.method === "POST";
      });
      expect(save).toBeDefined();
      const init = (save as unknown as [string, RequestInit | undefined])[1];
      const body = JSON.parse(String(init?.body ?? "{}"));
      expect(body.apiKey).toBe("tok-123");
    });
  });

  it("Working as all stale Master: header 2/2 and status card online agree", async () => {
    const seed = seedState();
    seed.accounts = [
      { ...seed.accounts[0]!, id: "acc-b37fe7d3", name: "Master" },
      { ...seed.accounts[0]!, id: "acc-1", name: "BT1" },
      { ...seed.accounts[0]!, id: "acc-2", name: "BT2" },
    ];
    seed.activeAccountId = "acc-b37fe7d3";
    seed.defaultAccountId = "acc-b37fe7d3";
    seed.workingAsAll = true;
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    const base = agentUpFetch();
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.includes("/agent/activity")) return jsonResponse({
        state: "idle", detail: "", watching: true,
        watchingAccounts: ["acc-1", "acc-2"], agentsOnline: 2, agentsTotal: 2,
      });
      if (path.endsWith("/agent/agents")) return jsonResponse({
        multiAgent: true, backend: "bitbrowser",
        agents: ["acc-1", "acc-2"].map((accountId, i) => ({
          accountId, facebookName: "", profileId: `p${i}`, port: 8001 + i,
          role: i ? "sidecar" : "hub", status: "running",
          activity: { state: "idle", detail: "", watching: true },
          browser: "alive", sendsToday: 0, lastError: null,
          startedAt: null, logFile: "", stableMode: null,
        })),
      });
      if (path.includes("/agent/status")) {
        await new Promise((resolve) => setTimeout(resolve, 100));
        return jsonResponse({
          detail: "The agent is busy and did not answer this request — work may already be running. Check Agents/Data Sourcing before retrying.",
        }, 503);
      }
      return (base as unknown as (u: string, i?: RequestInit) => Promise<Response>)(url, init);
    }));
    await renderAt("/agent-control");
    expect(await screen.findByText(/Agents online 2\/2/)).toBeInTheDocument();
    expect(await screen.findByText("Online")).toBeInTheDocument();
    expect(screen.queryByText("Agent offline")).toBeNull();
    expect(screen.queryByText("Agent busy")).toBeNull();
    expect(screen.queryByText(/Chat agent is not running/)).toBeNull();
  });

  it("shows the list error plainly when BitBrowser answers but its profile list fails", async () => {
    const fetchMock = agentUpFetch("ok", {
      profileCount: 0,
      profilesFound: [],
      listError: "BitBrowser refused /browser/list: unauthorized",
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agent-control");

    expect(await screen.findByText(/Connected · 0 profiles found/)).toBeInTheDocument();
    expect(await screen.findByText(/profile list could not be read/)).toBeInTheDocument();
    expect(
      await screen.findByText(/BitBrowser refused \/browser\/list: unauthorized/),
    ).toBeInTheDocument();
  });
});

describe("BT3 settings onboarding", () => {
  it("always shows mapping form when settings load fails", async () => {
    const seed = seedState();
    seed.accounts = ["BT1", "BT2", "BT3"].map((name, i) => ({
      ...seed.accounts[0]!, id: `acc-${i + 1}`, name,
      facebookName: i === 2 ? "Ananya Sharma" : name,
      createdAt: `2026-12-0${7 + i}T00:00:00.000Z`,
    }));
    seed.activeAccountId = "acc-3";
    seed.defaultAccountId = "acc-1";
    seed.workingAsAll = true;
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    const base = agentUpFetch();
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.endsWith("/agent/bitbrowser") && init?.method !== "POST") {
        return jsonResponse({
          detail: "The agent took too long to answer — it may still be working. Check Agents before retrying.",
        }, 503);
      }
      if (path.endsWith("/agent/agents")) return jsonResponse({
        multiAgent: true, backend: "bitbrowser",
        agents: ["acc-1", "acc-2"].map((accountId, i) => ({
          accountId, facebookName: "", profileId: `p${i}`, port: 8001 + i,
          role: i ? "sidecar" : "hub", status: "running",
          activity: { state: "idle", detail: "", watching: true },
          browser: "alive", sendsToday: 0, lastError: null,
          startedAt: null, logFile: "", stableMode: null,
        })),
      });
      if (path.includes("/agent/activity")) return jsonResponse({
        state: "idle", detail: "", watching: true,
        watchingAccounts: ["acc-1", "acc-2"], agentsOnline: 2, agentsTotal: 2,
      });
      return (base as unknown as (u: string, i?: RequestInit) => Promise<Response>)(url, init);
    }));
    await renderAt("/agent-control");
    expect(await screen.findByLabelText(/BitBrowser profile id for BT3/)).toBeInTheDocument();
    expect(screen.queryByText("BitBrowser settings unavailable")).toBeNull();
    expect(await screen.findByText(/Settings are still loading/)).toBeInTheDocument();
  });
});
