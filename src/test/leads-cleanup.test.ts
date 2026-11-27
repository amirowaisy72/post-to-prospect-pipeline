import { describe, expect, it } from "vitest";

import {
  FIRST_MESSAGE_VERSION,
  addLeads,
  createAccount,
  createChatThread,
  firstMessageIsStale,
  inboxLeads,
  isOpenLead,
  markStaleFirstMessages,
  setLeadFirstMessage,
  requestLeadFirstMessage,
} from "@/lib/leadhunter-service";
import { createSeedState } from "@/lib/seed";
import type { AppState, Lead } from "@/lib/types";

const NOW = "2026-11-12T00:00:00.000Z";
const lead = (i: number, over: Partial<Lead> = {}): Lead => ({
  id: `lead-${i}`,
  name: `Person ${i}`,
  profileUrl: `https://www.facebook.com/person${i}`,
  priority: "other",
  reason: "Match",
  quotedComment: "I need help",
  sourcePostId: "agent:p",
  accountId: "acc-1",
  status: "new",
  firstMessage: "Hi! I can help you with that. What do you need?",
  firstMessageState: "ready",
  firstMessageVersion: FIRST_MESSAGE_VERSION,
  ...over,
});
function base(leads: Lead[]): AppState {
  const acc = createAccount(createSeedState(), { name: "M", facebookName: "A", facebookCreatedAt: "2020-01-01" }, "acc-1", NOW);
  if (!acc.ok) throw new Error("account");
  return addLeads(acc.value, leads, "acc-1", 1, NOW).state;
}

describe("leads in the Inbox are hidden from the main list", () => {
  it("splits leads by whether a chat exists and keeps their data", () => {
    let s = base([lead(1), lead(2)]);
    const r = createChatThread(
      s,
      { id: "t1", profileUrl: "https://www.facebook.com/person1", profileName: "Person 1", sourceType: "comment", sourceText: "x", sourceUrl: "", shortlistNote: "" },
      "acc-1",
      "m1",
      NOW,
    );
    if (!r.ok) throw new Error("thread");
    s = r.value.state;
    expect(s.leads.filter((l) => isOpenLead(s, l)).map((l) => l.id)).toEqual(["lead-2"]);
    expect(inboxLeads(s, "acc-1").map((l) => l.id)).toEqual(["lead-1"]);
    expect(s.leads).toHaveLength(2); // nothing deleted
  });
});

describe("opening message regenerated before chat start when from an older prompt", () => {
  it("current version and hand-edited messages are never stale", () => {
    expect(firstMessageIsStale(lead(1))).toBe(false);
    expect(firstMessageIsStale(lead(1, { firstMessageVersion: "fm1" }))).toBe(true);
    expect(firstMessageIsStale(lead(1, { firstMessageVersion: "fm1", firstMessageEdited: true }))).toBe(false);
  });
  it("a message from before versions existed is written again (only your own edit is kept)", () => {
    const legacy = (over: Partial<Lead> = {}): Lead => {
      const { firstMessageVersion: _v, ...rest } = lead(1, over);
      return rest;
    };
    expect(firstMessageIsStale(legacy())).toBe(true);
    expect(firstMessageIsStale(legacy({ firstMessageEdited: true }))).toBe(false); // your edit: left alone
    expect(firstMessageIsStale(legacy({ firstMessageState: "fallback" }))).toBe(true);
    expect(firstMessageIsStale(legacy({ firstMessage: "Wondering what you think are some common reasons and tips?" }))).toBe(true);
  });
  it("marks only stale open leads of the account as pending", () => {
    const s = base([lead(1, { firstMessageVersion: "fm1" }), lead(2), lead(3, { firstMessageVersion: "fm1", firstMessageEdited: true })]);
    const r = markStaleFirstMessages(s, "acc-1");
    expect(r.count).toBe(1);
    expect(r.state.leads.map((l) => l.firstMessageState)).toEqual(["pending", "ready", "ready"]);
  });
  it("an edit sticks; an AI rewrite never overwrites an edited message; Write with AI clears the flag", () => {
    let s = base([lead(1, { firstMessageVersion: "fm1" })]);
    s = setLeadFirstMessage(s, "lead-1", "My own words", "ready", false, { edited: true });
    expect(s.leads[0]!.firstMessageEdited).toBe(true);
    expect(firstMessageIsStale(s.leads[0]!)).toBe(false);
    s = requestLeadFirstMessage(s, "lead-1");
    expect(s.leads[0]!.firstMessageEdited).toBeUndefined();
    s = setLeadFirstMessage(s, "lead-1", "New AI text", "ready", true, { version: FIRST_MESSAGE_VERSION });
    expect(s.leads[0]!.firstMessage).toBe("New AI text");
    expect(s.leads[0]!.firstMessageVersion).toBe(FIRST_MESSAGE_VERSION);
  });
});
