import { QueryClient } from "@tanstack/react-query";
import { createMemoryHistory, createRouter, RouterProvider } from "@tanstack/react-router";
import { fireEvent, render, screen } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";

import { toLead } from "@/components/analysis-bits";
import type { AnalysisMatch } from "@/lib/analysis-client";
import {
  applyAudit,
  auditItems,
  cancelUnsent,
  cleanOldTexts,
  firstMessageReady,
  forbiddenText,
  mergeChatScript,
  mergeLiveThreads,
  setFirstMessageFailed,
  startNotStartedChats,
  FIRST_MESSAGE_VERSION,
  type AuditPerson,
} from "@/lib/leadhunter-service";
import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { routeTree } from "@/routeTree.gen";
import type { AppState, ChatScript, Lead } from "@/lib/types";

(routeTree as unknown as { options: Record<string, unknown> }).options["shellComponent"] = undefined;

const URL_ = "https://www.facebook.com/profile.php?id=100076881220678";
const TEXT = "Video viral nahi ho rahi kya wajah ho sakti hai please guide kar de";
const OLD =
  "Hi Sidra Mushtaq! I read your post where you said “Video viral nahi ho rahi”. I'm Amir, I help people take their first steps in investing safely, with a simple plan and no pressure.";
const GOOD = "Hi Sidra! I saw your post asking why your video is not going viral. I can help you with that.";

const lead = (o: Partial<Lead> = {}): Lead => ({
  id: "lead-1", name: "Sidra Mushtaq", profileUrl: URL_, priority: "other", reason: "Match 90%", quotedComment: TEXT,
  sourcePostId: "agent:p1", accountId: "acc-1", status: "new", quoteWhere: "post", ...o,
});

const state = (o: Partial<Lead> = {}): AppState => ({
  ...createSeedState(),
  accounts: [{ id: "acc-1", name: "Master", facebookName: "Amir", status: "active", createdAt: "2026-11-12T00:00:00.000Z", facebookCreatedAt: "2020-01-01" }],
  leads: [lead(o)],
  threads: [{ id: "t1", accountId: "acc-1", profileUrl: URL_, profileName: "Sidra Mushtaq", sourceType: "post", sourceText: TEXT,
    sourceUrl: "", shortlistNote: "", status: "not-started", createdAt: "2026-11-12T00:00:00.000Z" }],
  settings: createDefaultSettings(),
  activeAccountId: "acc-1",
  defaultAccountId: "acc-1",
});

const send = (s: AppState) => startNotStartedChats(s, ["t1"], "messenger", () => "m1", "2026-11-27T00:00:00.000Z");
const flagged: AuditPerson = { personKey: "id:100076881220678", name: "Sidra", state: "flagged", reason: "Verification said no. Helper", quote: TEXT, claimOk: true, claimedText: TEXT };

describe("no template, ever", () => {
  it("drops the retired template and self-introduction from saved scripts", () => {
    const script = mergeChatScript({
      firstMessageTemplate: "Hi {name}!", introduction: "first steps in investing", tone: "Warm",
      goal: "Convince the client that a simple, safe first step in investing is worth taking.",
    } as unknown as ChatScript);
    expect(Object.keys(script).sort()).toEqual(["goal", "rules", "tone"]);
    expect(script.tone).toBe("Warm");
    expect(script.goal).not.toMatch(/investing/);
  });
  it("recognises the old template and audit reasons", () => {
    expect(forbiddenText(OLD)).toBe(true);
    expect(forbiddenText("Verification said no. Helper")).toBe(true);
    expect(forbiddenText(GOOD)).toBe(false);
  });
  it("without a current message nothing is sent: it is prepared first", () => {
    for (const o of [{}, { firstMessage: OLD, firstMessageState: "ready" as const, firstMessageEdited: true },
      { firstMessage: GOOD, firstMessageState: "ready" as const, firstMessageVersion: "fm5" }]) {
      const r = send(state(o));
      expect(r.started).toHaveLength(0);
      expect(r.preparing).toBe(1);
      expect(r.state.leads[0]!.firstMessageState).toBe("pending");
      expect(r.state.threads[0]!.status).toBe("not-started");
      expect(r.state.chatMessages).toHaveLength(0);
    }
  });
  it("sends exactly the shown text and says who wrote it", () => {
    const ai = send(state({ firstMessage: GOOD, firstMessageState: "ready", firstMessageVersion: FIRST_MESSAGE_VERSION }));
    expect(ai.state.chatMessages[0]).toMatchObject({ text: GOOD, origin: "ai", promptVersion: FIRST_MESSAGE_VERSION });
    const mine = send(state({ firstMessage: "Salam Sidra", firstMessageState: "ready", firstMessageEdited: true }));
    expect(mine.state.chatMessages[0]).toMatchObject({ text: "Salam Sidra", origin: "hand" });
  });
  it("a message the AI could not write stays empty", () => {
    const s = setFirstMessageFailed(state({ firstMessageState: "pending" }), "lead-1", "no usable message");
    expect(s.leads[0]!.firstMessage).toBeUndefined();
    expect(firstMessageReady(s.leads[0])).toBe(false);
  });
});

