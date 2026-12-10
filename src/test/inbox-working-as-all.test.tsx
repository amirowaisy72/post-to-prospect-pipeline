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
      thread("t-bt1", "acc-1", "Recent Rita", "2026-12-01T00:00:00.000Z"),
      // BT2 needs the owner's review (oldest activity).
      thread("t-bt2", "acc-2", "Held Hina", "2026-11-20T00:00:00.000Z", { hold: "Needs your review" }),
      // BT3 replied and is waiting for an answer (older than Rita's activity).
      thread("t-bt3", "acc-3", "Replying Raj", "2026-11-25T00:00:00.000Z"),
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
  beforeEach(() => {
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        const u = String(url);
        if (u.includes("/health")) return json({ chat: { watching: true, threads: 3 } });
        if (u.includes("/chat/threads")) return json({ watching: true, threads: [] });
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
