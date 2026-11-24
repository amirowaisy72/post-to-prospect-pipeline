import { describe, expect, it } from "vitest";

import {
  addLeads,
  createAccount,
  createChatThread,
  createLeadChats,
  leadHasChat,
  planLeadChats,
  removeLead,
} from "@/lib/leadhunter-service";
import { createSeedState } from "@/lib/seed";
import type { AppState, Lead } from "@/lib/types";

const NOW = "2026-11-12T00:00:00.000Z";
let n = 0;
const newId = (p: string) => `${p}-${++n}`;

const lead = (i: number, over: Partial<Lead> = {}): Lead => ({
  id: `lead-${i}`,
  name: `Person ${i}`,
  profileUrl: `https://www.facebook.com/person${i}`,
  priority: "other",
  reason: "Match",
  quotedComment: `I need help with youtube ${i}`,
  sourcePostId: "agent:p",
  sourcePostUrl: "https://www.facebook.com/groups/1/posts/1",
  accountId: "acc-1",
  status: "new",
  quoteWhere: "comment",
  firstMessage: `Hi Person ${i}! I read your comment.`,
  firstMessageState: "ready",
  ...over,
});

function base(leads: Lead[]): AppState {
  const acc = createAccount(createSeedState(), { name: "Master", facebookName: "Amir", facebookCreatedAt: "2020-01-01" }, "acc-1", NOW);
  if (!acc.ok) throw new Error("account");
  return addLeads(acc.value, leads, "acc-1", 1, NOW).state;
}

describe("Select All To Initiate Chat - plan", () => {
  it("takes every lead without a chat that has its message", () => {
    const plan = planLeadChats(base([lead(1), lead(2)]), "acc-1");
    expect(plan.eligible.map((l) => l.id).sort()).toEqual(["lead-1", "lead-2"]);
  });

  it("skips leads still waiting for their message, rejected and completed ones", () => {
    const plan = planLeadChats(
      base([
        lead(1),
        lead(2, { firstMessageState: "pending", firstMessage: "" }),
        lead(3, { status: "rejected" }),
        lead(4, { status: "completed" }),
      ]),
      "acc-1",
    );
    expect(plan.eligible.map((l) => l.id)).toEqual(["lead-1"]);
    expect(plan.waitingForMessage).toBe(1);
  });

  it("never starts a second chat with someone who already has one (even a finished one)", () => {
    let s = base([lead(1), lead(2)]);
    const r = createChatThread(
      s,
      { id: "t1", profileUrl: "https://www.facebook.com/person1", profileName: "Person 1", sourceType: "comment", sourceText: "x", sourceUrl: "", shortlistNote: "" },
      "acc-1",
      "m1",
      NOW,
    );
    if (!r.ok) throw new Error("thread");
    s = { ...r.value.state, threads: r.value.state.threads.map((t) => ({ ...t, status: "done" as const })) };
    const plan = planLeadChats(s, "acc-1");
    expect(plan.eligible.map((l) => l.id)).toEqual(["lead-2"]);
    expect(plan.alreadyChatted).toBe(1);
    expect(leadHasChat(s, s.leads.find((l) => l.id === "lead-1")!)).toBe(true);
  });

  it("only this account's leads", () => {
    const plan = planLeadChats(base([lead(1, { accountId: "acc-9" })]), "acc-1");
    expect(plan.eligible).toHaveLength(0);
  });

  it("skips a lead without a usable profile link", () => {
    const plan = planLeadChats(base([lead(1, { profileUrl: "https://example.com/x" })]), "acc-1");
    expect(plan.badLink).toBe(1);
    expect(plan.eligible).toHaveLength(0);
  });
});

describe("createLeadChats", () => {
  it("creates one thread per lead with the lead's own message, pending delivery", () => {
    const s = base([lead(1), lead(2)]);
    const plan = planLeadChats(s, "acc-1");
    const made = createLeadChats(s, "acc-1", plan.eligible, newId, NOW);
    expect(made.started).toHaveLength(2);
    expect(made.state.threads).toHaveLength(2);
    const t = made.started[0]!;
    const msg = made.state.chatMessages.find((m) => m.id === t.messageId)!;
    expect(msg.text).toBe(t.lead.firstMessage);
    expect(msg.delivery).toBe("pending-messenger");
    expect(t.thread.sourceText).toBe(t.lead.quotedComment);
    // running the plan again finds nothing left
    expect(planLeadChats(made.state, "acc-1").eligible).toHaveLength(0);
  });
});

describe("Remove", () => {
  it("removes a wrongly picked lead", () => {
    const s = removeLead(base([lead(1), lead(2)]), "lead-1");
    expect(s.leads.map((l) => l.id)).toEqual(["lead-2"]);
  });

  it("keeps a lead that already has a chat", () => {
    const s = base([lead(1)]);
    const made = createLeadChats(s, "acc-1", planLeadChats(s, "acc-1").eligible, newId, NOW);
    expect(removeLead(made.state, "lead-1")).toBe(made.state);
  });
});