describe("Sidra: the audit reason is never the message", () => {
  it("flag, then good lead: the message is prepared again, never taken from the reason", () => {
    const bad = applyAudit(state({ firstMessage: GOOD, firstMessageState: "ready" }), [flagged]);
    expect(bad.leads[0]!.firstMessage).toBeUndefined();
    expect(bad.leads[0]!.noMessageReason).toBeUndefined();
    expect(bad.leads[0]!.audit!.reason).toBe(flagged.reason);
    const back = applyAudit(bad, [{ ...flagged, state: "dismissed", manual: "good" }]);
    expect(back.leads[0]!.firstMessageState).toBe("pending");
    expect(send(back).started).toHaveLength(0);
  });
  it("repairs saved data: reason or template as a message is moved away, unsent chats are Not started", () => {
    const s = state({ firstMessage: "Verification said no. Helper", firstMessageState: "ready" });
    s.threads[0] = { ...s.threads[0]!, status: "active", channel: "messenger" };
    s.chatMessages = [{ id: "m1", threadId: "t1", role: "agent", text: OLD, createdAt: "x", delivery: "pending-messenger" }];
    const clean = cleanOldTexts(s);
    expect(clean.leads[0]!.firstMessage).toBeUndefined();
    expect(clean.leads[0]!.firstMessageState).toBe("pending");
    expect(clean.chatMessages).toHaveLength(0);
    expect(clean.threads[0]!.status).toBe("not-started");
    const sent = { ...s, chatMessages: [{ ...s.chatMessages[0]!, delivery: "sent" as const }] };
    expect(cleanOldTexts(sent).chatMessages).toHaveLength(1); // history stays
  });
});

describe("Stop / Cancel", () => {
  const queued = () => send(state({ firstMessage: GOOD, firstMessageState: "ready", firstMessageVersion: FIRST_MESSAGE_VERSION })).state;
  it("a queued first message goes back to Not started", () => {
    const s = cancelUnsent(queued());
    expect(s.threads[0]!.status).toBe("not-started");
    expect(s.chatMessages).toHaveLength(0);
  });
  it("one being typed is left to the agent", () => {
    const s = queued();
    s.chatMessages = [{ ...s.chatMessages[0]!, sendStage: "typing message" }];
    expect(cancelUnsent(s)).toEqual(s);
  });
  it("follows the agent when it takes a message back, with the reason", () => {
    const next = mergeLiveThreads(queued(), [{ threadId: "t1", status: "not-started", messages: [], removedMessageIds: ["m1"], hold: "This is the old template" }]);
    expect(next.threads[0]).toMatchObject({ status: "not-started", hold: "This is the old template" });
    expect(next.chatMessages).toHaveLength(0);
  });
});

describe("one verdict per person", () => {
  it("a lead remembers its query and the audit receives it", () => {
    const m = { personKey: "k", name: "S", profileUrl: URL_, quote: TEXT, where: "post", score: 90, reason: "r", postId: "p", postUrl: "u", postTitle: "t" } as unknown as AnalysisMatch;
    const l = toLead(m, "acc-1", "People who want to grow");
    expect(auditItems({ ...state(), leads: [l] }, new Set())[0]).toMatchObject({ criteria: "People who want to grow" });
  });
});

describe("AI Analysis results page", () => {
  const match = (key: string, name: string, extra: Record<string, unknown> = {}) => ({
    personKey: key, name, profileUrl: `https://www.facebook.com/${key}`, score: 90, bonus: 0, combined: 90, role: "poster", reason: `reason of ${name}`,
    quote: "q", where: "post", postId: "p", postUrl: "https://www.facebook.com/groups/1/posts/1/", postTitle: "t",
    lastActiveAt: null, activityCount: 1, who: "seeker", foundAt: new Date().toISOString(), ...extra,
  });
  const run = {
    id: "r1", accountId: "acc-1", status: "done", createdAt: "2026-11-27T00:00:00Z", finishedAt: null, criteria: "Query", quantity: 20,
    provider: "ollama", model: "qwen2.5:3b", sourceIds: [], error: null, matchCount: 1, rejectedCount: 2, live: false,
    progress: { message: "Complete: 3 matching people found.", verifyModel: "llama3.1:8b" },
    matches: [match("a", "Kept Person")],
    rejected: [match("b", "Refused One", { rejectedBy: "second-check" }), match("c", "Refused Two", { rejectedBy: "audit" })],
  };

  it("shows one set of numbers in the header and the filters", async () => {
    window.localStorage.clear();
    window.localStorage.setItem("leadhunter:v2", JSON.stringify(state()));
    const json = (body: unknown) => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } });
    vi.stubGlobal("fetch", vi.fn(async (url: string) => {
      const u = String(url);
      if (u.includes("/analysis/runs?")) return json({ runs: [run] });
      if (u.endsWith("/analysis/runs/r1")) return json({ run });
      if (u.includes("/analysis/feedback")) return json({ labels: {} });
      throw new TypeError("not faked");
    }));
    const router = createRouter({ routeTree, context: { queryClient: new QueryClient() }, history: createMemoryHistory({ initialEntries: ["/analysis/r1"] }) });
    await router.load();
    render(<RouterProvider router={router} />);
    expect(await screen.findByText("1 matches, 2 rejected by the checks", {}, { timeout: 8000 })).toBeInTheDocument();
    expect(screen.queryByText(/3 matching people/)).toBeNull();
    expect(screen.getByRole("button", { name: /Matches \(1\)/ })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /New today \(\s*1\)/ })).toBeInTheDocument();
    expect(screen.getByText("Kept Person")).toBeInTheDocument();
    expect(screen.queryByText("Refused One")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: /Rejected by checks \(2\)/ }));
    expect(screen.getByText("Refused One")).toBeInTheDocument();
    expect(screen.getByText("reason of Refused Two")).toBeInTheDocument();
    expect(screen.getAllByRole("button", { name: "Good lead" })).toHaveLength(2);
    expect(screen.getAllByRole("button", { name: "Not a lead" })).toHaveLength(2);
    vi.unstubAllGlobals();
  }, 20000);
});
