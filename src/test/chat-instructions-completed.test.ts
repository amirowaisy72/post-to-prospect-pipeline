import { describe, expect, it } from "vitest";

import {
  addLeads,
  createAccount,
  createChatThread,
  createLeadChats,
  mergeLiveThreads,
  planLeadChats,
  setLeadInstructions,
  setThreadInstructions,
  setThreadStatus,
} from "@/lib/leadhunter-service";
import { createSeedState } from "@/lib/seed";
import type { AppState, Lead } from "@/lib/types";

const NOW = "2026-11-12T00:00:00.000Z";

const lead = (over: Partial<Lead> = {}): Lead => ({
  id: "lead-1",
  name: "Sana Mirza",
  profileUrl: "https://www.facebook.com/sana.mirza",
  priority: "other",
  reason: "Match",
  quotedComment: "where do I start?",
  sourcePostId: "agent:p",
  accountId: "acc-1",
  status: "new",
  quoteWhere: "comment",
  firstMessage: "Hi Sana!",
  firstMessageState: "ready",
  ...over,
});

function base(l: Lead = lead()): AppState {
  const acc = createAccount(
    createSeedState(),
    { name: "Master", facebookName: "Amir", facebookCreatedAt: "2020-01-01" },
    "acc-1",
    NOW,
  );
  if (!acc.ok) throw new Error("account");
  return addLeads(acc.value, [l], "acc-1", 1, NOW).state;
}

function withChat(l: Lead = lead()): AppState {
  const r = createChatThread(
    base(l),
    {
      id: "thread-1",
      profileUrl: l.profileUrl,
      profileName: l.name,
      sourceType: "comment",
      sourceText: "x",
      sourceUrl: "",
      shortlistNote: "",
      firstMessageText: "Hi Sana, I can help with that. What have you tried?",
    },
    "acc-1",
    "msg-1",
    NOW,
  );
  if (!r.ok) throw new Error("thread");
  return r.value.state;
}

describe("per-chat instructions", () => {
  it("saves what to talk about and the end goal on the chat", () => {
    const s = setThreadInstructions(withChat(), "thread-1", {
      topic: " the free guide ",
      endGoal: "joins the group",
    });
    expect(s.threads[0]!.topic).toBe("the free guide");
    expect(s.threads[0]!.endGoal).toBe("joins the group");
  });

  it("clearing removes them, and an unchanged save keeps the same state", () => {
    const set = setThreadInstructions(withChat(), "thread-1", { topic: "a", endGoal: "b" });
    expect(setThreadInstructions(set, "thread-1", { topic: "a", endGoal: "b" })).toBe(set);
    const cleared = setThreadInstructions(set, "thread-1", { topic: "", endGoal: "" });
    expect(cleared.threads[0]!.topic).toBeUndefined();
    expect(cleared.threads[0]!.endGoal).toBeUndefined();
  });

  it("instructions on a lead travel to its chat when the chat starts", () => {
    const s = base(lead({ chatTopic: "the free guide", chatEndGoal: "joins the group" }));
    const made = createLeadChats(s, "acc-1", planLeadChats(s, "acc-1").eligible, (p) => `${p}-x`, NOW);
    expect(made.started[0]!.thread.topic).toBe("the free guide");
    expect(made.started[0]!.thread.endGoal).toBe("joins the group");
  });

  it("lead instructions can be set and cleared", () => {
    const set = setLeadInstructions(base(), "lead-1", { topic: "t", endGoal: "g" });
    expect(set.leads[0]!.chatTopic).toBe("t");
    const cleared = setLeadInstructions(set, "lead-1", { topic: "", endGoal: "" });
    expect(cleared.leads[0]!.chatEndGoal).toBeUndefined();
  });
});

describe("Completed", () => {
  it("completing a chat makes its lead Completed too; reopening puts it back to New", () => {
    const done = setThreadStatus(withChat(), "thread-1", "completed");
    expect(done.threads[0]!.status).toBe("completed");
    expect(done.leads[0]!.status).toBe("completed");
    const back = setThreadStatus(done, "thread-1", "active");
    expect(back.threads[0]!.status).toBe("active");
    expect(back.leads[0]!.status).toBe("new");
  });

  it("the agent declaring a chat completed completes it here (and only once)", () => {
    const live = [{ threadId: "thread-1", status: "completed", messages: [] }];
    const once = mergeLiveThreads(withChat(), live);
    expect(once.threads[0]!.status).toBe("completed");
    expect(once.leads[0]!.status).toBe("completed");
    expect(mergeLiveThreads(once, live)).toBe(once); // nothing changes the second time
  });

  it("an active live chat does not change anything", () => {
    const s = withChat();
    expect(mergeLiveThreads(s, [{ threadId: "thread-1", status: "active", messages: [] }])).toBe(s);
  });

  it("completed leads are never started again from Leads", () => {
    const s = base(lead({ status: "completed" }));
    expect(planLeadChats(s, "acc-1").eligible).toHaveLength(0);
  });
});
