import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, ChatThread } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";

const thread = (over: Partial<ChatThread> = {}): ChatThread => ({
  id: "t-dup",
  accountId: "acc-2",
  profileUrl: "https://www.facebook.com/sana.mirza",
  profileName: "Sana Mirza",
  sourceType: "comment",
  sourceText: "I want to learn stock market",
  sourceUrl: "https://www.facebook.com/groups/1/posts/5/",
  shortlistNote: "",
  status: "not-started",
  createdAt: "2026-12-11T00:00:00.000Z",
  hold: "Account acc-1 already tried this person — Friend request sent · comment contact started, not delivered yet",
  duplicateReview: {
    duplicateOf: "t-bt1",
    accountId: "acc-1",
    profileName: "Sana Mirza",
    stage: "contacting",
    friendStatus: "sent",
    strategy: "comment",
    contactState: "started",
    pointReached:
      "Account acc-1 already tried this person — Friend request sent · comment contact started, not delivered yet",
  },
  ...over,
});

function seed(): AppState {
  return {
    ...createSeedState(),
    accounts: [
      { id: "acc-1", name: "BT 1", facebookName: "Jerrell Corkery", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
      { id: "acc-2", name: "BT 2", facebookName: "BT2", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
    ],
    leads: [],
    threads: [thread()],
    chatMessages: [],
    settings: createDefaultSettings(),
    activeAccountId: "acc-2",
    defaultAccountId: "acc-1",
    workingAsAll: true,
  };
}

const json = (body: unknown) =>
  new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });

async function renderInbox() {
  const router = createRouter({
    routeTree,
    context: { queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: ["/inbox"] }),
  });
  await router.load();
  return render(<RouterProvider router={router} />);
}

describe("Inbox duplicate review", () => {
  const reviewCalls: { threadId: string; decision: string }[] = [];
  beforeEach(() => {
    reviewCalls.length = 0;
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/chat/duplicate-review")) {
          reviewCalls.push(JSON.parse(String(init?.body)));
          return json({ ok: true });
        }
        if (u.includes("/health")) return json({ chat: { watching: true, threads: 1 } });
        if (u.includes("/chat/threads")) return json({ watching: true, threads: [
          { threadId: "t-dup", accountId: "acc-2", profileUrl: "https://www.facebook.com/sana.mirza", profileName: "Sana Mirza", status: "not-started", channel: "comment", friend: "", friendStatus: "", friendDetail: "", comment: null, messages: [] },
        ] });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        if (u.includes("/agent/agents")) return json({ backend: "chromium", agents: [] });
        if (u.includes("/chat/watch")) return json({ watching: true, threads: 0 });
        if (u.includes("/chat/inbox-clients")) return json({ registered: 0 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("shows who already tried and how far it got, with a Continue button that resolves it", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed()));
    await renderInbox();
    await screen.findByText("Sana Mirza");
    fireEvent.click(screen.getByText("Sana Mirza"));
    expect(await screen.findByText("Already tried by another account")).toBeInTheDocument();
    // The point reached shows in the review panel (and the hold line above it).
    expect(screen.getAllByText(/Account acc-1 already tried this person/).length).toBeGreaterThan(0);
    expect(screen.getAllByText(/Friend request sent/).length).toBeGreaterThan(0);
    const cont = screen.getByRole("button", { name: /Continue with this account/ });
    expect(screen.getByRole("button", { name: /Keep the other account/ })).toBeInTheDocument();
    fireEvent.click(cont);
    await waitFor(() => expect(reviewCalls).toEqual([{ threadId: "t-dup", decision: "continue" }]));
    await waitFor(() =>
      expect(screen.queryByText("Already tried by another account")).not.toBeInTheDocument(),
    );
  });
});
