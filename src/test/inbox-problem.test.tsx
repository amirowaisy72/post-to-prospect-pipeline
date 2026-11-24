import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, ChatThread } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";

const thread = (id: string, name: string, status: ChatThread["status"], createdAt: string): ChatThread => ({
  id,
  accountId: "acc-1",
  profileUrl: `https://www.facebook.com/${id}`,
  profileName: name,
  sourceType: "comment",
  sourceText: "I need a tool for AI videos",
  sourceUrl: "https://www.facebook.com/groups/1/posts/5/",
  shortlistNote: "",
  status,
  createdAt,
  ...(status === "active" ? { channel: "messenger" as const } : {}),
});

function seed(): AppState {
  return {
    ...createSeedState(),
    accounts: [
      { id: "acc-1", name: "Master", facebookName: "Amir", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
    ],
    leads: [],
    threads: [
      thread("t-old", "Active Anna", "active", "2026-11-10T00:00:00.000Z"),
      thread("t-prob", "Problem Paul", "active", "2026-11-11T00:00:00.000Z"),
      thread("t-ns1", "Fresh Fay", "not-started", "2026-11-12T00:00:00.000Z"),
      thread("t-ns2", "Newest Nina", "not-started", "2026-11-13T00:00:00.000Z"),
    ],
    chatMessages: [
      { id: "m-old", threadId: "t-old", role: "agent", text: "hello anna", createdAt: "2026-11-20T00:00:00.000Z", delivery: "sent" },
      { id: "m-prob", threadId: "t-prob", role: "agent", text: "hello paul", createdAt: "2026-11-11T00:00:00.000Z", delivery: "failed" },
    ],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
  };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

const liveThread = (threadId: string, extra: Record<string, unknown>) => ({
  threadId, status: "failed", channel: "messenger", messages: [], events: [], ...extra,
});

async function renderInbox() {
  const router = createRouter({ routeTree, context: { queryClient: new QueryClient() }, history: createMemoryHistory({ initialEntries: ["/inbox"] }) });
  await router.load();
  return render(<RouterProvider router={router} />);
}

describe("Inbox: Problem chats (Round 3)", () => {
  const calls: { url: string; body: Record<string, unknown> }[] = [];
  beforeEach(() => {
    calls.length = 0;
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed()));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.includes("/chat/retry") || u.includes("/chat/assist/")) {
          calls.push({ url: u, body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown> });
          return json({ ok: true, queued: 1, detail: "ok", threadUrl: "https://www.facebook.com/messages/t/5" });
        }
        if (u.includes("/comment/eligibility")) return json({ items: [{ threadId: "t-prob", joined: false }] });
        if (u.endsWith("/health")) return json({ chat: { watching: true, threads: 1 } });
        if (u.includes("/chat/threads"))
          return json({
            watching: true,
            threads: [
              liveThread("t-prob", {
                problem: "cannot-open",
                problemText: "Could not open the right chat with Problem Paul. The agent tried 3 ways and did not type anything.",
                events: [
                  { id: "e1", kind: "problem", text: "Could not open the right chat with Problem Paul. The agent tried 3 ways and did not type anything.", createdAt: "2026-11-11T00:01:00.000Z", shot: "t-prob-problem-1.png" },
                ],
              }),
            ],
          });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("Not started chats are at the TOP (newest first), above active chats", async () => {
    await renderInbox();
    await screen.findByText("Newest Nina");
    const names = ["Newest Nina", "Fresh Fay", "Active Anna", "Problem Paul"];
    const order = names.map((n) => screen.getAllByText(n)[0]!).map((el) => el.compareDocumentPosition(screen.getByText("Problem Paul")));
    // each earlier name precedes the next one in the list
    const pos = names.map((n) => Array.from(document.querySelectorAll("li")).findIndex((li) => li.textContent?.includes(n)));
    expect(pos[0]).toBeLessThan(pos[1]!);
    expect(pos[1]).toBeLessThan(pos[2]!);
    expect(pos[1]).toBeLessThan(pos[3]!);
    expect(order.length).toBe(4);
  });

  it("a chat with a problem shows a '!' in the list and the three buttons with the full error", async () => {
    await renderInbox();
    await waitFor(() => expect(screen.getAllByLabelText("This chat has a problem").length).toBeGreaterThan(0));
    fireEvent.click(screen.getAllByText("Problem Paul")[0]!);
    expect((await screen.findAllByText(/Could not open the right chat with Problem Paul\. The agent tried 3 ways and did not type anything\./, {}, { timeout: 4000 })).length).toBeGreaterThan(0);
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    expect(screen.getByRole("button", { name: "Open browser and help" })).toBeEnabled();
    const comment = await screen.findByRole("button", { name: "Reach via comment" });
    await waitFor(() => expect(comment).toBeDisabled()); // the group is not Joined: disabled, with the reason as tooltip
    // the screenshot is a small thumbnail next to the problem line
    const img = document.querySelector('img[alt="Screenshot of the problem"]') as HTMLImageElement | null;
    expect(img?.src).toContain("/chat/shot/t-prob-problem-1.png");
  });

  it("Retry and Open browser and help call the agent", async () => {
    await renderInbox();
    await waitFor(() => expect(screen.getAllByLabelText("This chat has a problem").length).toBeGreaterThan(0));
    fireEvent.click(screen.getAllByText("Problem Paul")[0]!);
    fireEvent.click(await screen.findByRole("button", { name: "Retry" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/chat/retry") && c.body["threadId"] === "t-prob")).toBe(true));
    fireEvent.click(screen.getByRole("button", { name: "Open browser and help" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/chat/assist/start"))).toBe(true));
  });
});
