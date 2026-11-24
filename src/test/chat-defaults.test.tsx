import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import {
  addLeads,
  createAccount,
  createLeadChats,
  effectiveInstructions,
  planLeadChats,
  setChatDefaults,
} from "@/lib/leadhunter-service";
import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";
const NOW = "2026-11-12T00:00:00.000Z";

const lead = (i: number, over: Partial<Lead> = {}): Lead => ({
  id: `lead-${i}`,
  name: `Person ${i}`,
  profileUrl: `https://www.facebook.com/person${i}`,
  priority: "other",
  reason: "Match",
  quotedComment: `I need help ${i}`,
  sourcePostId: "agent:p",
  accountId: "acc-1",
  status: "new",
  quoteWhere: "comment",
  firstMessage: `Hi Person ${i}!`,
  firstMessageState: "ready",
  ...over,
});

function base(leads: Lead[]): AppState {
  const acc = createAccount(
    createSeedState(),
    { name: "Master", facebookName: "Amir", facebookCreatedAt: "2020-01-01" },
    "acc-1",
    NOW,
  );
  if (!acc.ok) throw new Error("account");
  return addLeads(acc.value, leads, "acc-1", 1, NOW).state;
}

describe("default chat instructions (service)", () => {
  it("an empty default changes nothing", () => {
    const s = base([lead(1)]);
    expect(effectiveInstructions(s, s.leads[0]!)).toEqual({ topic: "", endGoal: "" });
    const made = createLeadChats(s, "acc-1", planLeadChats(s, "acc-1").eligible, (p) => `${p}-1`, NOW);
    expect(made.started[0]!.thread.topic).toBeUndefined();
    expect(made.started[0]!.thread.endGoal).toBeUndefined();
  });

  it("new chats get the default", () => {
    const s = setChatDefaults(base([lead(1)]), { topic: " the guide ", endGoal: "joins group" });
    expect(s.chatDefaults).toEqual({ topic: "the guide", endGoal: "joins group" });
    const made = createLeadChats(s, "acc-1", planLeadChats(s, "acc-1").eligible, (p) => `${p}-1`, NOW);
    expect(made.started[0]!.thread.topic).toBe("the guide");
    expect(made.started[0]!.thread.endGoal).toBe("joins group");
  });

  it("a lead's own instructions win over the default, field by field", () => {
    const s = setChatDefaults(base([lead(1, { chatTopic: "my own topic" }), lead(2)]), {
      topic: "default topic",
      endGoal: "default goal",
    });
    expect(effectiveInstructions(s, s.leads.find((l) => l.id === "lead-1")!)).toEqual({
      topic: "my own topic",
      endGoal: "default goal",
    });
    expect(effectiveInstructions(s, s.leads.find((l) => l.id === "lead-2")!)).toEqual({
      topic: "default topic",
      endGoal: "default goal",
    });
  });

  it("saving a new default never touches chats already in the Inbox", () => {
    let s = setChatDefaults(base([lead(1), lead(2)]), { topic: "old", endGoal: "old goal" });
    const first = createLeadChats(s, "acc-1", [s.leads.find((l) => l.id === "lead-1")!], (p) => `${p}-a`, NOW);
    s = setChatDefaults(first.state, { topic: "new", endGoal: "new goal" });
    expect(s.threads[0]!.topic).toBe("old");
    expect(s.threads[0]!.endGoal).toBe("old goal");
    const second = createLeadChats(s, "acc-1", planLeadChats(s, "acc-1").eligible, (p) => `${p}-b`, NOW);
    expect(second.started[0]!.thread.topic).toBe("new");
  });

  it("clearing the default removes it; the same save keeps the same state", () => {
    const s = setChatDefaults(base([]), { topic: "a", endGoal: "b" });
    expect(setChatDefaults(s, { topic: "a", endGoal: "b" })).toBe(s);
    expect(setChatDefaults(s, { topic: "", endGoal: "" }).chatDefaults).toBeUndefined();
  });
});

describe("Leads > Chat settings", () => {
  const json = (b: unknown) =>
    new Response(JSON.stringify(b), { status: 200, headers: { "Content-Type": "application/json" } });
  const firstMsgBodies: Record<string, unknown>[] = [];

  beforeEach(() => {
    firstMsgBodies.length = 0;
    window.localStorage.clear();
    const s: AppState = {
      ...base([lead(1)]),
      settings: createDefaultSettings(),
      activeAccountId: "acc-1",
      defaultAccountId: "acc-1",
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(s));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/chat/first-message")) {
          firstMsgBodies.push(JSON.parse(String(init?.body)) as Record<string, unknown>);
          return json({ text: "Hi! I can help. What do you need?", language: "english", source: "ai", error: "" });
        }
        if (u.endsWith("/health")) return json({ chat: { watching: false, threads: 0 } });
        if (u.endsWith("/chat/threads")) return json({ threads: [], watching: false });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  async function open() {
    const router = createRouter({
      routeTree,
      context: { queryClient: new QueryClient() },
      history: createMemoryHistory({ initialEntries: ["/leads"] }),
    });
    await router.load();
    return render(<RouterProvider router={router} />);
  }

  it("sits above the list; Save stores the default for new chats", async () => {
    await open();
    expect(await screen.findByText("Chat settings")).toBeInTheDocument();
    const save = screen.getByRole("button", { name: "Save chat settings" });
    expect(save).toBeDisabled();
    fireEvent.change(screen.getByLabelText("What to talk about"), { target: { value: "the free guide" } });
    fireEvent.change(screen.getByLabelText("End goal"), { target: { value: "joins the group" } });
    fireEvent.click(save);
    await waitFor(() => {
      const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
      expect(saved.chatDefaults).toEqual({ topic: "the free guide", endGoal: "joins the group" });
    });
    expect(screen.getByRole("button", { name: "Save chat settings" })).toBeDisabled();
  });

  it("the opening message is written with the default in mind", async () => {
    const s = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
    s.chatDefaults = { topic: "the free guide", endGoal: "joins the group" };
    s.leads = s.leads.map((l) => ({ ...l, firstMessageState: "pending" as const, firstMessage: "" }));
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(s));
    await open();
    await waitFor(() => expect(firstMsgBodies.length).toBe(1));
    expect(firstMsgBodies[0]).toMatchObject({ topic: "the free guide", endGoal: "joins the group" });
  });
});
