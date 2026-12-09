import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { act, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { deleteAccount, deleteAccountCounts } from "@/lib/leadhunter-service";
import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";
const NOW = "2026-12-08T10:00:00.000Z";

function seedState(): AppState {
  const base = createSeedState();
  const account = (id: string, name: string) => ({
    id,
    name,
    facebookName: name,
    status: "active" as const,
    createdAt: "2026-11-12T00:00:00.000Z",
    facebookCreatedAt: "2020-01-01",
  });
  return {
    ...base,
    accounts: [account("acc-1", "Master"), account("acc-2", "Second")],
    sources: [
      {
        id: "src-1", name: "Group", type: "group", url: "https://facebook.com/groups/1",
        memberCount: 10, status: "joined", joinedByAccountId: "acc-1", lastScrapedAt: null,
      },
      {
        id: "src-2", name: "Other", type: "group", url: "https://facebook.com/groups/2",
        memberCount: 10, status: "joined", joinedByAccountId: "acc-2", lastScrapedAt: null,
      },
    ],
    posts: [
      {
        id: "post-1", sourceId: "src-1", accountId: "acc-2",
        postUrl: "https://facebook.com/groups/1/posts/1",
        author: { name: "A", url: "" }, text: "hi", comments: [],
        collectedAt: NOW, lastSyncedAt: null,
      },
      {
        id: "post-2", sourceId: "src-2", accountId: "acc-2",
        postUrl: "https://facebook.com/groups/2/posts/1",
        author: { name: "B", url: "" }, text: "hi", comments: [],
        collectedAt: NOW, lastSyncedAt: null,
      },
    ],
    leads: [
      {
        id: "lead-1", name: "Lead One", profileUrl: "https://facebook.com/one",
        priority: "other", reason: "", quotedComment: "", sourcePostId: "post-1",
        accountId: "acc-2", status: "new",
      },
      {
        id: "lead-2", name: "Lead Two", profileUrl: "https://facebook.com/two",
        priority: "other", reason: "", quotedComment: "", sourcePostId: "post-2",
        accountId: "acc-2", status: "new",
      },
    ],
    activity: [
      { id: "a1", type: "account-created", accountId: "acc-1", message: "Created", at: NOW },
      { id: "a2", type: "account-created", accountId: "acc-2", message: "Created", at: NOW },
    ],
    threads: [
      {
        id: "th-1", accountId: "acc-1", profileUrl: "https://facebook.com/one",
        profileName: "One", sourceType: "comment", sourceText: "", sourceUrl: "",
        shortlistNote: "", status: "active", createdAt: NOW,
      },
    ],
    chatMessages: [
      {
        id: "m1", threadId: "th-1", role: "agent", text: "hi",
        createdAt: NOW, delivery: "sent",
      },
    ],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-2",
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

function baseFetch(extra: (url: string, init?: RequestInit) => Response | null) {
  return vi.fn(async (url: string, init?: RequestInit) => {
    const hit = extra(String(url), init);
    if (hit) return hit;
    if (String(url).includes("/health")) {
      return jsonResponse({ chat: { watching: false, threads: 0 } });
    }
    if (String(url).includes("/chat/threads")) {
      return jsonResponse({ watching: false, threads: [] });
    }
    return jsonResponse({}, 404);
  });
}

describe("deleteAccount (service)", () => {
  it("cascades sources/posts/leads/chats/activity and reassigns active", () => {
    const state = seedState();
    expect(deleteAccountCounts(state, "acc-1")).toEqual({
      sources: 1, posts: 1, leads: 1, chats: 1,
    });
    const r = deleteAccount(state, "acc-1", NOW);
    expect(r.ok).toBe(true);
    if (!r.ok) return;
    expect(r.value.accounts.map((a) => a.id)).toEqual(["acc-2"]);
    expect(r.value.sources.map((s) => s.id)).toEqual(["src-2"]);
    expect(r.value.posts.map((p) => p.id)).toEqual(["post-2"]);
    expect(r.value.leads.map((l) => l.id)).toEqual(["lead-2"]);
    expect(r.value.threads).toEqual([]);
    expect(r.value.chatMessages).toEqual([]);
    // Active was deleted -> default (acc-2) takes over; prior
    // activity of acc-1 is gone, a tombstone remains.
    expect(r.value.activeAccountId).toBe("acc-2");
    expect(r.value.defaultAccountId).toBe("acc-2");
    expect(r.value.activity[0]?.type).toBe("account-deleted");
    expect(r.value.activity.some((a) => a.id === "a1")).toBe(false);
  });

  it("deleting the default moves it to the first remaining", () => {
    const r = deleteAccount(seedState(), "acc-2", NOW);
    expect(r.ok).toBe(true);
    if (!r.ok) return;
    expect(r.value.defaultAccountId).toBe("acc-1");
    expect(r.value.activeAccountId).toBe("acc-1");
  });

  it("deleting the last account clears active/default", () => {
    const state = seedState();
    state.accounts = state.accounts.slice(0, 1);
    state.activeAccountId = "acc-1";
    state.defaultAccountId = "acc-1";
    const r = deleteAccount(state, "acc-1", NOW);
    expect(r.ok).toBe(true);
    if (!r.ok) return;
    expect(r.value.accounts).toEqual([]);
    expect(r.value.activeAccountId).toBe("");
    expect(r.value.defaultAccountId).toBe("");
  });

  it("rejects an unknown account", () => {
    expect(deleteAccount(seedState(), "nope", NOW).ok).toBe(false);
  });
});

describe("Accounts page — delete", () => {
  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("confirm dialog shows counts and the not-deleted wording, then deletes", async () => {
    const fetchMock = baseFetch((url) =>
      url.endsWith("/agent/accounts/acc-1/delete")
        ? jsonResponse({ ok: true, accountId: "acc-1" })
        : null,
    );
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/accounts");
    fireEvent.click(await screen.findByRole("button", { name: "Delete Master" }));
    expect(await screen.findByText("Delete Master?")).toBeInTheDocument();
    expect(
      screen.getByText(/removes 1 sources, 1 posts, 1 leads and 1 chats/),
    ).toBeInTheDocument();
    expect(
      screen.getByText(/Facebook account itself and its BitBrowser profile are NOT deleted/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete account" }));
    await waitFor(() => {
      expect(screen.queryByRole("button", { name: "Delete Master" })).not.toBeInTheDocument();
    });
    expect(screen.getByRole("button", { name: "Delete Second" })).toBeInTheDocument();
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "{}") as AppState;
    expect(saved.accounts.map((a) => a.id)).toEqual(["acc-2"]);
    expect(saved.activeAccountId).toBe("acc-2");
  });

  it("agent failure keeps the account locally", async () => {
    const fetchMock = baseFetch((url) =>
      url.endsWith("/agent/accounts/acc-1/delete")
        ? jsonResponse({ detail: "A sourcing job is running. Stop it first." }, 409)
        : null,
    );
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/accounts");
    fireEvent.click(await screen.findByRole("button", { name: "Delete Master" }));
    fireEvent.click(await screen.findByRole("button", { name: "Delete account" }));
    await waitFor(() => {
      expect(
        fetchMock.mock.calls.some(([url]) =>
          String(url).endsWith("/agent/accounts/acc-1/delete")),
      ).toBe(true);
    });
    // Still there (dialog stays open for a retry, row remains).
    expect(screen.getByRole("button", { name: "Delete Master", hidden: true })).toBeInTheDocument();
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "{}") as AppState;
    expect(saved.accounts).toHaveLength(2);
  });
});

const stableView = (over: Record<string, unknown> = {}) => ({
  accountId: "acc-1",
  enabled: true,
  topic: "gardening",
  state: "scheduled",
  nextPostAt: "2026-12-08T12:00:00+00:00",
  nextStoryAt: "2026-12-08T16:00:00+00:00",
  nextDueAt: "2026-12-08T12:00:00+00:00",
  pausedUntil: null,
  lastError: "",
  lastPostAt: "2026-12-07T12:00:00+00:00",
  lastStoryAt: null,
  fails: 0,
  ...over,
});

const agentsView = (topic = "gardening") => ({
  multiAgent: false,
  backend: "chromium",
  agents: [
    {
      accountId: "",
      facebookName: "",
      profileId: "",
      port: 8001,
      role: "hub",
      status: "running",
      activity: { state: "idle", detail: "", watching: false },
      browser: "alive",
      sendsToday: 0,
      lastError: null,
      startedAt: "2026-12-08T03:00:00.000Z",
      logFile: "",
      stableMode: null,
    },
  ],
  _topic: topic,
});

describe("Agents page — stable mode", () => {
  beforeEach(() => {
    window.localStorage.clear();
    const state = seedState();
    state.defaultAccountId = "acc-1";
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  });
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
    vi.useRealTimers();
  });

  it("empty hub entry falls back to the default account and saves", async () => {
    const fetchMock = baseFetch((url, init) => {
      if (url.endsWith("/agent/agents")) return jsonResponse(agentsView());
      if (url.includes("/agent/stable-mode") && (init?.method ?? "GET") === "GET") {
        return jsonResponse(stableView());
      }
      if (url.endsWith("/agent/stable-mode") && init?.method === "POST") {
        const body = JSON.parse(String(init.body)) as Record<string, unknown>;
        return jsonResponse(stableView({ topic: body["topic"], enabled: body["enabled"] }));
      }
      return null;
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agents");
    const topic = await screen.findByLabelText(/Stable mode topic for Master/);
    await waitFor(() => expect((topic as HTMLInputElement).value).toBe("gardening"));
    expect(screen.getByText(/Next due/)).toBeInTheDocument();
    expect(screen.getByText(/Last post/)).toBeInTheDocument();
    fireEvent.change(topic, { target: { value: "stock market learning" } });
    fireEvent.click(screen.getByRole("button", { name: "Save" }));
    await waitFor(() => {
      const post = fetchMock.mock.calls.find(
        ([url, init]) =>
          String(url).endsWith("/agent/stable-mode") &&
          (init as RequestInit | undefined)?.method === "POST",
      );
      expect(post).toBeDefined();
      const body = JSON.parse(String((post![1] as RequestInit).body)) as Record<string, unknown>;
      expect(body).toEqual({
        accountId: "acc-1",
        enabled: true,
        topic: "stock market learning",
        nextPostAt: "",
        nextStoryAt: "",
      });
    });
  });

  it("the 10s poll does not clobber a dirty topic", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    let agentsCalls = 0;
    let stableCalls = 0;
    const fetchMock = baseFetch((url, init) => {
      if (url.endsWith("/agent/agents")) {
        agentsCalls += 1;
        return jsonResponse(agentsView());
      }
      if (url.includes("/agent/stable-mode") && (init?.method ?? "GET") === "GET") {
        stableCalls += 1;
        return jsonResponse(
          stableView({ topic: stableCalls > 1 ? "server topic" : "gardening" }),
        );
      }
      return null;
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/agents");
    const topic = await screen.findByLabelText(/Stable mode topic for Master/);
    await waitFor(() => expect((topic as HTMLInputElement).value).toBe("gardening"));
    fireEvent.change(topic, { target: { value: "my typed topic" } });
    await act(async () => {
      vi.advanceTimersByTime(11000);
    });
    await waitFor(() => expect(agentsCalls).toBeGreaterThan(1));
    expect((topic as HTMLInputElement).value).toBe("my typed topic");
  });
});
