import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, ChatThread } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";

const thread = (id: string, accountId: string, name: string, createdAt: string, over: Partial<ChatThread> = {}): ChatThread => ({
  id,
  accountId,
  profileUrl: `https://www.facebook.com/${id}`,
  profileName: name,
  sourceType: "comment",
  sourceText: "I want to learn stock market",
  sourceUrl: "https://www.facebook.com/groups/1/posts/5/",
  shortlistNote: "",
  status: "active",
  channel: "messenger",
  createdAt,
  ...over,
});

// Master is known but no longer served by any agent: its Nov 14 chats
// (Olivia Martin, Zainab Ansari) must be hidden everywhere — never
// deleted, only hidden.
function seed(workingAsAll: boolean, withMasterThreads: boolean): AppState {
  return {
    ...createSeedState(),
    accounts: [
      { id: "acc-1", name: "BT 1", facebookName: "Jerrell Corkery", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
      { id: "acc-master", name: "Master", facebookName: "Master", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
    ],
    staleAccountIds: ["acc-master"],
    leads: [],
    threads: withMasterThreads
      ? [
          thread("t-bt1", "acc-1", "Recent Rita", "2026-12-01T00:00:00.000Z", { status: "not-started" }),
          thread("t-olivia", "acc-master", "Olivia Martin", "2026-11-14T00:00:00.000Z"),
          thread("t-zainab", "acc-master", "Zainab Ansari", "2026-11-14T00:00:00.000Z"),
        ]
      : [thread("t-bt1", "acc-1", "Recent Rita", "2026-12-01T00:00:00.000Z", { status: "not-started" })],
    chatMessages: [],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
    workingAsAll,
  };
}

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

const liveThread = (threadId: string, accountId: string, name: string) => ({
  threadId, accountId, profileUrl: `https://www.facebook.com/${threadId}`, profileName: name,
  status: "active", channel: "messenger", friend: "sent", friendStatus: "sent",
  friendDetail: "Friend request sent",
  comment: { state: "posted", draft: "", postedText: "", review: false, commentUrl: "", postUrl: "", lastError: "", commentedAt: null },
  messages: [],
});

async function renderAt(path: string) {
  const router = createRouter({
    routeTree,
    context: { queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: [path] }),
  });
  await router.load();
  return render(<RouterProvider router={router} />);
}

const storedThreads = (): ChatThread[] =>
  (JSON.parse(window.localStorage.getItem(STORAGE_KEY) ?? "{}") as AppState).threads ?? [];

describe("Stale Master inbox", () => {
  const fetchedUrls: string[] = [];
  beforeEach(() => {
    fetchedUrls.length = 0;
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        fetchedUrls.push(u);
        if (u.includes("/health")) return json({ chat: { watching: true, threads: 3 } });
        if (u.includes("/chat/threads")) return json({ watching: true, threads: [
          liveThread("t-bt1", "acc-1", "Recent Rita"),
          // The agent still reports Master's chats: the app must not let them back in.
          liveThread("t-olivia", "acc-master", "Olivia Martin"),
        ] });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        if (u.includes("/chat/watch")) return json({ watching: true, threads: 0 });
        if (u.includes("/chat/inbox-clients")) return json({ registered: 0 });
        if (u.includes("/comment/eligibility")) return json({ items: [] });
        if (u.includes("/dashboard/stats")) return json({
          sources: 0, posts: 0, comments: 0, people: 0, analysed: 0, matches: 0,
          inInbox: 0, activeChats: 0, chatting: 0, replied: 0, repliesReceived: 0,
          messagesSent: 0, completed: 0,
          today: { newPeople: 0, messagesSent: 0, repliesReceived: 0 },
          recent: [], perAccount: [],
        });
        if (u.includes("/agent/agents")) return json({ backend: "bitbrowser", agents: [] });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("hides Master's Nov 14 chats in Inbox Working-as-all, badge and count — but keeps the data", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true, true)));
    await renderAt("/inbox");
    await screen.findByText("Recent Rita");
    expect(screen.queryByText("Olivia Martin")).not.toBeInTheDocument();
    expect(screen.queryByText("Zainab Ansari")).not.toBeInTheDocument();
    // The inside "All" count and the sidebar badge count only visible chats.
    expect(screen.getByRole("tab", { name: /All · 1/ })).toBeInTheDocument();
    const inboxLink = document.querySelector('a[href="/inbox"]');
    expect(inboxLink?.closest("li")?.textContent).toContain("1");
    expect(inboxLink?.closest("li")?.textContent).not.toContain("3");
    // Nothing was deleted: the Master rows are still stored.
    const stored = storedThreads();
    expect(stored.map((t) => t.id)).toEqual(expect.arrayContaining(["t-olivia", "t-zainab"]));
  });

  it("live refresh does not re-merge a stale account's chats into state", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true, false)));
    await renderAt("/inbox");
    await screen.findByText("Recent Rita");
    expect(screen.queryByText("Olivia Martin")).not.toBeInTheDocument();
    await waitFor(() => {
      expect(fetchedUrls.some((u) => u.includes("/chat/threads"))).toBe(true);
    });
    // The live refresh never even asks for the stale account's chats.
    expect(fetchedUrls.filter((u) => u.includes("/chat/threads")).every((u) => !u.includes("acc-master"))).toBe(true);
    expect(storedThreads().map((t) => t.id)).not.toContain("t-olivia");
    expect(storedThreads().map((t) => t.id)).toContain("t-bt1");
  });

  it("Dashboard inbox count and per-account rows exclude the stale account", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true, true)));
    await renderAt("/");
    await waitFor(() => expect(screen.getAllByText("In Inbox").length).toBeGreaterThan(0));
    // The "In Inbox" card (a link to /inbox) shows only visible chats.
    const card = screen
      .getAllByText("In Inbox")
      .map((el) => el.closest('a[href="/inbox"]'))
      .find(Boolean);
    expect(card?.textContent).toContain("1");
    expect(card?.textContent).not.toContain("3");
    expect(screen.queryByText("Master")).not.toBeInTheDocument();
  });
});
