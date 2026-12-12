import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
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

function seed(workingAsAll: boolean): AppState {
  return {
    ...createSeedState(),
    accounts: [
      { id: "acc-1", name: "BT 1", facebookName: "Jerrell Corkery", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
      { id: "acc-2", name: "BT 2", facebookName: "BT2", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
      { id: "acc-3", name: "BT 3", facebookName: "Ananya Sharma", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
    ],
    leads: [],
    threads: [
      // BT1 has the newest activity of all, but nothing needs the owner.
      thread("t-bt1", "acc-1", "Recent Rita", "2026-12-01T00:00:00.000Z", { status: "not-started" }),
      // BT2 needs the owner's review (oldest activity).
      thread("t-bt2", "acc-2", "Held Hina", "2026-11-20T00:00:00.000Z", { hold: "Needs your review", channel: "comment" }),
      // BT3 replied and is waiting for an answer (older than Rita's activity).
      thread("t-bt3", "acc-3", "Replying Raj", "2026-11-25T00:00:00.000Z", { channel: "comment" }),
    ],
    chatMessages: [
      { id: "m1", threadId: "t-bt1", role: "agent", text: "hello rita", createdAt: "2026-12-10T00:00:00.000Z", delivery: "sent" },
      { id: "m2", threadId: "t-bt2", role: "agent", text: "hello hina", createdAt: "2026-11-20T00:00:00.000Z", delivery: "sent" },
      { id: "m3", threadId: "t-bt3", role: "candidate", text: "yes tell me more", createdAt: "2026-12-01T00:00:00.000Z", delivery: "in-app" },
    ],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
    workingAsAll,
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

const pos = (n: string) =>
  Array.from(document.querySelectorAll("li")).findIndex((li) => li.textContent?.includes(n));

describe("Inbox Working as all", () => {
  const registrations: { accountId: string; items: { threadId: string }[] }[] = [];
  beforeEach(() => {
    registrations.length = 0;
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/chat/inbox-clients")) {
          registrations.push(JSON.parse(String(init?.body)));
          return json({ registered: 1 });
        }
        if (u.includes("/health")) return json({ chat: { watching: true, threads: 3 } });
        if (u.includes("/chat/threads")) return json({ watching: true, threads: [
          { threadId: "t-bt1", accountId: "acc-1", profileUrl: "https://www.facebook.com/t-bt1", profileName: "Recent Rita", status: "active", channel: "comment", friend: "sent", friendStatus: "sent", friendDetail: "Friend request sent", comment: { state: "posted", draft: "", postedText: "nice post", review: false, commentUrl: "", postUrl: "", lastError: "", commentedAt: "2026-12-01T00:00:00.000Z" }, messages: [] },
          { threadId: "t-bt2", accountId: "acc-2", profileUrl: "https://www.facebook.com/t-bt2", profileName: "Held Hina", status: "active", channel: "comment", friend: "", friendStatus: "queued", friendDetail: "Friend request: queued", comment: { state: "failed", draft: "", postedText: "", review: false, commentUrl: "", postUrl: "", lastError: "nope", commentedAt: null }, messages: [] },
          { threadId: "t-bt3", accountId: "acc-3", profileUrl: "https://www.facebook.com/t-bt3", profileName: "Replying Raj", status: "active", channel: "comment", friend: "", friendStatus: "queued", friendDetail: "Friend request: queued", comment: { state: "queued", draft: "", postedText: "", review: false, commentUrl: "", postUrl: "", lastError: "", commentedAt: null }, messages: [] },
        ] });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("shows every account's chats combined, labelled, with chats needing you on top", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true)));
    await renderInbox();
    await screen.findByText("Replying Raj");
    expect(screen.getByText("Recent Rita")).toBeInTheDocument();
    expect(screen.getByText("Held Hina")).toBeInTheDocument();
    // account labels so combined chats stay identifiable
    expect(screen.getByText(/BT 1 · Jerrell Corkery/)).toBeInTheDocument();
    expect(screen.getByText(/BT 2 · BT2/)).toBeInTheDocument();
    expect(screen.getByText(/BT 3 · Ananya Sharma/)).toBeInTheDocument();
    // Needs-review first, then the chat waiting for a reply, then plain recent activity
    await waitFor(() => expect(pos("Held Hina")).toBeLessThan(pos("Replying Raj")));
    expect(pos("Replying Raj")).toBeLessThan(pos("Recent Rita"));
    // Sidebar badge and the inside "All" count are the same actual
    // total (3), even though only 2 chats are active.
    expect(screen.getByRole("tab", { name: /All · 3/ })).toBeInTheDocument();
    const inboxLink = document.querySelector('a[href="/inbox"]');
    expect(inboxLink?.closest("li")?.textContent).toContain("3");
  });

  it("registers every account's Inbox clients for auto friend request and shows short status, no manual button", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true)));
    await renderInbox();
    await screen.findByText("Replying Raj");
    await waitFor(() => expect(registrations.some((r) => r.accountId === "acc-3" && r.items.some((i) => i.threadId === "t-bt3"))).toBe(true));
    expect(registrations.some((r) => r.accountId === "acc-1")).toBe(true);
    expect(registrations.some((r) => r.accountId === "acc-2")).toBe(true);
    // Friend status is visible at the top of the chat list row, before opening.
    expect((await screen.findAllByText(/Friend: queued/i)).length).toBeGreaterThan(0);
    expect(screen.getByText(/Friend: sent/i)).toBeInTheDocument();
    fireEvent.click(screen.getByText("Replying Raj"));
    expect((await screen.findAllByText(/Friend: queued/i)).length).toBeGreaterThan(1);
    expect(screen.queryByRole("button", { name: /Send Friend Request/ })).not.toBeInTheDocument();
  });

  it("comment approach shows clear queued/sent/failed status in list and chat", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true)));
    await renderInbox();
    await screen.findByText("Replying Raj");
    expect(await screen.findByText("Comment: queued")).toBeInTheDocument();
    expect(screen.getByText("Comment: sent")).toBeInTheDocument();
    expect(screen.getByText("Comment: failed")).toBeInTheDocument();
    // The comment status is shown once: the plain "Comment" channel
    // badge must not sit next to "Comment: sent" (Atharv Tiwari).
    expect(screen.queryByText(/^Comment$/)).toBeNull();
    fireEvent.click(screen.getByText("Replying Raj"));
    expect((await screen.findAllByText(/Comment: queued/i)).length).toBeGreaterThan(1);
  });

  it("sidebar tab order is Dashboard, Accounts, All accounts, Data Sourcing, AI Analysis, Leads, Inbox, Agent Control, Agents", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(true)));
    await renderInbox();
    await screen.findByText("Replying Raj");
    const urls = ["/", "/accounts", "/all-accounts", "/data-sourcing", "/analysis", "/leads", "/inbox", "/agent-control", "/agents"];
    const hrefs = Array.from(document.querySelectorAll("a[href]"))
      .map((a) => a.getAttribute("href"))
      .filter((h) => h && urls.includes(h));
    expect([...new Set(hrefs)]).toEqual(urls);
  });

  it("individual account shows only its own chats", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed(false)));
    await renderInbox();
    await screen.findByText("Recent Rita");
    expect(screen.queryByText("Replying Raj")).not.toBeInTheDocument();
    expect(screen.queryByText("Held Hina")).not.toBeInTheDocument();
  });
});
