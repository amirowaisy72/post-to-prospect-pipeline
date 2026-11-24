import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, ChatThread } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";

const thread = (id: string, name: string, status: ChatThread["status"]): ChatThread => ({
  id,
  accountId: "acc-1",
  profileUrl: `https://www.facebook.com/${id}`,
  profileName: name,
  sourceType: "comment",
  sourceText: "where do I start?",
  sourceUrl: "",
  shortlistNote: "",
  status,
  createdAt: "2026-11-12T00:00:00.000Z",
});

function seed(): AppState {
  return {
    ...createSeedState(),
    accounts: [
      {
        id: "acc-1",
        name: "Master",
        facebookName: "Amir",
        status: "active",
        createdAt: "2026-11-12T00:00:00.000Z",
        facebookCreatedAt: "2020-01-01",
      },
    ],
    leads: [],
    threads: [
      thread("t-active", "Active Anna", "active"),
      thread("t-done", "Done Dan", "done"),
      thread("t-comp", "Completed Cara", "completed"),
    ],
    chatMessages: ["t-active", "t-done", "t-comp"].map((id) => ({
      id: `m-${id}`,
      threadId: id,
      role: "agent" as const,
      text: `hello ${id}`,
      createdAt: "2026-11-12T00:00:00.000Z",
      delivery: "sent" as const,
    })),
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
  };
}

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });

async function renderInbox() {
  const router = createRouter({
    routeTree,
    context: { queryClient: new QueryClient() },
    history: createMemoryHistory({ initialEntries: ["/inbox"] }),
  });
  await router.load();
  return render(<RouterProvider router={router} />);
}

describe("Inbox: instructions + Completed", () => {
  const calls: { url: string; body: Record<string, unknown> }[] = [];
  beforeEach(() => {
    calls.length = 0;
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed()));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        if (u.endsWith("/chat/instructions") || u.endsWith("/chat/complete") || u.endsWith("/chat/watch")) {
          calls.push({ url: u, body: JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown> });
          return json({ ok: true, watching: true, threads: 1, status: "completed" });
        }
        if (u.endsWith("/health")) return json({ chat: { watching: true, threads: 3 } });
        if (u.endsWith("/chat/threads")) return json({ threads: [], watching: true });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("Completed chats sit under their own tab and show the completed notice", async () => {
    await renderInbox();
    expect(await screen.findByText("Active Anna")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: /Completed · 1/ }));
    expect(screen.queryByText("Active Anna")).toBeNull();
    fireEvent.click(await screen.findByText("Completed Cara"));
    expect(await screen.findByText(/not write to this person any more/)).toBeInTheDocument();
    // no manual "type as yourself" panel on a completed chat
    expect(screen.queryByLabelText("Type a message as yourself")).toBeNull();
  });

  it("saving instructions sends them to the agent", async () => {
    await renderInbox();
    fireEvent.click(await screen.findByText("Active Anna"));
    fireEvent.change(await screen.findByLabelText("What to talk about"), {
      target: { value: "the free guide" },
    });
    fireEvent.change(screen.getByLabelText("End goal"), { target: { value: "she joins the group" } });
    fireEvent.click(screen.getByRole("button", { name: "Save instructions" }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/chat/instructions"))).toBe(true));
    const c = calls.find((x) => x.url.endsWith("/chat/instructions"))!;
    expect(c.body).toMatchObject({
      threadId: "t-active",
      topic: "the free guide",
      endGoal: "she joins the group",
    });
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
    expect(saved.threads.find((t) => t.id === "t-active")?.topic).toBe("the free guide");
  });

  it("Mark completed completes the chat and tells the agent", async () => {
    await renderInbox();
    fireEvent.click(await screen.findByText("Active Anna"));
    fireEvent.click(await screen.findByRole("button", { name: /Mark completed/ }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/chat/complete"))).toBe(true));
    expect(calls.find((c) => c.url.endsWith("/chat/complete"))!.body).toMatchObject({
      threadId: "t-active",
      completed: true,
    });
    const saved = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
    expect(saved.threads.find((t) => t.id === "t-active")?.status).toBe("completed");
    const tabs = within(screen.getByRole("tablist"));
    expect(tabs.getByRole("tab", { name: /Completed · 2/ })).toBeInTheDocument();
  });
});
