import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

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
        name: "BT 1",
        facebookName: "Jerrell Corkery",
        status: "active",
        createdAt: "2026-11-12T00:00:00.000Z",
        facebookCreatedAt: "2020-01-01",
      },
      {
        id: "acc-2",
        name: "BT 2",
        facebookName: "BT2",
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
        sourceText: "hi",
        sourceUrl: "",
        shortlistNote: "",
        status: "active",
        createdAt: "2026-11-13T02:19:00.000Z",
      },
      {
        id: "thread-2",
        accountId: "acc-1",
        profileUrl: "https://www.facebook.com/bob",
        profileName: "Bob",
        sourceType: "comment",
        sourceText: "hi",
        sourceUrl: "",
        shortlistNote: "",
        status: "not-started",
        createdAt: "2026-11-13T02:20:00.000Z",
      },
      {
        id: "thread-3",
        accountId: "acc-2",
        profileUrl: "https://www.facebook.com/carol",
        profileName: "Carol",
        sourceType: "comment",
        sourceText: "hi",
        sourceUrl: "",
        shortlistNote: "",
        status: "active",
        createdAt: "2026-11-13T02:21:00.000Z",
      },
    ],
    chatMessages: [],
    settings: { ...createDefaultSettings(), geminiApiKey: "test-key" },
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
  };
}

describe("Dashboard Inbox count", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("shows the same Inbox count as the sidebar, not the agent's raw row count", async () => {
    // Live fault: Dashboard Inbox showed 7 while the Inbox
    // sidebar/list showed 4 (agent rows held duplicates/ghosts).
    // The card reads the same visible chats as the sidebar.
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        if (String(url).includes("/dashboard/stats")) {
          return new Response(
            JSON.stringify({
              sources: 0, posts: 0, comments: 0, people: 0, analysed: 0, matches: 0,
              inInbox: 7, activeChats: 7, chatting: 0, replied: 0, repliesReceived: 0,
              messagesSent: 0, completed: 0, today: { newPeople: 0, messagesSent: 0, repliesReceived: 0 },
              recent: [], recentTotal: 0, perAccount: [],
            }),
            { status: 200, headers: { "Content-Type": "application/json" } },
          );
        }
        return new Response(JSON.stringify({}), {
          status: 404,
          headers: { "Content-Type": "application/json" },
        });
      }),
    );
    const router = createRouter({
      routeTree,
      context: { queryClient: new QueryClient() },
      history: createMemoryHistory({ initialEntries: ["/"] }),
    });
    await router.load();
    render(<RouterProvider router={router} />);
    // 2 visible chats for the active account (acc-1), not the
    // agent's 7 — and the sidebar badge agrees.
    await waitFor(() => {
      const cards = document.querySelectorAll("a[href='/inbox']");
      const inboxCard = Array.from(cards).find((c) => c.textContent?.includes("In Inbox"));
      expect(inboxCard?.textContent).toContain("2");
    });
    const cards = document.querySelectorAll("a[href='/inbox']");
    const inboxCard = Array.from(cards).find((c) => c.textContent?.includes("In Inbox"));
    expect(inboxCard?.textContent).not.toContain("7");
    const inboxLink = document.querySelector('a[href="/inbox"]');
    expect(inboxLink?.closest("li")?.textContent).toContain("2");
  });
});
