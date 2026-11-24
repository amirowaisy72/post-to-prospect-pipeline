import { describe, expect, it } from "vitest";

import { addLeads, requestLeadFirstMessage, setLeadFirstMessage } from "@/lib/leadhunter-service";
import { createSeedState } from "@/lib/seed";
import type { AppState, Lead } from "@/lib/types";

const lead = (over: Partial<Lead> = {}): Lead => ({
  id: "lead-1",
  name: "Sana Mirza",
  profileUrl: "https://www.facebook.com/sana.mirza",
  priority: "other",
  reason: "Match 90%",
  quotedComment: "where do I start?",
  sourcePostId: "agent:p1",
  accountId: "acc-1",
  status: "new",
  firstMessageState: "pending",
  ...over,
});

const withLead = (l: Lead): AppState =>
  addLeads(createSeedState(), [l], "acc-1", 1, "2026-11-12T00:00:00.000Z").state;

describe("lead first message", () => {
  it("the AI message fills a pending lead", () => {
    const s = setLeadFirstMessage(withLead(lead()), "lead-1", "Hi Sana! I read your comment.", "ready", true);
    expect(s.leads[0]!.firstMessage).toBe("Hi Sana! I read your comment.");
    expect(s.leads[0]!.firstMessageState).toBe("ready");
  });

  it("a late AI message never overwrites what you edited", () => {
    const edited = setLeadFirstMessage(withLead(lead()), "lead-1", "My own words", "ready");
    const after = setLeadFirstMessage(edited, "lead-1", "AI words", "ready", true);
    expect(after).toBe(edited);
    expect(after.leads[0]!.firstMessage).toBe("My own words");
  });

  it("a plain-template fallback is marked as such", () => {
    const s = setLeadFirstMessage(withLead(lead()), "lead-1", "Hi Sana!", "fallback", true);
    expect(s.leads[0]!.firstMessageState).toBe("fallback");
  });

  it("empty text and unknown leads change nothing", () => {
    const base = withLead(lead());
    expect(setLeadFirstMessage(base, "lead-1", "   ", "ready")).toBe(base);
    expect(setLeadFirstMessage(base, "nope", "x", "ready")).toBe(base);
  });

  it("regenerate puts the lead back to pending", () => {
    const ready = setLeadFirstMessage(withLead(lead()), "lead-1", "Hi", "ready");
    const s = requestLeadFirstMessage(ready, "lead-1");
    expect(s.leads[0]!.firstMessageState).toBe("pending");
    expect(s.leads[0]!.firstMessage).toBe("Hi"); // old text stays until the new one arrives
  });
});
