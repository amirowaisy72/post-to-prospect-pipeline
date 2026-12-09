import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { StoreProvider, useStore } from "@/lib/store";
import type { AppState } from "@/lib/types";

const STORAGE_KEY = "leadhunter:v2";
const json = (body: unknown) => new Response(JSON.stringify(body), {
  status: 200, headers: { "Content-Type": "application/json" },
});

function Probe() {
  const { state } = useStore();
  return <div>{state.workingAsAll ? "Working as all" : state.activeAccountId}</div>;
}

describe("stale Master store reconciliation", () => {
  beforeEach(() => window.localStorage.clear());
  afterEach(() => vi.unstubAllGlobals());

  it("switches default-browser Master state to Working as all BT1/BT2", async () => {
    const base = createSeedState();
    const seed: AppState = {
      ...base,
      accounts: [
        { id: "acc-b37fe7d3", name: "Master", facebookName: "Master", status: "active", createdAt: "2026-12-01T00:00:00.000Z", facebookCreatedAt: null },
        { id: "acc-1", name: "BT1", facebookName: "Jerrell Corkery", status: "active", createdAt: "2026-12-07T00:00:00.000Z", facebookCreatedAt: null },
        { id: "acc-2", name: "BT2", facebookName: "Second Person", status: "active", createdAt: "2026-12-07T00:00:00.000Z", facebookCreatedAt: null },
      ],
      sources: [], posts: [], leads: [], activity: [], threads: [],
      chatMessages: [], settings: createDefaultSettings(),
      activeAccountId: "acc-b37fe7d3", defaultAccountId: "acc-b37fe7d3",
      workingAsAll: false,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    const watchAccounts: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.endsWith("/agent/agents")) return json({
        multiAgent: true, backend: "bitbrowser",
        agents: ["acc-1", "acc-2"].map((accountId, i) => ({
          accountId, facebookName: "", profileId: `p${i}`, port: 8001 + i,
          role: i ? "sidecar" : "hub", status: "running",
          activity: { state: "idle", detail: "", watching: true },
          browser: "alive", sendsToday: 0, lastError: null,
          startedAt: null, logFile: "", stableMode: null,
        })),
      });
      if (path.endsWith("/chat/watch")) {
        watchAccounts.push(JSON.parse(String(init?.body)).accountId);
        return json({ watching: true, threads: 0 });
      }
      return json({});
    }));
    render(<StoreProvider><Probe /></StoreProvider>);
    expect(await screen.findByText("Working as all")).toBeTruthy();
    await waitFor(() => expect(watchAccounts).toContain("acc-1"));
    await waitFor(() => expect(watchAccounts).toContain("acc-2"));
  });
});
