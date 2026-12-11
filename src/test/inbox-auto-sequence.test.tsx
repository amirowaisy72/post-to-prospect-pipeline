import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState } from "@/lib/types";

// Same harness as inbox-retry.test.tsx: the root route's shell renders
// a literal <html> element, which jsdom cannot render inside the test
// container.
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
        name: "Master",
        facebookName: "Amir Owaisy",
        status: "active",
        createdAt: "2026-11-12T00:00:00.000Z",
        facebookCreatedAt: "2020-01-01",
      },
    ],
    sources: [],
    posts: [],
    leads: [
      {
        id: "lead-1",
        accountId: "acc-1",
        name: "Zainab",
        profileUrl: "https://www.facebook.com/zainab.ansari",
        priority: "other",
        reason: "Beginner, wants to learn",
        quotedComment: "I'm new in Stock Market and Trading.",
        sourcePostId: "post-1",
        status: "shortlisted",
      },
    ],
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
        status: "not-started",
        createdAt: "2026-11-13T02:19:00.000Z",
      },
    ],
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

function agentFetch() {
  return vi.fn(async (url: string) => {
    if (String(url).includes("/health")) {
      return jsonResponse({ chat: { watching: true, threads: 0 } });
    }
    if (String(url).includes("/chat/threads")) {
      return jsonResponse({ watching: true, threads: [] });
    }
    if (String(url).includes("/dashboard/stats")) {
      return jsonResponse({
        sources: 0, posts: 0, comments: 0, people: 0, analysed: 0, matches: 0,
        inInbox: 1, activeChats: 1, chatting: 0, replied: 0, repliesReceived: 0,
        messagesSent: 0, completed: 0, today: { newPeople: 0, messagesSent: 0, repliesReceived: 0 },
        recent: [], recentTotal: 0, perAccount: [],
      });
    }
    return jsonResponse({}, 404);
  });
}

