import { fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { toast } from "sonner";

vi.mock("sonner", () => ({ toast: { error: vi.fn(), success: vi.fn() } }));

import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { StoreProvider, useStore } from "@/lib/store";
import type { AppState } from "@/lib/types";

const STORAGE_KEY = "leadhunter:v2";
const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), {
  status, headers: { "Content-Type": "application/json" },
});

function Probe() {
  const { state, sendChatWatch } = useStore();
  const selector = state.accounts
    .filter((a) => !(state.staleAccountIds ?? []).includes(a.id))
    .map((a) => a.name).join(",");
  return <div>
    {`${state.workingAsAll ? "Working as all" : state.activeAccountId}|${selector}|retained:${state.accounts.map((a) => a.name).join(",")}`}
    <button onClick={() => void sendChatWatch()}>watch</button>
  </div>;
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
      ],
      sources: [], posts: [], leads: [], activity: [], threads: [],
      chatMessages: [], settings: createDefaultSettings(),
      activeAccountId: "acc-b37fe7d3", defaultAccountId: "acc-b37fe7d3",
      workingAsAll: true,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    const watchAccounts: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.endsWith("/agent/agents")) return json({
        multiAgent: true, backend: "bitbrowser",
        agents: ["acc-1", "acc-2"].map((accountId, i) => ({
          accountId, accountName: i ? "BT2" : "BT1",
          facebookName: i ? "Second Person" : "Jerrell Corkery",
          accountStatus: "active", accountCreatedAt: "2026-12-07T00:00:00.000Z",
          profileId: `p${i}`, port: 8001 + i,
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
    expect(await screen.findByText(
      "Working as all|BT1,BT2|retained:Master,BT1,BT2")).toBeTruthy();
  });

  it("suppresses transient busy watcher toast on refresh and retries silently", async () => {
    vi.mocked(toast.error).mockClear();
    const seed: AppState = {
      ...createSeedState(),
      accounts: [
        { id: "acc-2", name: "BT2", facebookName: "Second Person", status: "active", createdAt: "2026-12-07T00:00:00.000Z", facebookCreatedAt: null },
      ],
      sources: [], posts: [], leads: [], activity: [], threads: [],
      chatMessages: [], settings: createDefaultSettings(),
      activeAccountId: "acc-2", defaultAccountId: "acc-2", workingAsAll: false,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    let watches = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      const path = String(url);
      if (path.endsWith("/chat/watch")) {
        watches += 1;
        if (watches === 1) return json({
          detail: "The agent is busy and did not answer this request — work may already be running. Check Agents/Data Sourcing before retrying.",
        }, 503);
        return json({ watching: true, threads: 0 });
      }
      if (path.endsWith("/agent/agents")) return json({
        multiAgent: true, backend: "bitbrowser",
        agents: [{
          accountId: "acc-2", accountName: "BT2", facebookName: "Second Person",
          profileId: "p2", port: 8002, role: "sidecar", status: "running",
          activity: { state: "idle", detail: "", watching: true },
          browser: "alive", sendsToday: 0, lastError: null,
          startedAt: null, logFile: "", stableMode: null,
        }],
      });
      return json({});
    }));
    render(<StoreProvider><Probe /></StoreProvider>);
    const button = await screen.findByRole("button", { name: "watch" });
    fireEvent.click(button);
    await vi.waitFor(() => expect(watches).toBeGreaterThanOrEqual(1));
    expect(toast.error).not.toHaveBeenCalledWith(
      expect.stringContaining("Chat watcher failed"));
  });
});

describe("BT3 onboarding", () => {
  it("does not arm watcher or toast busy for unlinked BT3", async () => {
    vi.mocked(toast.error).mockClear();
    const seed: AppState = {
      ...createSeedState(),
      accounts: ["BT1", "BT2", "BT3"].map((name, i) => ({
        id: `acc-${i + 1}`, name, facebookName: name, status: "active" as const,
        createdAt: "2026-12-09T00:00:00.000Z", facebookCreatedAt: null,
      })),
      sources: [], posts: [], leads: [], activity: [], threads: [],
      chatMessages: [], settings: createDefaultSettings(),
      activeAccountId: "acc-3", defaultAccountId: "acc-1", workingAsAll: true,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    const watchAccounts: string[] = [];
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.endsWith("/agent/agents")) return json({
        multiAgent: true, backend: "bitbrowser",
        agents: ["acc-1", "acc-2"].map((accountId, i) => ({
          accountId, accountName: i ? "BT2" : "BT1", facebookName: "",
          profileId: `p${i}`, port: 8001 + i, role: i ? "sidecar" : "hub",
          status: "running", activity: { state: "idle", detail: "", watching: true },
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
    fireEvent.click(await screen.findByRole("button", { name: "watch" }));
    await vi.waitFor(() => expect(watchAccounts).toContain("acc-2"));
    expect(watchAccounts).not.toContain("acc-3");
    expect(toast.error).not.toHaveBeenCalledWith(
      expect.stringContaining("Chat watcher failed"));
  });
});

describe("delayed watcher busy toast", () => {
  it("never toasts busy re-arm when BT1/BT2/BT3 already watching 3/3", async () => {
    vi.mocked(toast.error).mockClear();
    const seed: AppState = {
      ...createSeedState(),
      accounts: ["BT1", "BT2", "BT3"].map((name, i) => ({
        id: `acc-${i + 1}`, name, facebookName: name, status: "active" as const,
        createdAt: "2026-12-09T00:00:00.000Z", facebookCreatedAt: null,
      })),
      sources: [], posts: [], leads: [], activity: [], threads: [],
      chatMessages: [], settings: createDefaultSettings(),
      activeAccountId: "acc-1", defaultAccountId: "acc-1", workingAsAll: true,
    };
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed));
    let watches = 0;
    vi.stubGlobal("fetch", vi.fn(async (url: string, init?: RequestInit) => {
      const path = String(url);
      if (path.endsWith("/agent/agents")) return json({
        multiAgent: true, backend: "bitbrowser",
        agents: ["acc-1", "acc-2", "acc-3"].map((accountId, i) => ({
          accountId, accountName: `BT${i + 1}`, facebookName: `BT${i + 1}`,
          profileId: `p${i}`, port: 8001 + i, role: i ? "sidecar" : "hub",
          status: "running", activity: { state: "idle", detail: "", watching: true },
          browser: "alive", sendsToday: 0, lastError: null,
          startedAt: null, logFile: "", stableMode: null,
        })),
      });
      if (path.endsWith("/chat/watch")) {
        watches += 1;
        const accountId = JSON.parse(String(init?.body)).accountId;
        if (accountId !== "acc-3") return json({
          detail: "The agent is busy and did not answer this request — work may already be running. Check Agents/Data Sourcing before retrying.",
        }, 503);
        return json({ watching: true, threads: 0 });
      }
      return json({});
    }));
    render(<StoreProvider><Probe /></StoreProvider>);
    const button = await screen.findByRole("button", { name: "watch" });
    // Three re-arms = old delayed-toast threshold (initial + retries).
    for (let round = 1; round <= 3; round += 1) {
      fireEvent.click(button);
      await vi.waitFor(() => expect(watches).toBeGreaterThanOrEqual(round * 3));
    }
    expect(toast.error).not.toHaveBeenCalledWith(
      expect.stringContaining("Chat watcher failed"));
  });
});
