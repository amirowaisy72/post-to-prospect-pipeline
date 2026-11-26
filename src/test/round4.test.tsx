import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { toLead } from "@/components/analysis-bits";
import type { AnalysisMatch } from "@/lib/analysis-client";
import { translateAgentText } from "@/lib/i18n-agent";
import { applyCommentLinks, hasCommentId, mergeLiveThreads, missingCommentLinks } from "@/lib/leadhunter-service";
import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";
const POST = "https://www.facebook.com/groups/9/posts/5000/";
const LINK = `${POST}?comment_id=71`;

const lead = (o: Partial<Lead> = {}): Lead => ({
  id: "lead-1", name: "Person One", profileUrl: "https://www.facebook.com/groups/9/user/100000000111/", priority: "other",
  reason: "r", quotedComment: "I need a tool", sourcePostId: "agent:p1", sourcePostUrl: POST, accountId: "acc-1", status: "new",
  quoteWhere: "comment", ...o,
});

function seed(): AppState {
  return {
    ...createSeedState(),
    accounts: [{ id: "acc-1", name: "Master", facebookName: "Amir", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" }],
    leads: [lead()],
    threads: [
      {
        id: "t1", accountId: "acc-1", profileUrl: lead().profileUrl, profileName: "Person One", sourceType: "comment",
        sourceText: "I need a tool", sourceUrl: POST, shortlistNote: "", status: "active", channel: "messenger", createdAt: "2026-11-12T00:00:00.000Z",
      },
    ],
    chatMessages: [
      { id: "a1", threadId: "t1", role: "agent", text: "Hi Person", createdAt: "2026-11-12T00:00:00.000Z", delivery: "sent" },
      { id: "bogus", threadId: "t1", role: "candidate", text: "Usman Hasan", createdAt: "2026-11-13T00:00:00.000Z", delivery: "received" },
    ],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
  };
}

describe("bogus replies are removed from the app too", () => {
  it("drops the ids the agent deleted, so the list preview is right again", () => {
    const next = mergeLiveThreads(seed(), [{ threadId: "t1", status: "active", messages: [], removedMessageIds: ["bogus"] }]);
    expect(next.chatMessages.map((m) => m.id)).toEqual(["a1"]);
  });
  it("never adds UI strings as replies", () => {
    const next = mergeLiveThreads(seed(), [
      { threadId: "t1", status: "active", messages: [{ id: "u", role: "candidate", text: "Your contacts", delivery: "received" }] },
    ]);
    expect(next.chatMessages.some((m) => m.id === "u")).toBe(false);
  });
});

describe("exact comment links in leads, chats and analysis", () => {
  it("asks for leads / chats that only know the post link, not for post matches", () => {
    expect(missingCommentLinks(seed()).map((q) => q.key)).toEqual(["lead:lead-1", "thread:t1"]);
    const done = { ...seed(), leads: [lead({ quoteWhere: "post" })], threads: [] };
    expect(missingCommentLinks(done)).toEqual([]);
  });
  it("stores the found link on the lead and its chat", () => {
    const next = applyCommentLinks(seed(), [{ key: "lead:lead-1", commentUrl: LINK, commentId: "71" }]);
    expect(next.leads[0]).toMatchObject({ commentUrl: LINK, commentId: "71" });
    expect(next.threads[0]!.commentUrl).toBe(LINK);
    expect(hasCommentId(next.threads[0]!.commentUrl)).toBe(true);
  });
  it("a new lead keeps the match's comment link and id", () => {
    const m = {
      personKey: "k", name: "Person One", profileUrl: "u", score: 90, bonus: 0, combined: 90, role: "commenter", reason: "r", quote: "q",
      where: "comment", postId: "p1", postUrl: POST, postTitle: "t", commentUrl: LINK, commentId: "71", lastActiveAt: null, activityCount: 1,
    } as AnalysisMatch;
    expect(toLead(m, "acc-1")).toMatchObject({ commentUrl: LINK, commentId: "71", sourcePostUrl: POST });
  });
});

describe("agent texts", () => {
  it("translates the counter and the not-verified line", () => {
    expect(translateAgentText("Sent message confirmed in Messenger (tried 3 times)", "zh")).toContain("3");
    expect(translateAgentText("Sent (not verified yet) - it is checked again later and never sent twice", "zh")).toContain("尚未核实");
  });
});

describe("Chatting is stopped", () => {
  const calls: string[] = [];
  let stopped = true;
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  let acceptedWatches = 0;
  beforeEach(() => {
    calls.length = 0;
    stopped = true;
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed()));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const u = String(url);
        calls.push(u);
        if (u.endsWith("/chat/resume")) {
          stopped = false;
          return json({ stopped: false });
        }
        if (u.endsWith("/chat/watch")) {
          if (stopped) return json({ detail: "Chatting is stopped. Press Resume chatting first.", stopped: true }, 409);
          acceptedWatches += 1;
          return json({ watching: true, threads: 1 });
        }
        if (u.endsWith("/health")) return json({ chat: { watching: false, threads: 0 } });
        if (u.includes("/chat/threads")) return json({ threads: [], watching: false, stopped });
        if (u.includes("/comment/links")) return json({ links: [{ key: "lead:lead-1", commentUrl: LINK, commentId: "71" }] });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("shows the banner while stopped without an error, and Resume works", async () => {
    const router = createRouter({ routeTree, context: { queryClient: new QueryClient() }, history: createMemoryHistory({ initialEntries: ["/inbox"] }) });
    await router.load();
    render(<RouterProvider router={router} />);
    expect(await screen.findByText("Chatting is stopped", {}, { timeout: 5000 })).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 100));
    expect(screen.queryByText(/Chat watcher failed/)).toBeNull();
    expect(acceptedWatches).toBe(0);
    fireEvent.click(screen.getByRole("button", { name: "Resume chatting" }));
    await waitFor(() => expect(screen.queryByText("Chatting is stopped")).toBeNull());
    expect(calls.some((u) => u.endsWith("/chat/resume"))).toBe(true);
    await waitFor(() => expect(acceptedWatches).toBeGreaterThan(0));
    // the exact comment link was fetched and saved on the lead and the chat
    await waitFor(() => {
      const st = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
      expect(st.leads[0]!.commentUrl).toBe(LINK);
      expect(st.threads[0]!.commentUrl).toBe(LINK);
    });
  });
});
