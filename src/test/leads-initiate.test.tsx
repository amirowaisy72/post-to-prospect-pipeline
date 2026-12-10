import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;

const STORAGE_KEY = "leadhunter:v2";

const lead = (i: number, over: Partial<Lead> = {}): Lead => ({
  id: `lead-${i}`,
  name: `Person ${i}`,
  profileUrl: `https://www.facebook.com/person${i}`,
  priority: "other",
  reason: "Match 90%",
  quotedComment: `I need help ${i}`,
  sourcePostId: "agent:p",
  accountId: "acc-1",
  status: "new",
  quoteWhere: "comment",
  firstMessage: `Hi Person ${i}! I read your comment.`,
  firstMessageState: "ready",
  firstMessageVersion: "fm7",
  ...over,
});

function seedState(facebookCreatedAt = "2020-01-01", leads = [lead(1), lead(2)]): AppState {
  return {
    ...createSeedState(),
    accounts: [{ id: "acc-1", name: "Master", facebookName: "Amir", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt }],
    leads,
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
  };
}

async function renderLeads() {
  const router = createRouter({
    routeTree,
    context: { queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: ["/leads"] }),
  });
  await router.load();
  return render(<RouterProvider router={router} />);
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

describe("Leads page", () => {
  const batches: unknown[] = [];
  const comments: { items: unknown[]; review: boolean; commentCap: number }[] = [];
  beforeEach(() => {
    batches.length = 0;
    comments.length = 0;
    window.localStorage.clear();
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/chat/start-batch")) {
          const body = JSON.parse(String(init?.body)) as { items: unknown[] };
          batches.push(body.items);
          return json({ queued: body.items.length, rejected: [] });
        }
        if (u.endsWith("/comment/start-batch")) {
          const body = JSON.parse(String(init?.body)) as { items: unknown[]; review: boolean; commentCap: number };
          comments.push(body);
          return json({ queued: body.items.length, rejected: [] });
        }
        if (u.endsWith("/comment/eligibility")) {
          const body = JSON.parse(String(init?.body)) as { items: { threadId: string }[] };
          return json({ items: body.items.map((i) => ({ threadId: i.threadId, joined: true })) });
        }
        if (u.endsWith("/chat/inbox-clients")) return json({ registered: 0 });
        if (u.includes("/health")) return json({ chat: { watching: false, threads: 0 } });
        if (u.includes("/chat/threads")) return json({ threads: [], watching: false });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        if (u.endsWith("/chat/watch")) return json({ watching: true, threads: 2 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  const selectAll = async () => fireEvent.click(await screen.findByRole("button", { name: /Select All To Initiate Chat/ }));
  const saved = () => JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;

  it("Select All moves the leads to the Inbox as Not started and sends NOTHING until a way is chosen", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    const btn = await screen.findByRole("button", { name: /Select All To Initiate Chat/ });
    expect(btn).toHaveTextContent("(2)");
    fireEvent.click(btn);
    // the two ways are offered
    expect(await screen.findByRole("button", { name: /Send first message/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Let them message first/ })).toBeInTheDocument();
    await new Promise((r) => setTimeout(r, 50));
    expect(batches).toHaveLength(0);
    expect(comments).toHaveLength(0);
    const st = saved();
    expect(st.threads).toHaveLength(2);
    expect(st.threads.every((t) => t.status === "not-started")).toBe(true);
    expect(st.chatMessages).toHaveLength(0); // no message exists yet
    // both leads left the main list
    await waitFor(() => expect(screen.getByRole("tab", { name: /In Inbox \(2\)/, hidden: true })).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /^Leads \(0\)/, hidden: true })).toBeInTheDocument();
  });

  it("Working as all: Select All moves BT3 leads to Inbox under BT3 even when BT1 is active", async () => {
    const st = seedState("2020-01-01", [
      lead(1, { name: "Abhijit Salunkhe", accountId: "acc-3" }),
      lead(2, { name: "Rk Smart Investor", accountId: "acc-3" }),
    ]);
    st.accounts = [
      { id: "acc-1", name: "BT 1", facebookName: "Jerrell Corkery", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
      { id: "acc-3", name: "BT 3", facebookName: "Ananya Sharma", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" },
    ];
    st.activeAccountId = "acc-1";
    st.workingAsAll = true;
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(st));
    await renderLeads();
    const btn = await screen.findByRole("button", { name: /Select All To Initiate Chat/ });
    expect(btn).toHaveTextContent("(2)");
    expect(btn).not.toBeDisabled();
    fireEvent.click(btn);
    expect(await screen.findByRole("button", { name: /Send first message/ })).toBeInTheDocument();
    await waitFor(() => expect(saved().threads).toHaveLength(2));
    expect(saved().threads.every((t) => t.accountId === "acc-3" && t.status === "not-started")).toBe(true);
    await waitFor(() => expect(screen.getByRole("tab", { name: /In Inbox \(2\)/, hidden: true })).toBeInTheDocument());
    fireEvent.click(screen.getByRole("button", { name: /Send first message/ }));
    await waitFor(() => expect(batches).toHaveLength(1));
    const items = batches[0] as { accountId: string }[];
    expect(items).toHaveLength(2);
    expect(items.every((i) => i.accountId === "acc-3")).toBe(true);
  });

  it("Send first message hands the openers to the agent in one batch with the caps", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    await selectAll();
    fireEvent.click(await screen.findByRole("button", { name: /Send first message/ }));
    await waitFor(() => expect(batches).toHaveLength(1));
    const items = batches[0] as { firstMessage: string; dailyCap: number; newChatCap: number }[];
    expect(items).toHaveLength(2);
    expect(items.map((i) => i.firstMessage).sort()).toEqual(["Hi Person 1! I read your comment.", "Hi Person 2! I read your comment."]);
    expect(items[0]!.dailyCap).toBe(45); // the account's real daily limit travels along
    expect(items[0]!.newChatCap).toBe(12); // default cap for NEW chats
    await waitFor(() => expect(saved().threads.every((t) => t.status === "active" && t.channel === "messenger")).toBe(true));
    expect(saved().chatMessages.every((m) => m.delivery === "pending-messenger")).toBe(true);
  });

  it("Let them message first queues comment drafts (review mode ON by default), no DM", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(
        seedState("2020-01-01", [
          lead(1, { commentUrl: "https://www.facebook.com/groups/1/posts/1/?comment_id=9", sourcePostUrl: "https://www.facebook.com/groups/1/posts/1/" }),
          lead(2, { sourcePostUrl: "https://www.facebook.com/groups/1/posts/2/" }),
        ]),
      ),
    );
    await renderLeads();
    await selectAll();
    fireEvent.click(await screen.findByRole("button", { name: /Let them message first/ }));
    await waitFor(() => expect(comments).toHaveLength(1));
    expect(batches).toHaveLength(0);
    expect(comments[0]!.review).toBe(true);
    expect(comments[0]!.commentCap).toBe(15);
    const items = comments[0]!.items as { commentUrl: string; postUrl: string }[];
    expect(items.some((i) => i.commentUrl.includes("comment_id=9"))).toBe(true);
    await waitFor(() => expect(saved().threads.every((t) => t.status === "active" && t.channel === "comment")).toBe(true));
    expect(saved().chatMessages).toHaveLength(0);
  });

  it("an old message is written again first and NOT sent; hand-edited and current ones go", async () => {
    const asked: string[] = [];
    const base = globalThis.fetch as unknown as (u: string, i?: RequestInit) => Promise<Response>;
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).endsWith("/chat/first-message")) {
          const body = JSON.parse(String(init?.body)) as { name: string };
          asked.push(body.name);
          return json({ text: `Fresh opener for ${body.name}`, language: "english", source: "ai", error: "", promptVersion: "fm7" });
        }
        return base(url, init);
      }),
    );
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(
        seedState("2020-01-01", [
          lead(1, { firstMessage: "Wondering what you think are some common reasons and tips?", firstMessageVersion: "fm1" }),
          lead(2, { firstMessage: "My own words, hand written", firstMessageVersion: "fm1", firstMessageEdited: true }),
          lead(3, { firstMessage: "Hi Person 3, I can help. What do you need?", firstMessageVersion: "fm7" }),
        ]),
      ),
    );
    await renderLeads();
    await selectAll();
    fireEvent.click(await screen.findByRole("button", { name: /Send first message/ }));
    await waitFor(() => expect(batches).toHaveLength(1));
    const items = batches[0] as { firstMessage: string; profileName: string; origin: string }[];
    const byName = Object.fromEntries(items.map((i) => [i.profileName, i]));
    expect(Object.keys(byName).sort()).toEqual(["Person 2", "Person 3"]); // Person 1 waits
    expect(byName["Person 2"]).toMatchObject({ firstMessage: "My own words, hand written", origin: "hand" });
    expect(byName["Person 3"]).toMatchObject({ firstMessage: "Hi Person 3, I can help. What do you need?", origin: "ai" });
    await waitFor(() => expect(asked).toEqual(["Person 1"])); // only the stale one is written again
    await waitFor(() => expect(saved().leads[0]!.firstMessage).toBe("Fresh opener for Person 1"));
    expect(saved().threads.filter((t) => t.status === "not-started")).toHaveLength(1);
    expect(batches).toHaveLength(1); // it is never sent by itself
  });

  it("Auto mode lets the agent decide per client: joined comment way for one, Messenger for the other", async () => {
    window.localStorage.setItem(
      STORAGE_KEY,
      JSON.stringify(
        seedState("2020-01-01", [
          lead(1, { commentUrl: "https://www.facebook.com/groups/1/posts/1/?comment_id=9", sourcePostUrl: "https://www.facebook.com/groups/1/posts/1/" }),
          lead(2),
        ]),
      ),
    );
    await renderLeads();
    await selectAll();
    expect(await screen.findByRole("button", { name: /Send first message/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /Let them message first/ })).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Auto mode/ }));
    await waitFor(() => expect(comments).toHaveLength(1));
    await waitFor(() => expect(batches).toHaveLength(1));
    expect((comments[0]!.items as { profileName: string }[]).map((i) => i.profileName)).toEqual(["Person 1"]);
    expect((batches[0] as { profileName: string }[]).map((i) => i.profileName)).toEqual(["Person 2"]);
  });

  it("Decide later leaves everything Not started and sends nothing", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    await selectAll();
    fireEvent.click(await screen.findByRole("button", { name: /Decide later/ }));
    await new Promise((r) => setTimeout(r, 50));
    expect(batches).toHaveLength(0);
    expect(comments).toHaveLength(0);
    expect(saved().threads.every((t) => t.status === "not-started")).toBe(true);
  });

  it("a brand-new account (daily limit 0) sends nothing and the chats stay Not started", async () => {
    const today = new Date().toISOString().slice(0, 10);
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState(today)));
    await renderLeads();
    await selectAll();
    fireEvent.click(await screen.findByRole("button", { name: /Send first message/ }));
    await new Promise((r) => setTimeout(r, 80));
    expect(batches).toHaveLength(0);
    expect(saved().threads.every((t) => t.status === "not-started")).toBe(true);
  });

  it("Remove takes a wrongly picked lead out of the list", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    fireEvent.click(await screen.findByRole("button", { name: "Remove Person 1" }));
    await waitFor(() => expect(screen.queryByText("Person 1")).toBeNull());
    expect(screen.getByText("Person 2")).toBeInTheDocument();
  });

  it("leads with a chat cannot be removed or started again", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    await selectAll();
    fireEvent.click(await screen.findByRole("button", { name: /Decide later/ }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /In Inbox \(2\)/ })).toBeInTheDocument());
    fireEvent.mouseDown(screen.getByRole("tab", { name: /In Inbox/ }));
    fireEvent.click(screen.getByRole("tab", { name: /In Inbox/ }));
    expect(await screen.findByRole("button", { name: "Remove Person 1" })).toBeDisabled();
  });
});
