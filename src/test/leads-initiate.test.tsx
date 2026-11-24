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
  beforeEach(() => {
    batches.length = 0;
    window.localStorage.clear();
    vi.stubGlobal("confirm", () => true);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/chat/start-batch")) {
          const body = JSON.parse(String(init?.body)) as { items: unknown[] };
          batches.push(body.items);
          return json({ queued: body.items.length, rejected: [] });
        }
        if (u.endsWith("/health")) return json({ chat: { watching: false, threads: 0 } });
        if (u.endsWith("/chat/threads")) return json({ threads: [], watching: false });
        if (u.endsWith("/chat/watch")) return json({ watching: true, threads: 2 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("starts chats for every lead without one, and hands them to the agent in one batch", async () => {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    const btn = await screen.findByRole("button", { name: /Select All To Initiate Chat/ });
    expect(btn).toHaveTextContent("(2)");
    fireEvent.click(btn);
    await waitFor(() => expect(batches).toHaveLength(1));
    const items = batches[0] as { firstMessage: string; dailyCap: number; profileUrl: string }[];
    expect(items).toHaveLength(2);
    expect(items.map((i) => i.firstMessage).sort()).toEqual(["Hi Person 1! I read your comment.", "Hi Person 2! I read your comment."]);
    expect(items[0]!.dailyCap).toBe(45); // the account's real daily limit travels along
    // both leads left the main list (tab counts 0) and sit under "In Inbox (2)"
    await waitFor(() => expect(screen.getByRole("tab", { name: /In Inbox \(2\)/ })).toBeInTheDocument());
    expect(screen.getByRole("tab", { name: /^Leads \(0\)/ })).toBeInTheDocument();
    expect(screen.queryByText("Person 1")).toBeNull();
    expect(screen.getByRole("button", { name: /Select All To Initiate Chat/ })).toBeDisabled();
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
    expect(saved.threads).toHaveLength(2);
  });

  it("rewrites an opening message from an old prompt just before the chat starts, never a hand-edited one", async () => {
    const asked: string[] = [];
    const base = (globalThis.fetch as unknown as (u: string, i?: RequestInit) => Promise<Response>);
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        if (String(url).endsWith("/chat/first-message")) {
          const body = JSON.parse(String(init?.body)) as { name: string };
          asked.push(body.name);
          return json({ text: `Fresh opener for ${body.name}`, language: "english", source: "ai", error: "", promptVersion: "fm3" });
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
          lead(3, { firstMessage: "Hi Person 3, I can help. What do you need?", firstMessageVersion: "fm3" }),
        ]),
      ),
    );
    await renderLeads();
    fireEvent.click(await screen.findByRole("button", { name: /Select All To Initiate Chat/ }));
    await waitFor(() => expect(batches).toHaveLength(1));
    expect(asked).toEqual(["Person 1"]); // only the stale, not-edited one is rewritten
    const items = batches[0] as { firstMessage: string; profileName: string }[];
    const byName = Object.fromEntries(items.map((i) => [i.profileName, i.firstMessage]));
    expect(byName["Person 1"]).toBe("Fresh opener for Person 1");
    expect(byName["Person 2"]).toBe("My own words, hand written");
    expect(byName["Person 3"]).toBe("Hi Person 3, I can help. What do you need?");
  });

  it("does not start chats when the confirmation is declined", async () => {
    vi.stubGlobal("confirm", () => false);
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
    await renderLeads();
    fireEvent.click(await screen.findByRole("button", { name: /Select All To Initiate Chat/ }));
    await new Promise((r) => setTimeout(r, 50));
    expect(batches).toHaveLength(0);
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
    expect(saved.threads).toHaveLength(0);
  });

  it("a brand-new account (daily limit 0) sends nothing", async () => {
    const today = new Date().toISOString().slice(0, 10);
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState(today)));
    await renderLeads();
    fireEvent.click(await screen.findByRole("button", { name: /Select All To Initiate Chat/ }));
    await new Promise((r) => setTimeout(r, 50));
    expect(batches).toHaveLength(0);
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
    expect(saved.threads).toHaveLength(0);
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
    fireEvent.click(await screen.findByRole("button", { name: /Select All To Initiate Chat/ }));
    await waitFor(() => expect(screen.getByRole("tab", { name: /In Inbox \(2\)/ })).toBeInTheDocument());
    fireEvent.mouseDown(screen.getByRole("tab", { name: /In Inbox/ }));
    fireEvent.click(screen.getByRole("tab", { name: /In Inbox/ }));
    expect(await screen.findByRole("button", { name: "Remove Person 1" })).toBeDisabled();
  });
});