describe("Inbox auto sequence (1.8.25)", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
  });

  it("a Not started chat says the auto sequence is already running — no Decide box", async () => {
    vi.stubGlobal("fetch", agentFetch());
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    expect(
      await screen.findByText(/The auto sequence is already running for this client/),
    ).toBeInTheDocument();
    expect(screen.queryByText(/pick a way above first/i)).toBeNull();
    // The way buttons are still there, as manual overrides only
    // (one set in the list panel, one in the open chat).
    expect(screen.getAllByRole("button", { name: "Send first message" }).length).toBeGreaterThan(0);
    expect(screen.getAllByRole("button", { name: "Auto mode" }).length).toBeGreaterThan(0);
  });

  it("a stuck first message (pending-messenger) auto-retries — no manual Retry button", async () => {
    const stuck = seedState();
    stuck.threads = [{ ...stuck.threads[0]!, status: "active" }];
    stuck.chatMessages = [
      {
        id: "msg-1",
        threadId: "thread-1",
        role: "agent",
        text: "Hi Zainab!",
        createdAt: "2026-11-13T02:19:00.000Z",
        delivery: "pending-messenger",
        // A real queued retry (stage "queued" + retry detail): the
        // label is a claim about a retry that exists, not a promise
        // for every pending message.
        sendStage: "queued",
        sendStageDetail: "retry 2 in 60s (Messenger navigation timed out)",
      },
    ];
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stuck));
    vi.stubGlobal("fetch", agentFetch());
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    expect(await screen.findByText(/Auto retrying — the agent keeps trying until this is sent/)).toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
    expect(screen.getByRole("button", { name: "Cancel" })).toBeInTheDocument();
  });

  it("a pending first message with no retry queued does not wear the Auto retrying label", async () => {
    // Live fault (Nhlaka Nipho): the label promised a retry while
    // no send was ever queued. A message whose live stage is a
    // send in progress shows that stage instead.
    const stuck = seedState();
    stuck.threads = [{ ...stuck.threads[0]!, status: "active" }];
    stuck.chatMessages = [
      {
        id: "msg-1",
        threadId: "thread-1",
        role: "agent",
        text: "Hi Zainab!",
        createdAt: "2026-11-13T02:19:00.000Z",
        delivery: "pending-messenger",
        sendStage: "opening chat",
        sendStageDetail: "opening Messenger chat",
      },
    ];
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stuck));
    vi.stubGlobal("fetch", agentFetch());
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    await screen.findByText("Hi Zainab!");
    expect(screen.queryByText(/Auto retrying — the agent keeps trying until this is sent/)).toBeNull();
    expect(screen.getByText(/Agent: Opening chat/)).toBeInTheDocument();
  });

  it("hides Recheck friend once the live status is Friend request sent", async () => {
    // Live fault: the header badge said "Friend request sent"
    // (live agent status) while "Recheck friend" still showed next
    // to it, because the button only checked the stored thread
    // field — which never becomes "sent". Only the sent badge shows.
    const stuck = seedState();
    stuck.threads = [{ ...stuck.threads[0]!, status: "active" }];
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stuck));
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).includes("/health")) {
        return jsonResponse({ chat: { watching: true, threads: 0 } });
      }
      if (String(url).includes("/chat/threads")) {
        return jsonResponse({
          watching: true,
          threads: [{
            threadId: "thread-1", accountId: "acc-1",
            profileUrl: "https://www.facebook.com/zainab.ansari",
            profileName: "Zainab", status: "active", channel: "messenger",
            friend: "sent", friendStatus: "sent",
            friendDetail: "Friend request sent",
            comment: null, review: null, messages: [], events: [],
          }],
        });
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    // Compact badge shows the short label; the full detail is only
    // the hover tooltip.
    await waitFor(() => expect(screen.getAllByText("Friend: sent").length).toBeGreaterThan(0), { timeout: 15000 });
    expect(document.querySelector('[title="Friend request sent"]')).not.toBeNull();
    expect(screen.queryByRole("button", { name: "Recheck friend" })).toBeNull();
  }, 20000);

  it("collapses per-minute watch checks to one Last checked line", async () => {
    // Live fault: a comment chat showed a "Checked Inbox, Requests
    // and Spam: nothing" row for every minute the watcher ran.
    // Only the latest check shows, as one quiet line; real events
    // (a reply) still show.
    const stuck = seedState();
    stuck.threads = [{ ...stuck.threads[0]!, status: "active" }];
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stuck));
    const events = [
      { id: "e1", kind: "check", text: "Checked Inbox, Requests and Spam: nothing", createdAt: "2026-12-11T10:00:00.000Z", count: 1 },
      { id: "e2", kind: "check", text: "Checked Inbox, Requests and Spam: nothing", createdAt: "2026-12-11T10:01:00.000Z", count: 1 },
      { id: "e3", kind: "check", text: "Checked Inbox, Requests and Spam: nothing", createdAt: "2026-12-11T10:02:00.000Z", count: 1 },
      { id: "e4", kind: "reply", text: "Reply received from Zainab: hello", createdAt: "2026-12-11T10:03:00.000Z", count: 1 },
    ];
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).includes("/health")) {
        return jsonResponse({ chat: { watching: true, threads: 0 } });
      }
      if (String(url).includes("/chat/threads")) {
        return jsonResponse({
          watching: true,
          threads: [{
            threadId: "thread-1", accountId: "acc-1",
            profileUrl: "https://www.facebook.com/zainab.ansari",
            profileName: "Zainab", status: "active", channel: "comment",
            friend: "", friendStatus: "queued", friendDetail: "Friend request: queued",
            comment: null, review: null, messages: [], events,
          }],
        });
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    await waitFor(() => expect(screen.getByText(/Reply received from Zainab/)).toBeInTheDocument(), { timeout: 15000 });
    expect(screen.getAllByText(/Last checked Inbox, Requests and Spam/).length).toBe(1);
    expect(screen.queryByText(/Checked Inbox, Requests and Spam: nothing/)).toBeNull();
  }, 20000);

  it("a chat whose thread lost its profile link still links via its lead", async () => {
    // Live fault: some chats showed no clickable Facebook profile
    // link. The header name links to the lead's profile (matched by
    // name in the same account) and the list row has a profile icon.
    const stuck = seedState();
    stuck.threads = [{ ...stuck.threads[0]!, status: "active", profileUrl: "" }];
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(stuck));
    vi.stubGlobal("fetch", agentFetch());
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    const links = await screen.findAllByRole("link", { name: /Zainab/ });
    expect(links.length).toBeGreaterThan(0);
    for (const link of links) {
      expect(link.getAttribute("href")).toBe("https://www.facebook.com/zainab.ansari");
    }
    expect(screen.getByRole("link", { name: /Open Facebook profile of Zainab/ })).toBeInTheDocument();
  }, 20000);

  it("Recheck friend re-reads the profile and reports a late-confirmed send", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).includes("/health")) {
        return jsonResponse({ chat: { watching: true, threads: 0 } });
      }
      if (String(url).includes("/chat/threads")) {
        return jsonResponse({ watching: true, threads: [] });
      }
      if (String(url).endsWith("/chat/friend-recheck")) {
        return jsonResponse({ state: "sent", detail: "Friend request sent." });
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/inbox");
    fireEvent.click(await screen.findByText("Zainab"));
    const recheck = await screen.findByRole("button", { name: "Recheck friend" });
    fireEvent.click(recheck);
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/chat/friend-recheck"));
      expect(call).toBeDefined();
    });
    expect(await screen.findByText(/Friend request confirmed/)).toBeInTheDocument();
  });

  it("Follow up button sweeps all chats and reports the queued follow-ups", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      if (String(url).includes("/health")) {
        return jsonResponse({ chat: { watching: true, threads: 0 } });
      }
      if (String(url).includes("/chat/threads")) {
        return jsonResponse({ watching: true, threads: [] });
      }
      if (String(url).endsWith("/chat/follow-up-sweep")) {
        return jsonResponse({
          queued: 1, skipped: 0,
          done: [{ threadId: "thread-1", name: "Zainab", text: "Hi Zainab, just checking in — no rush at all." }],
          skippedItems: [],
        });
      }
      return jsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);
    await renderAt("/inbox");
    const followUp = await screen.findByRole("button", { name: "Follow up" });
    fireEvent.click(followUp);
    await waitFor(() => {
      const call = fetchMock.mock.calls.find(([url]) => String(url).endsWith("/chat/follow-up-sweep"));
      expect(call).toBeDefined();
    });
    expect(await screen.findByText(/Follow-up queued for 1 client/)).toBeInTheDocument();
  });

  it("Dashboard Leads card counts every lead added, even after it moved to the Inbox", async () => {
    vi.stubGlobal("fetch", agentFetch());
    await renderAt("/");
    // The Leads card is a link to /leads showing the total added.
    // One lead added in the seed, already in the Inbox — the card
    // must show 1, not 0.
    const card = await screen.findByRole("link", { name: /Leads\s*1/ });
    expect(card).toBeInTheDocument();
    expect(card.getAttribute("href")).toBe("/leads");
  });
});
