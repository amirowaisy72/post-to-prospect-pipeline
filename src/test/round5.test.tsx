import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { translateAgentText } from "@/lib/i18n-agent";
import {
  applyAudit,
  attentionLeads,
  auditItems,
  isOpenLead,
  mergeLiveThreads,
  personKey,
  planMoveToInbox,
  setNoFirstMessage,
  startNotStartedChats,
  type AuditPerson,
} from "@/lib/leadhunter-service";
import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;
const STORAGE_KEY = "leadhunter:v2";
const WRONG = "https://www.facebook.com/profile.php?id=100000000555";
const POST_TEXT = "Video viral nahi ho rahi please guide kar de";

const lead = (o: Partial<Lead> = {}): Lead => ({
  id: "lead-1", name: "Helper Person", profileUrl: WRONG, priority: "other", reason: "r", quotedComment: POST_TEXT,
  sourcePostId: "agent:p1", accountId: "acc-1", status: "new", quoteWhere: "comment",
  firstMessage: "Hi! I saw your comment about your video not going viral.", firstMessageState: "ready", ...o,
});

function seed(): AppState {
  return {
    ...createSeedState(),
    accounts: [{ id: "acc-1", name: "Master", facebookName: "Amir", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" }],
    leads: [lead()],
    threads: [
      { id: "t1", accountId: "acc-1", profileUrl: WRONG, profileName: "Helper Person", sourceType: "comment", sourceText: POST_TEXT,
        sourceUrl: "", shortlistNote: "", status: "active", channel: "messenger", createdAt: "2026-11-12T00:00:00.000Z" },
    ],
    chatMessages: [{ id: "a1", threadId: "t1", role: "agent", text: "Hi", createdAt: "2026-11-12T00:00:00.000Z", delivery: "sent" }],
    settings: createDefaultSettings(),
    activeAccountId: "acc-1",
    defaultAccountId: "acc-1",
  };
}

const flagged: AuditPerson = {
  personKey: "id:100000000555", name: "Helper Person", state: "flagged", reason: "Helper: only advises or answers someone else",
  quote: "Ap intizar kare", claimOk: false, claimedText: POST_TEXT,
};

describe("audit results in the app", () => {
  it("uses the same person key as the agent", () => {
    expect(personKey("https://www.facebook.com/groups/9/user/100000000555/")).toBe("id:100000000555");
    expect(personKey(WRONG)).toBe("id:100000000555");
    expect(personKey("https://www.facebook.com/Some.Name")).toBe("u:some.name");
    expect(personKey("https://www.facebook.com/groups/9/")).toBe("");
  });

  it("flags the lead and chat, keeps the old message aside and never starts them", () => {
    const next = applyAudit(seed(), [flagged]);
    expect(next.leads[0]).toMatchObject({ audit: { reason: flagged.reason }, firstMessageState: "none" });
    expect(next.leads[0]!.firstMessage).toBeUndefined();
    expect(next.leads[0]!.oldFirstMessage).toContain("not going viral");
    expect(next.threads[0]!.audit?.reason).toBe(flagged.reason);
    expect(next.leads).toHaveLength(1);
    expect(next.chatMessages).toHaveLength(1);
    expect(attentionLeads(next, "acc-1")).toHaveLength(1);
    expect(isOpenLead({ ...next, threads: [] }, next.leads[0]!)).toBe(false);
    expect(planMoveToInbox({ ...next, threads: [] }, "acc-1").eligible).toHaveLength(0);
    const waiting = { ...next, threads: [{ ...next.threads[0]!, status: "not-started" as const }] };
    expect(startNotStartedChats(waiting, ["t1"], "messenger", () => "m", "now").started).toHaveLength(0);
    expect(applyAudit(next, [flagged])).toBe(next); // nothing new: same state
  });

  it("a dismissed flag brings the lead back and rewrites its message", () => {
    const back = applyAudit(applyAudit(seed(), [flagged]), [{ ...flagged, state: "dismissed", claimOk: true }]);
    expect(back.leads[0]!.audit).toBeUndefined();
    expect(back.leads[0]!.firstMessageState).toBe("pending");
    expect(back.threads[0]!.audit).toBeUndefined();
  });

  it("replaces a quote someone else wrote with the person's own words", () => {
    const next = applyAudit(seed(), [{ ...flagged, state: "ok", quote: "I need a video tool" }]);
    expect(next.leads[0]).toMatchObject({ quotedComment: "I need a video tool", firstMessageState: "pending" });
    expect(next.leads[0]!.firstMessage).toBeUndefined();
  });

  it("sends only the leads the agent has not seen", () => {
    expect(auditItems(seed(), new Set())).toHaveLength(1);
    expect(auditItems(seed(), new Set(["id:100000000555"]))).toHaveLength(0);
  });

  it("no stated need = no first message", () => {
    const s = { ...seed(), leads: [lead({ firstMessageState: "pending" })] };
    const next = setNoFirstMessage(s, "lead-1", "Their own words do not state a need");
    expect(next.leads[0]!.firstMessageState).toBe("none");
    expect(next.leads[0]!.firstMessage).toBeUndefined();
  });

  it("Done - not a fit arrives from the agent once; reopening by hand stays", () => {
    const live = [{ threadId: "t1", status: "done", outcome: "not-a-fit", messages: [] }];
    const done = mergeLiveThreads(seed(), live);
    expect(done.threads[0]).toMatchObject({ status: "done", outcome: "not-a-fit" });
    const reopened = { ...done, threads: [{ ...done.threads[0]!, status: "active" as const }] };
    expect(mergeLiveThreads(reopened, live).threads[0]!.status).toBe("active");
  });

  it("translates the new agent lines", () => {
    expect(translateAgentText("Done - not a fit: polite goodbye sent, no pitch", "zh")).toContain("不合适");
    expect(translateAgentText("Wrong lead (auto-audit): helper", "zh")).toContain("错误线索");
  });
});

describe("Inbox: review and attention", () => {
  const calls: { url: string; body: string }[] = [];
  const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
  beforeEach(() => {
    calls.length = 0;
    window.localStorage.clear();
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(seed()));
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init?: RequestInit) => {
        const u = String(url);
        calls.push({ url: u, body: String(init?.body ?? "") });
        if (u.includes("/health")) return json({ chat: { watching: true, threads: 1 } });
        if (u.includes("/chat/watch")) return json({ watching: true, threads: 1 });
        if (u.includes("/chat/threads"))
          return json({
            watching: true,
            stopped: false,
            threads: [
              {
                threadId: "t1", status: "active", messages: [], audit: null,
                review: { draft: "Could you tell me more?", reason: "The intent is not clear", intent: "unclear", close: false },
                events: [{ id: "e1", kind: "retry", text: "Problem (x) - trying again automatically", createdAt: "2026-11-12T01:00:00Z", resolved: true }],
              },
            ],
          });
        if (u.endsWith("/chat/draft/approve")) return json({ ok: true });
        if (u.includes("/chat/limits")) return json({ paused: false, until: null, reason: "", queued: 0, newChatsToday: 0, commentsToday: 0 });
        throw new TypeError("not faked");
      }),
    );
  });
  afterEach(() => vi.unstubAllGlobals());

  it("shows the draft that needs review, dims resolved lines and approves with one click", async () => {
    const router = createRouter({ routeTree, context: { queryClient: new QueryClient() }, history: createMemoryHistory({ initialEntries: ["/inbox"] }) });
    await router.load();
    render(<RouterProvider router={router} />);
    fireEvent.click(await screen.findByRole("tab", { name: /Needs attention · 0|Needs attention · 1/ }, { timeout: 5000 }));
    fireEvent.click(await screen.findByText("Helper Person", {}, { timeout: 8000 }));
    expect(await screen.findByDisplayValue("Could you tell me more?", {}, { timeout: 8000 })).toBeInTheDocument();
    expect(screen.getByText(/resolved/)).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Approve and send/ }));
    await waitFor(() => expect(calls.some((c) => c.url.endsWith("/chat/draft/approve") && c.body.includes("Could you tell me more?"))).toBe(true));
    const watch = calls.find((c) => c.url.includes("/chat/watch"));
    expect(watch?.body).toContain('"reviewReplies":true');
  }, 20000);
});
