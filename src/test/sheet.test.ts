import { describe, expect, it } from "vitest";

import { firstMessageReady, moveLeadsToInbox } from "@/lib/leadhunter-service";
import { createDefaultSettings, createSeedState } from "@/lib/seed";
import { applySheetWritten, guessPushMap, leadsFromRows, markFriend, pendingSheetWrites, sheetQueue, type SheetRow } from "@/lib/sheet";
import type { AppState } from "@/lib/types";

const row = (n: number, name: string, extra: Partial<SheetRow> = {}): SheetRow => ({
  row: n, date: "2026-11-12", name, profile: `https://www.facebook.com/${name.toLowerCase()}`, city: "Pune", occupation: "Not stated",
  age: "", mobile: "N/A", comment: "loss chal raha h", postLink: "https://www.facebook.com/reel/1", why: "asks for help",
  firstMessage: `"Hi ${name}, I saw your comment about your portfolio. Do you follow the market?"`, friend: "Pending", chat: "Pending", push: "Pending", ...extra,
});

const base = (): AppState => ({
  ...createSeedState(),
  accounts: [{ id: "a", name: "M", facebookName: "M", status: "active", createdAt: "2026-11-01T00:00:00.000Z", facebookCreatedAt: "2020-01-01" }],
  leads: [], threads: [], chatMessages: [], settings: createDefaultSettings(), activeAccountId: "a", defaultAccountId: "a",
});

let n = 0;
const id = (p: string) => `${p}-${++n}`;

describe("Google Sheet leads", () => {
  it("imports ticked rows once, keeps the sheet's message and order", () => {
    const made = leadsFromRows(base(), "November 2026", [row(11, "Bunty"), row(10, "Adv"), row(12, "Bad", { profile: "n/a" })], "a", id);
    expect(made.leads.map((l) => l.name)).toEqual(["Adv", "Bunty"]);
    expect(made.badLink).toBe(1);
    expect(firstMessageReady(made.leads[0])).toBe(true);
    expect(made.leads[0]!.firstMessage!.startsWith("Hi Adv")).toBe(true);
    const state = { ...base(), leads: made.leads };
    expect(leadsFromRows(state, "November 2026", [row(10, "Adv")], "a", id).already).toBe(1);
    expect(sheetQueue(state, "a")[0]!.name).toBe("Adv");
  });

  it("writes friend request, first reply and the end into the sheet, each once", () => {
    const made = leadsFromRows(base(), "November 2026", [row(10, "Adv")], "a", id);
    let state: AppState = { ...base(), leads: made.leads };
    const moved = moveLeadsToInbox(state, "a", made.leads, id, "2026-11-12T00:00:00.000Z");
    state = markFriend(moved.state, moved.threadIds[0]!, "sent");
    const push = guessPushMap(["Pending", "Sent"]);
    expect(push.completed).toBe("Sent");
    let writes = pendingSheetWrites(state, {}, push);
    expect(writes.map((w) => [w.field, w.value])).toEqual([["friend", "Sent"]]);
    state = applySheetWritten(state, writes[0]!.leadId, "friend", "Sent");
    state = {
      ...state,
      chatMessages: [{ id: "m", threadId: moved.threadIds[0]!, role: "candidate", text: "yes", createdAt: "2026-11-13T00:00:00.000Z", delivery: "received" }],
      threads: state.threads.map((t) => ({ ...t, status: "completed" as const })),
    };
    writes = pendingSheetWrites(state, {}, push);
    expect(writes.map((w) => [w.field, w.value])).toEqual([["chat", "Start by AI"], ["push", "Sent"]]);
    for (const w of writes) state = applySheetWritten(state, w.leadId, w.field, w.value);
    expect(pendingSheetWrites(state, {}, push)).toEqual([]);
  });
});
