import { describe, expect, it } from "vitest";

import { buildFunnel } from "@/lib/dashboard-funnel";

describe("dashboard funnel", () => {
  it("never shows more than 100% (the 101% / 400% bug)", () => {
    const f = buildFunnel({ sourced: 100, analysed: 101, matched: 3, added: 1, inInbox: 4, replied: 2, completed: 1 });
    for (const s of f) if (s.pct != null) expect(s.pct).toBeLessThanOrEqual(100);
    // later stages are subsets: values never grow down the funnel
    const values = f.map((s) => s.value ?? 0);
    for (let i = 1; i < values.length; i++) expect(values[i]!).toBeLessThanOrEqual(values[i - 1]!);
  });

  it("raises an earlier stage instead of inventing a bigger later one", () => {
    const f = buildFunnel({ sourced: 10, analysed: 8, matched: 5, added: 1, inInbox: 4, replied: 2, completed: 0 });
    const by = Object.fromEntries(f.map((s) => [s.key, s.value]));
    expect(by["added"]).toBe(4); // 4 chats started => at least 4 people were added
    expect(by["inInbox"]).toBe(4); // the card number is untouched
    expect(by["matched"]).toBe(5);
  });

  it("uses the same numbers as the cards for Leads / In Inbox", () => {
    const f = buildFunnel({ sourced: 50, analysed: 40, matched: 10, added: 10, inInbox: 6, replied: 3, completed: 1 });
    expect(f.find((s) => s.key === "inInbox")?.value).toBe(6);
    expect(f.find((s) => s.key === "added")?.value).toBe(10);
  });

  it("shows the agent-less stages as unknown, and never divides by zero", () => {
    const f = buildFunnel({ sourced: null, analysed: null, matched: null, added: 2, inInbox: null, replied: null, completed: null });
    expect(f[0]!.value).toBeNull();
    expect(f.every((s) => s.pct == null || (s.pct >= 0 && s.pct <= 100))).toBe(true);
    const empty = buildFunnel({ sourced: 0, analysed: 0, matched: 0, added: 0, inInbox: 0, replied: 0, completed: 0 });
    expect(empty.every((s) => s.pct == null)).toBe(true);
  });
});
