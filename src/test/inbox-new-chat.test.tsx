import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState } from "@/lib/types";

// Same harness as inbox-retry.test.tsx: the root route's shell
// renders a literal <html> element, which jsdom cannot render
// inside the test container.
(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] =
  undefined;

const STORAGE_KEY = "leadhunter:v2";

/** One account, no threads yet — a fresh New chat. */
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
    leads: [],
    activity: [],
    threads: [],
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

describe("Inbox new chat delivery", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  beforeEach(() => {
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seedState()));
  });

  it("a New chat sends nothing: the AI writes the first message, you press Send", async () => {
    const fetchMock = vi.fn(async (url: string) => {
      const u = String(url);
      if (u.includes("/health")) return jsonResponse({ chat: { watching: false, threads: 0 } });
      if (u.includes("/chat/threads")) return jsonResponse({ watching: false, threads: [] });
      if (u.endsWith("/chat/first-message"))
        return jsonResponse({ text: "Hi Sana! I can help you start. What have you tried?", language: "english", source: "ai", error: "", promptVersion: "fm7" });
      return jsonResponse({}, 404);
    });
    vi.stubGlobal("fetch", fetchMock);

    await renderAt("/inbox");
    fireEvent.click(await screen.findByRole("button", { name: /New chat/ }));
    fireEvent.change(await screen.findByLabelText("Profile link *"), {
      target: { value: "https://www.facebook.com/sana.mirza" },
    });
    fireEvent.change(await screen.findByLabelText("Name *"), { target: { value: "Sana Mirza" } });
    fireEvent.change(await screen.findByLabelText("Their comment *"), { target: { value: "where do I start?" } });
    fireEvent.click(await screen.findByRole("button", { name: /Start chat/ }));

    await waitFor(() => {
      const state = JSON.parse(window.localStorage.getItem(STORAGE_KEY)!) as AppState;
      expect(state.threads[0]!.status).toBe("not-started");
      expect(state.leads[0]!.firstMessage).toBe("Hi Sana! I can help you start. What have you tried?");
    });
    expect(fetchMock.mock.calls.some(([u]) => /\/chat\/start(-batch)?$/.test(String(u)))).toBe(false);
  });
});
