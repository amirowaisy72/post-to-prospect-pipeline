/** Optional lead source: the owner's Google Sheet. Pure rules (the agent does the talking). */
import { FIRST_MESSAGE_VERSION, isFacebookProfileUrl, needsAttention, personKey } from "./leadhunter-service";
import type { AppState, ChatThread, Lead, SheetPushMap } from "./types";

export interface SheetRow {
  row: number;
  date: string;
  name: string;
  profile: string;
  city: string;
  occupation: string;
  age: string;
  mobile: string;
  comment: string;
  postLink: string;
  why: string;
  firstMessage: string;
  friend: string;
  chat: string;
  push: string;
}

export interface SheetData {
  tab: string;
  tabs: string[];
  rows: SheetRow[];
  options: { friend: string[]; chat: string[]; push: string[] };
}

export type SheetField = "friend" | "chat" | "push";

export interface SheetWrite {
  leadId: string;
  name: string;
  tab: string;
  profile: string;
  field: SheetField;
  value: string;
}

const clean = (t: string) => (t || "").trim().replace(/^["“]+|["”]+$/g, "").trim();
const empty = (t: string) => !t.trim() || /^(n\/?a|not stated|-+)$/i.test(t.trim());

export const isImported = (state: AppState, profile: string): boolean => {
  const key = personKey(profile);
  return !!key && state.leads.some((l) => personKey(l.profileUrl) === key);
};

/** Rows you ticked, turned into leads (sheet order). People already in Leads are skipped. */
export function leadsFromRows(
  state: AppState,
  tab: string,
  rows: SheetRow[],
  accountId: string,
  newId: (prefix: string) => string,
): { leads: Lead[]; badLink: number; already: number } {
  const leads: Lead[] = [];
  const seen = new Set<string>();
  let badLink = 0;
  let already = 0;
  for (const r of [...rows].sort((a, b) => a.row - b.row)) {
    if (!isFacebookProfileUrl(r.profile)) {
      badLink += 1;
      continue;
    }
    const key = personKey(r.profile);
    if (seen.has(key) || isImported(state, r.profile)) {
      already += 1;
      continue;
    }
    seen.add(key);
    const message = clean(r.firstMessage);
    const about = [
      ["City", r.city],
      ["Occupation", r.occupation],
      ["Age", r.age],
      ["Mobile", r.mobile],
    ]
      .filter(([, v]) => !empty(v!))
      .map(([k, v]) => `${k}: ${v}`)
      .join(" · ");
    const done: NonNullable<Lead["sheetDone"]> = {};
    if (/^sent$/i.test(r.friend.trim())) done.friend = r.friend.trim();
    leads.push({
      id: newId("lead"),
      name: r.name.trim() || r.profile,
      profileUrl: r.profile.trim(),
      priority: "other",
      category: "Google Sheet",
      reason: [r.why.trim(), about].filter(Boolean).join(" — ") || "From the Google Sheet",
      quotedComment: clean(r.comment) || r.why.trim(),
      quoteWhere: "comment",
      contextText: about,
      sourcePostId: "sheet",
      sourcePostTitle: "Post from the Google Sheet",
      ...(r.postLink.trim() ? { sourcePostUrl: r.postLink.trim() } : {}),
      accountId,
      status: "new",
      ...(message
        ? { firstMessage: message, firstMessageState: "ready" as const, firstMessageEdited: true, firstMessageVersion: FIRST_MESSAGE_VERSION }
        : { firstMessageState: "pending" as const }),
      sheet: { tab, profile: r.profile.trim(), row: r.row },
      ...(done.friend ? { sheetDone: done } : {}),
    });
  }
  return { leads, badLink, already };
}

export const threadOfLead = (state: AppState, lead: Lead): ChatThread | undefined => {
  const key = personKey(lead.profileUrl);
  return state.threads.find((t) => t.accountId === lead.accountId && personKey(t.profileUrl) === key);
};

/** Sheet leads still waiting for their turn, in the order of the sheet. */
export function sheetQueue(state: AppState, accountId: string): Lead[] {
  return state.leads
    .filter((l) => {
      if (l.accountId !== accountId || !l.sheet || l.sheet.skipped || needsAttention(l)) return false;
      if (l.status === "rejected" || l.status === "completed") return false;
      const t = threadOfLead(state, l);
      return !t || t.status === "not-started";
    })
    .sort((a, b) => a.sheet!.tab.localeCompare(b.sheet!.tab) || a.sheet!.row - b.sheet!.row);
}

export const friendDone = (state: AppState, lead: Lead): boolean =>
  !!lead.sheetDone?.friend || !!threadOfLead(state, lead)?.friend;

/** What the sheet does not know yet. commentStates: the agent's comment state per chat id. */
export function pendingSheetWrites(
  state: AppState,
  commentStates: Record<string, string>,
  push: SheetPushMap,
): SheetWrite[] {
  const out: SheetWrite[] = [];
  const answered = new Set(state.chatMessages.filter((m) => m.role === "candidate").map((m) => m.threadId));
  for (const lead of state.leads) {
    if (!lead.sheet) continue;
    const t = threadOfLead(state, lead);
    if (!t) continue;
    const done = lead.sheetDone ?? {};
    const add = (field: SheetField, value: string) =>
      out.push({ leadId: lead.id, name: lead.name, tab: lead.sheet!.tab, profile: lead.sheet!.profile, field, value });
    if (t.friend && !done.friend) add("friend", "Sent");
    const comment = commentStates[t.id] ?? "";
    if (!done.chat && (answered.has(t.id) || comment === "replied" || comment === "they-messaged")) add("chat", "Start by AI");
    const ended =
      t.outcome === "not-a-fit" ? push.notFit : t.status === "completed" ? push.completed : comment === "no-response" ? push.noResponse : "";
    if (ended && done.push !== ended) add("push", ended);
  }
  return out;
}

export function applySheetWritten(state: AppState, leadId: string, field: SheetField, value: string): AppState {
  return {
    ...state,
    leads: state.leads.map((l) => (l.id === leadId ? { ...l, sheetDone: { ...l.sheetDone, [field]: value } } : l)),
  };
}

export function markFriend(state: AppState, threadId: string, value: "sent" | "friends"): AppState {
  return { ...state, threads: state.threads.map((t) => (t.id === threadId ? { ...t, friend: value } : t)) };
}

export function skipSheetLead(state: AppState, leadId: string): AppState {
  return {
    ...state,
    leads: state.leads.map((l) => (l.id === leadId && l.sheet ? { ...l, sheet: { ...l.sheet, skipped: true } } : l)),
  };
}

/** A first guess from the sheet's own dropdown; you can change it in Configurations. */
export function guessPushMap(options: string[]): SheetPushMap {
  const find = (re: RegExp) => options.find((o) => re.test(o)) ?? "";
  return {
    completed: find(/^(sent|pushed|done|completed|success\w*)$/i),
    notFit: find(/(not.*(fit|interest)|reject|fail|declin)/i),
    noResponse: find(/(no.?(response|reply)|silent)/i),
  };
}
