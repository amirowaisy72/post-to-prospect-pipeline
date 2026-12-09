import { afterEach, describe, expect, it, vi } from "vitest";

import type { CentralRun } from "@/lib/chat-client";
import {
  centralAccountDisplayStatus,
  centralCounts,
  centralIsActive,
  centralPause,
  centralPauseAll,
  centralResumeAll,
  centralStopAll,
  centralRestart,
  centralResume,
  centralRunDisplayStatus,
  centralStop,
  orchestrationGet,
} from "@/lib/chat-client";

function run(overrides: Partial<CentralRun>): CentralRun {
  return {
    id: "run-1",
    kind: "sourcing",
    running: true,
    startedAt: "2026-12-08T00:00:00.000Z",
    finishedAt: null,
    accounts: [],
    ...overrides,
  };
}

const account = (status: string, detail = "", waitingFor?: string) => ({
  accountId: "acc-1",
  status,
  detail,
  jobId: null,
  runId: null,
  waitingFor: waitingFor ?? null,
});

describe("central display status", () => {
  it("shows BitBrowser reachability waits as waiting/retrying, never failed", () => {
    expect(
      centralAccountDisplayStatus(account("failed", "BitBrowser unreachable, will retry")),
    ).toBe("retrying-bitbrowser");
    expect(centralAccountDisplayStatus(account("waiting", "", "bitbrowser"))).toBe(
      "waiting-bitbrowser",
    );
    expect(
      centralAccountDisplayStatus(account("retrying", "BitBrowser connection refused")),
    ).toBe("retrying-bitbrowser");
    // A real failure stays a failure.
    expect(centralAccountDisplayStatus(account("failed", "Group not found"))).toBe("failed");
    expect(centralAccountDisplayStatus(account("done"))).toBe("done");
  });

  it("derives the overall status for older agents without a run status", () => {
    expect(
      centralRunDisplayStatus(
        run({
          accounts: [
            account("failed", "BitBrowser unreachable, will retry"),
            { ...account("queued"), accountId: "acc-2" },
          ],
        }),
      ),
    ).toBe("retrying-bitbrowser");
    expect(centralRunDisplayStatus(run({ accounts: [account("queued")] }))).toBe("queued");
    expect(
      centralRunDisplayStatus(
        run({ running: false, accounts: [account("done"), { ...account("skipped"), accountId: "acc-2" }] }),
      ),
    ).toBe("done");
    expect(centralRunDisplayStatus(run({ paused: true, running: false }))).toBe("paused");
    expect(centralRunDisplayStatus(undefined)).toBe("not-started");
  });

  it("treats queued/waiting/paused as active and stopped/done as finished", () => {
    expect(centralIsActive(run({ accounts: [account("queued")] }))).toBe(true);
    expect(centralIsActive(run({ status: "paused", running: false }))).toBe(true);
    expect(centralIsActive(run({ status: "stopped", running: false }))).toBe(false);
    expect(centralIsActive(run({ status: "done", running: false }))).toBe(false);
    expect(centralIsActive(undefined)).toBe(false);
  });

  it("Done + Stopped overrides stale Running; next-round rest reads Waiting", () => {
    const stale = run({
      running: true,
      status: "running",
      accounts: [account("done"), { ...account("stopped"), accountId: "acc-2" }],
    });
    expect(centralRunDisplayStatus(stale)).toBe("stopped");
    expect(centralIsActive(stale)).toBe(false);
    const resting = run({
      running: true,
      phase: "waiting-next-round",
      nextRoundAt: "2026-12-09T01:00:00.000Z",
      accounts: [account("done"), { ...account("stopped"), accountId: "acc-2" }],
    });
    expect(centralRunDisplayStatus(resting)).toBe("waiting");
    expect(centralIsActive(resting)).toBe(true);
    const admin = run({
      accounts: [account("waiting", "relaunch client in administrator mode", "bitbrowser-admin")],
    });
    expect(centralAccountDisplayStatus(admin.accounts[0]!)).toBe("waiting-admin");
    expect(centralRunDisplayStatus(admin)).toBe("waiting-admin");
    expect(centralRunDisplayStatus(run({ accounts: [account("started"), { ...account("stopped"), accountId: "acc-2" }] }))).toBe("stopped");
    for (const status of ["paused", "stopped", "done"]) {
      expect(centralAccountDisplayStatus(account(status, "run as administrator", "bitbrowser-admin"))).toBe(status);
    }
    const stalePaused = run({ paused: true, running: false, accounts: [account("done"), { ...account("stopped"), accountId: "acc-2" }] });
    expect(centralIsActive(stalePaused)).toBe(false);
    expect(centralRunDisplayStatus(stalePaused)).toBe("stopped");
    expect(centralCounts(stalePaused)).toMatchObject({ total: 2, done: 1, stopped: 1 });
  });

  it("counts waiting BitBrowser accounts as waiting, not failed", () => {
    const counts = centralCounts(
      run({
        accounts: [
          account("failed", "BitBrowser unreachable, will retry"),
          { ...account("queued"), accountId: "acc-2" },
          { ...account("done"), accountId: "acc-3" },
        ],
      }),
    );
    expect(counts).toMatchObject({ total: 3, waiting: 1, queued: 1, done: 1, failed: 0 });
  });
});

describe("central control client", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("calls the pause/resume/stop/restart and orchestration endpoints", async () => {
    const fetch = vi.fn(async (_url: string, _init?: RequestInit) =>
      new Response(JSON.stringify({ accounts: [] }), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    vi.stubGlobal("fetch", fetch);

    await centralPause("http://127.0.0.1:8001/", "sourcing");
    await centralResume("http://127.0.0.1:8001", "sourcing");
    await centralStop("http://127.0.0.1:8001", "hunting");
    await centralRestart("http://127.0.0.1:8001", "scraping");
    await orchestrationGet("http://127.0.0.1:8001");
    await centralPauseAll("http://127.0.0.1:8001");
    await centralResumeAll("http://127.0.0.1:8001");
    await centralStopAll("http://127.0.0.1:8001");

    const calls = fetch.mock.calls.map(([url, init]) => [
      String(url),
      (init as RequestInit | undefined)?.method ?? "GET",
    ]);
    expect(calls).toEqual([
      ["http://127.0.0.1:8001/agent/central/sourcing/pause", "POST"],
      ["http://127.0.0.1:8001/agent/central/sourcing/resume", "POST"],
      ["http://127.0.0.1:8001/agent/central/hunting/stop", "POST"],
      ["http://127.0.0.1:8001/agent/central/scraping/restart", "POST"],
      ["http://127.0.0.1:8001/agent/orchestration", "GET"],
      ["http://127.0.0.1:8001/agent/central/pause-all", "POST"],
      ["http://127.0.0.1:8001/agent/central/resume-all", "POST"],
      ["http://127.0.0.1:8001/agent/central/stop-all", "POST"],
    ]);
  });
});
