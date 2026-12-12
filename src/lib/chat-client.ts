/**
 * Chat agent client — the Inbox talks to the local Python agent
 * (run-agent.bat, http://127.0.0.1:8001) for live Messenger delivery.
 * Chat-only: it never touches scraping. Every call returns a result
 * object and never throws; an unreachable agent is a plain error the
 * UI shows honestly. The Gemini key travels in POST bodies over
 * localhost only — never in a URL.
 */
import { agentDownOrBusy, CHAT_AGENT_DOWN } from "./agent-error";
import type { LiveChatThread } from "./leadhunter-service";
import type { ChatScript } from "./types";

export interface ChatAgentThread extends LiveChatThread {
  accountId: string;
  profileUrl: string;
  profileName: string;
  lastError?: string | null;
}

export type ChatResult<T> = { ok: true; value: T } | { ok: false; error: string };

export interface ChatHealth {
  watching: boolean;
  threads: number;
}

export interface ChatStartInput {
  accountId: string;
  threadId: string;
  messageId: string;
  profileUrl: string;
  profileName: string;
  sourceType: "comment" | "post" | "reaction" | "member" | "reply" | "inbound";
  sourceText: string;
  firstMessage: string;
  /** Who wrote it ("ai" with its prompt version, or "hand") and the text shown to you. */
  origin?: "ai" | "hand" | "";
  promptVersion?: string;
  panelText?: string;
  script?: ChatScript;
  model?: string;
  ollamaUrl?: string;
  topic?: string;
  endGoal?: string;
  dailyCap: number;
  /** New chats per day (own cap, below Facebook's message-request limit). */
  newChatCap?: number;
  /** Hunted-client context: lets the agent register the client,
   * friend-request first and let the AI choose comment vs Messenger. */
  commentUrl?: string;
  postUrl?: string;
  postText?: string;
  sourceJoined?: boolean | null;
  review?: boolean;
  commentCap?: number;
  writeModel?: string;
  /** Owner pressed Send in Inbox: overrides stuck/started/comment/wait. */
  manualOwnerSend?: boolean;
}

export interface ChatWatchThread {
  threadId: string;
  profileUrl: string;
  profileName: string;
  sourceType: "comment" | "post" | "reaction" | "member" | "reply" | "inbound";
  sourceText: string;
  /** Your instructions for this chat. */
  topic?: string;
  endGoal?: string;
}

export interface ChatWatchInput {
  accountId: string;
  threads: ChatWatchThread[];
  script: ChatScript;
  /** Replies are always written by the local model (Ollama). */
  ollamaUrl?: string;
  model: string;
  dailyCap: number;
  writeModel?: string;
  reviewReplies?: boolean;
  /** Pattern for a new inbound client who messages first. */
  topic?: string;
  endGoal?: string;
}

const AGENT_DOWN = CHAT_AGENT_DOWN;

async function call<T>(
  agentUrl: string,
  path: string,
  init: RequestInit | undefined,
  timeoutMs: number,
): Promise<ChatResult<T>> {
  const base = agentUrl.replace(/\/+$/, "");
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${base}${path}`, {
      ...init,
      signal: controller.signal,
    });
    const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
    if (!res.ok) {
      const detail =
        data && typeof data["detail"] === "string" ? data["detail"] : `Agent error ${res.status}`;
      return { ok: false, error: detail };
    }
    return { ok: true, value: data as T };
  } catch (err) {
    const timedOut = err instanceof DOMException && err.name === "AbortError";
    return {
      ok: false,
      error: timedOut
        ? "The agent took too long to answer — it may still be working. Check Agents before retrying."
        : path === "/agent/stable-mode"
          ? AGENT_DOWN
          : await agentDownOrBusy(base, AGENT_DOWN),
    };
  } finally {
    window.clearTimeout(timer);
  }
}

/** Is the agent up, and is the watcher running? */
export async function chatHealth(agentUrl: string, accountId?: string): Promise<ChatResult<ChatHealth>> {
  const r = await call<{ chat?: { watching?: boolean; threads?: number } }>(
    agentUrl,
    accountId ? `/health?accountId=${encodeURIComponent(accountId)}` : "/health",
    undefined,
    8000,
  );
  if (!r.ok) return r;
  return {
    ok: true,
    value: {
      watching: r.value.chat?.watching ?? false,
      threads: r.value.chat?.threads ?? 0,
    },
  };
}

/** Send the first message to a newly approved candidate (202 = started). */
export async function chatStart(
  agentUrl: string,
  input: ChatStartInput,
): Promise<ChatResult<{ threadId: string; status: string; duplicateReview?: DuplicateReviewInfo }>> {
  return call(agentUrl, "/chat/start", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }, 20000);
}

/** Duplicate review: which account already tried this person and
 * how far that attempt got. Returned instead of a rejection, so
 * the owner can review it and Continue (take over with this
 * account) or keep the first account's attempt. */
export interface DuplicateReviewInfo {
  duplicate: boolean;
  threadId: string;
  duplicateOf: string;
  accountId: string;
  profileName: string;
  stage: string;
  friendStatus: string;
  /** Why this chat's account is resting (security check / limit), "" when it works. */
  accountRest?: string;
  strategy: string;
  contactState: string;
  pointReached: string;
  lastEvent?: string;
  reviewed?: string;
}

/** Resolve a duplicate review: "continue" takes over with this
 * account (refused when the first account already delivered —
 * nothing is sent twice), "keep-original" closes this duplicate. */
export async function duplicateReviewResolve(
  agentUrl: string,
  threadId: string,
  decision: "continue" | "keep-original",
): Promise<ChatResult<{ ok: boolean; reason?: string; alreadyContacted?: boolean; keptOriginal?: boolean }>> {
  return call(agentUrl, "/chat/duplicate-review", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ threadId, decision }),
  }, 15000);
}

export type ChatStartItem = Omit<ChatStartInput, "script" | "model" | "ollamaUrl">;

/** Queue many first messages at once. The agent sends them one at a
 * time with a human pause between two chats, inside the daily cap. */
export async function chatStartBatch(
  agentUrl: string,
  items: ChatStartItem[],
): Promise<ChatResult<{ queued: number; rejected: { threadId: string; reason: string }[]; duplicateReview?: DuplicateReviewInfo[] }>> {
  return call(agentUrl, "/chat/start-batch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ items }),
  }, 30000);
}

export interface FirstMessageInput {
  name: string;
  where: "post" | "comment" | "reaction" | "member" | "reply";
  quote: string;
  postText?: string;
  /** Instructions that apply to this lead (own or default): the opener should fit them. */
  topic?: string;
  endGoal?: string;
  script?: ChatScript;
  model?: string;
  provider?: string;
  ollamaUrl?: string;
  profileUrl?: string;
  writeModel?: string;
}

/** Ask the local model (Ollama, via the agent) for one lead's opening
 * message. Never a cloud model. A slow CPU can take ~10-30s. */
export async function chatFirstMessage(
  agentUrl: string,
  input: FirstMessageInput,
): Promise<ChatResult<{ text: string; language: string; source: "ai" | "none"; error: string; promptVersion?: string; noNeed?: boolean; refused?: boolean; failed?: boolean; unavailable?: boolean }>> {
  return call(agentUrl, "/chat/first-message", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }, 240000);
}

/** (Re)start the watcher with the approved threads + script + key. */
export async function chatWatch(
  agentUrl: string,
  input: ChatWatchInput,
): Promise<ChatResult<{ watching: boolean; threads: number }>> {
  return call(agentUrl, "/chat/watch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }, 20000);
}

export interface AiBody {
  provider: string;
  geminiKey: string;
  ollamaUrl: string;
}

/** Model names the provider offers (Gemini via key, Ollama local). */
export async function aiModels(
  agentUrl: string,
  body: AiBody,
): Promise<ChatResult<{ models: string[] }>> {
  return call(agentUrl, "/ai/models", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }, 30000);
}

/** Send one tiny prompt to the model; reports seconds + reply. */
export async function aiTest(
  agentUrl: string,
  body: AiBody & { model: string },
): Promise<ChatResult<{ seconds: number; reply: string }>> {
  return call(agentUrl, "/ai/test", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  }, 330000);
}

/** Live thread states for the app to poll. `light` asks for only the
 * newest few messages per chat plus the newest page of the open chat,
 * so a quiet poll stays small however many chats exist. */
export async function chatThreads(
  agentUrl: string,
  opts?: { light?: boolean; openThreadId?: string; accountId?: string },
): Promise<ChatResult<{ threads: ChatAgentThread[]; watching: boolean; stopped?: boolean }>> {
  const params = new URLSearchParams();
  if (opts?.light) {
    params.set("recent", "3");
    params.set("openLimit", "60");
    if (opts.openThreadId) params.set("open", opts.openThreadId);
  }
  if (opts?.accountId) params.set("accountId", opts.accountId);
  const qs = params.toString();
  const q = qs ? `?${qs}` : "";
  return call(agentUrl, `/chat/threads${q}`, undefined, 8000);
}

/** One page of older messages of a chat (the `limit` before `before`). */
export async function chatMessagesPage(
  agentUrl: string,
  threadId: string,
  before: string,
  limit = 40,
): Promise<ChatResult<{ messages: LiveChatThread["messages"]; hasMore: boolean }>> {
  const q = `?threadId=${encodeURIComponent(threadId)}&limit=${limit}${before ? `&before=${encodeURIComponent(before)}` : ""}`;
  return call(agentUrl, `/chat/messages${q}`, undefined, 8000);
}

export interface DashboardStats {
  sources: number;
  posts: number;
  comments: number;
  /** Different people seen in the collected data (post authors and commenters). */
  people: number;
  analysed: number;
  matches: number;
  inInbox: number;
  activeChats: number;
  chatting: number;
  replied: number;
  repliesReceived: number;
  messagesSent: number;
  completed: number;
  today: { newPeople: number; messagesSent: number; repliesReceived: number };
  recent: { type: string; text: string; at: string | null; to: string; runId?: string }[];
  recentLimit?: number;
  recentTotal?: number;
  perAccount: {
    accountId: string;
    sources: number;
    posts: number;
    inInbox: number;
    active: number;
    replied: number;
    completed: number;
  }[];
}

/** Live numbers for the Dashboard, straight from the agent's database. */
export async function dashboardStats(
  agentUrl: string,
  accountId = "",
): Promise<ChatResult<DashboardStats>> {
  return call(agentUrl, `/dashboard/stats${accountId ? `?accountId=${encodeURIComponent(accountId)}` : ""}`, undefined, 10000);
}

/** Save one chat's instructions (what to talk about, end goal) on the agent. */
export async function chatInstructions(
  agentUrl: string,
  input: { threadId: string; topic: string; endGoal: string },
): Promise<ChatResult<{ ok: boolean }>> {
  return call(agentUrl, "/chat/instructions", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(input),
  }, 15000);
}

/** Mark a chat Completed (or reopen it) on the agent. */
export async function chatComplete(
  agentUrl: string,
  threadId: string,
  completed: boolean,
): Promise<ChatResult<{ ok: boolean; status: string }>> {
  return call(agentUrl, "/chat/complete", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ threadId, completed }),
  }, 15000);
}

/** Stop ALL chatting immediately. */
export async function chatStop(
  agentUrl: string,
): Promise<ChatResult<{ watching: boolean }>> {
  return call(agentUrl, "/chat/stop", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  }, 20000);
}

/** Forget a deleted chat thread on the agent: stops its in-flight
 * send, drops it from the watch list, and deletes its rows + stage
 * trail. The app calls this before deleting locally. Never touches
 * Facebook. Best-effort: when the agent is down there is nothing to
 * forget, and the next watch sync already drops the thread. */
export async function chatForget(
  agentUrl: string,
  threadId: string,
): Promise<ChatResult<{ forgotten: boolean; sendStopped: boolean }>> {
  return call(agentUrl, "/chat/forget", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ threadId }),
  }, 20000);
}

// ----------------------------------------------------------------------
// Agent Control page (src/routes/agent-control.tsx)
// ----------------------------------------------------------------------

export type AgentSessionState = "ok" | "logged_out" | "checkpoint" | "blocked" | "empty";

/** Structured detail of one session check: what the page actually
 * looked like (selectors are per logged-in selector counts, or
 * "error" when the read itself threw). */
export interface SessionDiagnostic {
  url: string;
  title: string;
  body_len: number;
  links_count: number;
  selectors: Record<string, number | string>;
}

export interface SessionCheckRecord {
  state: AgentSessionState;
  at: string;
  detail: SessionDiagnostic;
}

/** Account health: a limit stopped work on this account (which limit, when it starts again). */
export interface AccountRest {
  resting: boolean;
  kind?: string;
  label?: string;
  detail?: string;
  /** Plain sentence for the owner: which limit, and when work starts again naturally. */
  text?: string;
  since?: string;
  until?: string;
  minutesLeft?: number;
}

export interface AgentStatus {
  online: boolean;
  profile: string;
  profileExists: boolean;
  headed: boolean;
  browser: "alive" | "dead" | "not-started";
  watching: boolean;
  watchedThreads: number;
  chatStartBusy: boolean;
  lastSessionCheck: SessionCheckRecord | null;
  sendsToday: number;
  sendsTodayDate: string;
  stableMode?: StableModeView | null;
  rest?: AccountRest | null;
}

export interface SessionCheckResult {
  state: AgentSessionState;
  at: string;
  detail: SessionDiagnostic;
}

export interface AgentReloadResult extends SessionCheckResult {
  reloaded: boolean;
}

/** Agent Control status. Never launches a browser — the browser
 * field only reports the cached page. */
export async function agentStatus(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<AgentStatus>> {
  const q = accountId ? `?accountId=${encodeURIComponent(accountId)}` : "";
  return call(agentUrl, `/agent/status${q}`, undefined, 8000);
}

/** Re-check the Facebook session on the Messenger page. Can take a
 * while (page loads + retries) — long timeout on purpose. */
export async function agentSessionCheck(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<SessionCheckResult>> {
  return call(agentUrl, "/agent/session-check", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ accountId }),
  }, 120000);
}

/** Close the Chromium browser and launch it fresh from the same
 * profile. Restarts the BROWSER only, never the agent process. */
export async function agentBrowserRelaunch(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<{ relaunched: boolean; browser: string; profile: string; headed: boolean }>> {
  return call(agentUrl, "/agent/browser-relaunch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ accountId }),
  }, 120000);
}

/** Load the Messenger page fresh and re-check the session. */
export async function agentReloadMessenger(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<AgentReloadResult>> {
  return call(agentUrl, "/agent/reload", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ accountId }),
  }, 120000);
}

/** Open a VISIBLE Chrome window so the USER signs in to Facebook
 * himself, once — the agent's own profile (agent/profiles/<account>)
 * saves the session afterwards. The agent never asks for or stores
 * a password. After signing in, press Relaunch browser to go back
 * to silent headless. */
export async function agentSignin(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<{ ok: boolean; accountId: string; profile: string; detail: string }>> {
  return call(agentUrl, "/agent/signin", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ accountId }),
  }, 120000);
}

/** Stop watching only — in-flight sends are NOT stopped. */
export async function agentUnwatch(
  agentUrl: string,
): Promise<ChatResult<{ watching: boolean }>> {
  return call(agentUrl, "/agent/unwatch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({}),
  }, 20000);
}

/** Last ~50 agent log lines (newest last). */
export async function agentLogs(
  agentUrl: string,
): Promise<ChatResult<{ lines: string[] }>> {
  return call(agentUrl, "/agent/logs", undefined, 8000);
}

/** BitBrowser setup (Agent Control → BitBrowser card). The view
 * reports the saved backend + API address + linked profiles, and
 * whether the BitBrowser Local API is answering — including how
 * many profiles BitBrowser itself knows about, so the user can
 * copy the right profile id into the mapping. */
export interface BitbrowserProfileFound {
  id: string;
  name: string;
}

export interface BitbrowserView {
  backend: "chromium" | "bitbrowser";
  apiUrl: string;
  /** True when a Local API token is stored (the token itself is
   * never sent to the UI). */
  apiKeyConfigured: boolean;
  profiles: Record<string, string>;
  available: boolean;
  availableError: string | null;
  profileCount: number;
  profilesFound: BitbrowserProfileFound[];
  /** Why the profile list could not be read, when it failed —
   * null when the list loaded fine (even when it is empty). */
  listError: string | null;
  checking?: boolean;
  cached?: boolean;
}

export async function bitbrowserGet(
  agentUrl: string,
  refresh = false,
): Promise<ChatResult<BitbrowserView>> {
  return call(
    agentUrl,
    `/agent/bitbrowser${refresh ? "?refresh=1" : ""}`,
    undefined,
    10000,
  );
}

/** Save BitBrowser setup. `profiles` replaces the whole mapping;
 * an empty profile id unlinks that account. `apiKey` is optional:
 * a non-empty value replaces the stored Local API token, an empty
 * string clears it, and leaving it out keeps the stored token.
 * A backend switch takes effect on the next browser launch, never
 * mid-job. */
export async function bitbrowserSave(
  agentUrl: string,
  body: {
    backend?: "chromium" | "bitbrowser";
    apiUrl?: string;
    profiles: Record<string, string>;
    /** Current account ids: the agent drops mapping keys outside
     * this list, so a deleted account can never resurrect. */
    accountIds?: string[];
    /** Merge into existing mapping instead of replacing it (form
     * shown before first settings load finished). */
    mergeProfiles?: boolean;
    apiKey?: string;
  },
): Promise<ChatResult<BitbrowserView>> {
  return call(
    agentUrl,
    "/agent/bitbrowser",
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    },
    15000,
  );
}

// ---------------------------------------------------------------------
// Round 2: limits banner, comment flow, join / follow, dashboard events
// ---------------------------------------------------------------------
export interface ChatLimits {
  /** New chats are paused (Facebook's message-request limit). */
  paused: boolean;
  until: string | null;
  reason: string;
  queued: number;
  newChatsToday: number;
  commentsToday: number;
}

export async function chatLimits(agentUrl: string, accountId = ""): Promise<ChatResult<ChatLimits>> {
  return call(agentUrl, `/chat/limits${accountId ? `?accountId=${encodeURIComponent(accountId)}` : ""}`, undefined, 6000);
}

export interface CommentStartItem {
  threadId: string;
  accountId: string;
  profileUrl: string;
  profileName: string;
  commentUrl: string;
  postUrl: string;
  sourceType: "comment" | "post" | "reaction" | "member" | "reply" | "inbound";
  sourceText: string;
  topic?: string;
  endGoal?: string;
  /** Preserved if the AI chooses Messenger instead of comment. */
  sourceJoined?: boolean | null;
  script?: ChatScript;
  model?: string;
  writeModel?: string;
  ollamaUrl?: string;
  dailyCap?: number;
  newChatCap?: number;
  firstMessage?: string;
  messageId?: string;
}

/** Comment flow: the agent drafts a comment under the person's comment/post (review mode: you approve). */
export async function commentStartBatch(
  agentUrl: string,
  items: CommentStartItem[],
  opts: { review: boolean; commentCap: number },
): Promise<ChatResult<{ queued: number; rejected: { threadId: string; reason: string }[]; duplicateReview?: DuplicateReviewInfo[] }>> {
  return call(agentUrl, "/comment/start-batch", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ items, review: opts.review, commentCap: opts.commentCap }),
  }, 30000);
}

export async function commentApprove(agentUrl: string, threadId: string, text?: string): Promise<ChatResult<{ ok: boolean }>> {
  return call(agentUrl, "/comment/approve", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ threadId, ...(text !== undefined ? { text } : {}) }),
  }, 15000);
}

export async function commentReject(agentUrl: string, threadId: string): Promise<ChatResult<{ ok: boolean }>> {
  return call(agentUrl, "/comment/reject", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ threadId }),
  }, 15000);
}

/** Which of these leads can use the comment flow (the group must be Joined)? */
export async function commentEligibility(
  agentUrl: string,
  items: { threadId: string; postUrl: string }[],
): Promise<ChatResult<{ items: { threadId: string; joined: boolean }[] }>> {
  return call(agentUrl, "/comment/eligibility", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ items }),
  }, 10000);
}

export interface DashboardEvent {
  type: string;
  text: string;
  at: string | null;
  to: string;
  runId?: string;
}

export async function dashboardEvents(
  agentUrl: string,
  page: number,
  accountId = "",
): Promise<ChatResult<{ events: DashboardEvent[]; page: number; pages: number; total: number; pageSize: number }>> {
  return call(
    agentUrl,
    `/dashboard/events?page=${page}${accountId ? `&accountId=${encodeURIComponent(accountId)}` : ""}`,
    undefined,
    10000,
  );
}

// ---------------------------------------------------------------------
// Round 3: Problem chats - Retry, screenshot, "Open browser and help"
// ---------------------------------------------------------------------
const jsonPost = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

/** Retry a Problem chat (3 ways to open it; never a duplicate message). */
export const chatRetry = (agentUrl: string, b: { threadId: string; dailyCap: number; newChatCap: number; confirmedResend?: boolean }) =>
  call<{ queued: number }>(agentUrl, "/chat/retry", jsonPost(b), 15000);

/** Queue automatic friend requests for clients added to the Inbox. */
export const registerInboxClients = (
  agentUrl: string,
  accountId: string,
  items: { threadId: string; accountId: string; profileUrl: string; profileName: string; sourceType: string; sourceText: string }[],
) => call<{ registered: number }>(agentUrl, "/chat/inbox-clients", jsonPost({ accountId, items }), 15000);

/** Tell the agent each account's names, so it never lets an account contact itself. */
export const syncAccountNames = (agentUrl: string, accounts: { id: string; name: string; facebookName: string }[]) =>
  call<{ saved: number }>(agentUrl, "/agent/account-names", jsonPost({ accounts }), 10000);

/** Send a friend request to the person of one chat (only on your click). */
export const friendRequest = (agentUrl: string, b: { threadId: string; profileUrl: string; profileName: string; accountId: string }) =>
  call<{ state: string; detail: string }>(agentUrl, "/chat/friend-request", jsonPost(b), 120000);

/* Optional Google Sheet lead source (the agent talks to the sheet's own web app). */
export const sheetConfig = (agentUrl: string) => call<{ url: string; script: string }>(agentUrl, "/sheet/config", undefined, 10000);
export const sheetSave = (agentUrl: string, url: string) => call<{ url: string; script: string }>(agentUrl, "/sheet/config", jsonPost({ url }), 10000);
export const sheetRows = (agentUrl: string, tab = "") =>
  call<import("./sheet").SheetData>(agentUrl, `/sheet/rows?tab=${encodeURIComponent(tab)}`, undefined, 90000);
export const sheetUpdate = (agentUrl: string, b: { tab: string; profile: string; field: string; value: string }) =>
  call<{ ok: boolean; value: string }>(agentUrl, "/sheet/update", jsonPost(b), 90000);
export const sheetTrust = (agentUrl: string, profileUrls: string[]) =>
  call<{ trusted: number }>(agentUrl, "/sheet/trust", jsonPost({ profileUrls }), 15000);

/* Automatic friend requests: send to contacted clients, accept theirs. */
export type FriendAuto = { send: boolean; accept: boolean };
export const friendSettings = (agentUrl: string) => call<FriendAuto>(agentUrl, "/chat/friend-settings", undefined, 10000);
export const friendSettingsSave = (agentUrl: string, b: Partial<FriendAuto>) =>
  call<FriendAuto>(agentUrl, "/chat/friend-settings", jsonPost(b), 10000);

/** Open the agent's own browser window on Messenger and pause all automation in it. */
export const assistStart = (agentUrl: string, threadId: string) =>
  call<{ ok: boolean; detail: string }>(agentUrl, "/chat/assist/start", jsonPost({ threadId }), 60000);

/** "I'm in the chat": the agent reads the open chat's real link, saves it and sends the message. */
export const assistConfirm = (agentUrl: string, b: { threadId: string; dailyCap: number; newChatCap: number }) =>
  call<{ ok: boolean; threadUrl: string; queued: number }>(agentUrl, "/chat/assist/confirm", jsonPost(b), 30000);

export const assistCancel = (agentUrl: string) =>
  call<{ ok: boolean }>(agentUrl, "/chat/assist/cancel", jsonPost({}), 60000);

/** Address of a problem screenshot kept by the agent. */
export const shotUrl = (agentUrl: string, name: string) =>
  `${agentUrl.replace(/\/+$/, "")}/chat/shot/${encodeURIComponent(name)}`;

/** Recheck what Facebook shows for a friend request right now
 * (no click): fixes a "failed" that was really sent, and frees a
 * still-unsent client for another try. */
export const friendRecheck = (agentUrl: string, threadId: string) =>
  call<{ state: string; detail: string }>(agentUrl, "/chat/friend-recheck", jsonPost({ threadId }), 60000);

/** Inbox "Follow up": the agent overviews all chats and queues
 * one soft follow-up per due client. Returns per-chat results. */
export const followUpSweep = (agentUrl: string, accountId?: string) =>
  call<{
    queued: number;
    skipped: number;
    done: { threadId: string; name: string; text: string }[];
    skippedItems: { threadId: string; name: string; reason: string }[];
  }>(agentUrl, "/chat/follow-up-sweep", jsonPost({ accountId: accountId ?? "" }), 120000);

/** Exact comment links for leads / chats that only know the post link. */
export const commentLinks = (agentUrl: string, items: import("./leadhunter-service").CommentLinkQuery[]) =>
  call<{ links: { key: string; commentUrl: string; commentId: string }[] }>(agentUrl, "/comment/links", jsonPost({ items }), 20000);

/** Lift "Stop all chatting". */
export const chatResume = (agentUrl: string) => call<{ stopped: boolean }>(agentUrl, "/chat/resume", jsonPost({}), 15000);

// ---------------------------------------------------------------------
// Round 5: replies waiting for review, the lead audit, model roles
// ---------------------------------------------------------------------
export const draftApprove = (agentUrl: string, threadId: string, text: string) =>
  call<{ ok: boolean }>(agentUrl, "/chat/draft/approve", jsonPost({ threadId, text }), 15000);

export const draftDiscard = (agentUrl: string, threadId: string) =>
  call<{ ok: boolean }>(agentUrl, "/chat/draft/discard", jsonPost({ threadId }), 15000);

export interface AuditProgress {
  running: boolean;
  done: number;
  total: number;
  current: string;
  error: string;
}

export const auditView = (agentUrl: string) =>
  call<{ people: import("./leadhunter-service").AuditPerson[]; progress: AuditProgress }>(agentUrl, "/audit", undefined, 10000);

export const auditLeads = (
  agentUrl: string,
  b: {
    items: { profileUrl: string; name: string; accountId: string; claimedText: string; where: string; criteria?: string }[];
    models: { analysisModel: string; verifyModel: string; writeModel: string; ollamaUrl: string };
  },
) => call<{ queued: number }>(agentUrl, "/audit/leads", jsonPost(b), 20000);

export const auditDismiss = (agentUrl: string, profileUrl: string) =>
  call<{ ok: boolean }>(agentUrl, "/audit/dismiss", jsonPost({ profileUrl }), 15000);

export interface AiRoles {
  analysisModel: string;
  verifyModel: string;
  verifyNote: string;
  writeModel: string;
  writeNote: string;
}

export const aiRoles = (agentUrl: string, b: { analysisModel: string; verifyModel: string; writeModel: string; ollamaUrl: string }) =>
  call<AiRoles>(agentUrl, `/ai/roles?${new URLSearchParams(b).toString()}`, undefined, 15000);

/** Cancel one queued, not yet sent message. */
export const chatCancel = (agentUrl: string, threadId: string) =>
  call<{ ok: boolean; detail: string }>(agentUrl, "/chat/cancel", jsonPost({ threadId }), 15000);

// ---- Telegram report for completed leads (Configurations -> Telegram) ----
export interface TelegramConfig {
  hasToken: boolean;
  tokenMasked: string;
  chatId: string;
  enabled: boolean;
}

export const telegramConfig = (agentUrl: string) => call<TelegramConfig>(agentUrl, "/telegram/config", undefined, 10000);

export const telegramSave = (agentUrl: string, b: { token: string; chatId: string; enabled: boolean }) =>
  call<TelegramConfig>(agentUrl, "/telegram/config", jsonPost(b), 10000);

export const telegramTest = (agentUrl: string, b: { token: string; chatId: string }) =>
  call<{ ok: boolean }>(agentUrl, "/telegram/test", jsonPost(b), 30000);

export const telegramSend = (agentUrl: string, threadId: string) =>
  call<{ ok: boolean }>(agentUrl, "/telegram/send", jsonPost({ threadId }), 600000);

// ---------------------------------------------------------------------
// Multi-agent: Agents page (src/routes/agents.tsx)
// One agent process per BitBrowser account — the hub on :8001 plus
// one sidecar per mapped account. The app talks to the hub only.
// ---------------------------------------------------------------------
export interface AgentActivity {
  state: string;
  detail: string;
  watching: boolean;
}

export interface AgentEntry {
  accountId: string;
  accountName?: string;
  facebookName: string;
  accountStatus?: string;
  accountCreatedAt?: string;
  profileId: string;
  port: number;
  role: "hub" | "sidecar";
  status: "running" | "starting" | "failed" | "stopped";
  activity: AgentActivity;
  browser: "alive" | "dead" | "not-started";
  sendsToday: number;
  lastError: string | null;
  startedAt: string | null;
  logFile: string;
  stableMode?: StableModeView | null;
  rest?: AccountRest | null;
}

export interface AgentsView {
  multiAgent: boolean;
  backend: "chromium" | "bitbrowser";
  agents: AgentEntry[];
}

/** Aggregated status of every agent (hub + sidecars). */
export async function agentsGet(agentUrl: string): Promise<ChatResult<AgentsView>> {
  return call(agentUrl, "/agent/agents", undefined, 15000);
}

/** Start all agents: spawn missing sidecars, stop unmapped ones.
 * Reconcile runs in the background; the page polls for the result. */
export async function agentsReconcile(agentUrl: string): Promise<ChatResult<AgentsView>> {
  return call(agentUrl, "/agent/agents/reconcile", jsonPost({}), 30000);
}

/** Restart one sidecar (hub rows have no Restart button). */
export async function agentRestart(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<AgentEntry>> {
  return call(agentUrl, `/agent/agents/${encodeURIComponent(accountId)}/restart`, jsonPost({}), 30000);
}

/** Stop one sidecar (hub rows have no Stop button). */
export async function agentStop(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<AgentEntry>> {
  return call(agentUrl, `/agent/agents/${encodeURIComponent(accountId)}/stop`, jsonPost({}), 30000);
}

/** Last ~50 lines of one sidecar's log file. */
export async function agentLogsFor(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<{ lines: string[] }>> {
  return call(agentUrl, `/agent/agents/${encodeURIComponent(accountId)}/logs`, undefined, 8000);
}

// ---------------------------------------------------------------------
// Stable mode + delete account
// ---------------------------------------------------------------------
export interface StableModeView {
  accountId: string;
  enabled: boolean;
  topic: string;
  /** off | waiting | scheduled | publishing | paused | error */
  state: string;
  nextPostAt: string | null;
  nextStoryAt: string | null;
  manualPost?: boolean;
  manualStory?: boolean;
  nextDueAt: string | null;
  nextDueKind?: "post" | "story" | null;
  pausedUntil: string | null;
  lastError: string;
  lastErrorAt?: string | null;
  lastPostAt: string | null;
  lastStoryAt: string | null;
  fails: number;
}

export async function stableModeGet(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<StableModeView>> {
  return call(
    agentUrl,
    `/agent/stable-mode?accountId=${encodeURIComponent(accountId)}`,
    undefined,
    10000,
  );
}

export async function stableModeSave(
  agentUrl: string,
  body: {
    accountId: string;
    enabled: boolean;
    topic: string;
    nextPostAt?: string;
    nextStoryAt?: string;
  },
): Promise<ChatResult<StableModeView>> {
  const first = await call<StableModeView>(
    agentUrl, "/agent/stable-mode", jsonPost(body), 12000);
  if (first.ok) return first;
  // A dropped/timed-out response must not lose a manual schedule:
  // the save is idempotent, so retry the exact same body once.
  if (!first.error.includes("not running") && !first.error.includes("took too long") && !first.error.includes("busy")) {
    return first;
  }
  await new Promise((resolve) => window.setTimeout(resolve, 800));
  return call(agentUrl, "/agent/stable-mode", jsonPost(body), 12000);
}

/** Delete one account on the agent first (hub only). The app only
 * deletes locally when this succeeds. Stopping sidecars can take a
 * while, hence the long timeout. */
export async function deleteAccountAgent(
  agentUrl: string,
  accountId: string,
): Promise<ChatResult<{ ok: boolean; accountId: string }>> {
  return call(
    agentUrl,
    `/agent/accounts/${encodeURIComponent(accountId)}/delete`,
    jsonPost({}),
    120000,
  );
}

// ---------------------------------------------------------------------
// Central all-account controls (Working as all dashboard)
// ---------------------------------------------------------------------
export type CentralKind = "sourcing" | "scraping" | "members" | "hunting";

/** Statuses the agent may report for a central run or one account in
 * it. "waiting" / "retrying" are for a dependency that is not ready
 * yet (above all BitBrowser being unreachable): that is NOT a
 * failure, and the UI must never present it as one. Unknown future
 * statuses are tolerated via the `(string & {})` widening below. */
export type CentralStatus =
  | "queued"
  | "starting"
  | "running"
  | "started"
  | "waiting"
  | "retrying"
  | "paused"
  | "stopping"
  | "stopped"
  | "done"
  | "failed"
  | "skipped"
  | "interrupted";

export type CentralStatusLike = CentralStatus | (string & {});

/** Display status after normalising BitBrowser reachability waits. */
export type CentralDisplayStatus =
  | CentralStatus
  | "waiting-bitbrowser"
  | "retrying-bitbrowser"
  | "waiting-admin";

export interface CentralAccountStatus {
  accountId: string;
  status: CentralStatusLike;
  detail: string;
  jobId: string | null;
  runId: string | null;
  /** 1-based place in the natural one-at-a-time queue, when known. */
  queuePosition?: number | null;
  /** Retry attempt number for a waiting/retrying account
   * (`attempts` is the name the agent's central runner sends). */
  attempt?: number | null;
  attempts?: number | null;
  /** When the next retry happens (ISO), when known. */
  retryAt?: string | null;
  /** What the account is waiting for, e.g. "bitbrowser". */
  waitingFor?: string | null;
  /** Free-form phase label from the agent, when it has one. */
  phase?: string | null;
  /** Sourcing progress, same meaning as Data Sourcing job banner. */
  checked?: number | null;
  found?: number | null;
  target?: number | null;
  /** Scraping progress: sources completed/total and posts scraped. */
  sourcesChecked?: number | null;
  sourcesTotal?: number | null;
  postsScraped?: number | null;
  postsTarget?: number | null;
  /** Hunting progress: people checked/total and matches found. */
  peopleChecked?: number | null;
  peopleTotal?: number | null;
  matchesFound?: number | null;
  matchesTarget?: number | null;
  updatedAt?: string | null;
}

export interface CentralRun {
  id: string;
  kind: CentralKind;
  running: boolean;
  startedAt: string;
  finishedAt: string | null;
  accounts: CentralAccountStatus[];
  /** Overall run status. Optional for backward compatibility with
   * agents that only send `running` + per-account statuses; the UI
   * derives the overall status then (see centralRunDisplayStatus). */
  status?: CentralStatusLike;
  /** Same overall status under the name the agent's central runner
   * sends (`state`); either one is honoured. */
  state?: CentralStatusLike;
  paused?: boolean;
  stopRequested?: boolean;
  /** True only when a worker for this run exists in the agent process. */
  live?: boolean;
  resumable?: boolean;
  /** "once" | "natural" (keep rotating until stopped). */
  mode?: string;
  round?: number;
  rounds?: number;
  completedRounds?: number;
  /** Account ids still waiting their turn, in queue order. */
  queue?: string[];
  counts?: Record<string, number>;
  detail?: string;
  currentAccountId?: string | null;
  nextAccountId?: string | null;
  updatedAt?: string | null;
  phase?: string | null;
  nextRoundAt?: string | null;
  progress?: {
    checked: number;
    found: number;
    target?: number | null;
    targetPerAccount?: number | null;
    sourcesChecked?: number;
    sourcesTotal?: number | null;
    postsScraped?: number;
    postsTarget?: number | null;
    peopleChecked?: number;
    peopleTotal?: number | null;
    matchesFound?: number;
    matchesTarget?: number | null;
  } | null;
}

/** One daily item (the account's unique post / unique story). */
export interface DailyItemStatus {
  /** e.g. done | published | scheduled | pending | waiting | failed | skipped */
  status: string;
  at?: string | null;
  detail?: string;
  /** True when the agent confirms today's item is unique to today. */
  unique?: boolean | null;
}

export interface OrchestrationAccount {
  accountId: string;
  stableMode?: StableModeView | null;
  daily?: {
    /** Local date the daily items belong to (YYYY-MM-DD). */
    date?: string;
    post?: DailyItemStatus | null;
    story?: DailyItemStatus | null;
  } | null;
  outreach?: {
    /** Human-readable strategy label, e.g. "comment first, then message". */
    strategy?: string | null;
    state?: string | null;
    detail?: string;
    friendRequests?: {
      state?: string | null;
      detail?: string;
      sentToday?: number | null;
      cap?: number | null;
      queued?: number | null;
    } | null;
    priorityReplies?: {
      state?: string | null;
      detail?: string;
      queued?: number | null;
      waiting?: number | null;
    } | null;
    clients?: number | null;
    contactQueued?: number | null;
    telegramReport?: {
      state?: string | null;
      detail?: string;
      enabled?: boolean | null;
      configured?: boolean | null;
      lastSentAt?: string | null;
    } | null;
  } | null;
}

/** Natural-orchestration status per account: daily unique post/story
 * plus outreach strategy / friend requests / priority replies /
 * Telegram report. Every field is optional — the UI shows what the
 * agent reports and says "Not reported yet" for the rest. */
export interface OrchestrationView {
  updatedAt?: string | null;
  accounts: OrchestrationAccount[];
  /** The agent may embed the central runs here too. */
  central?: CentralView;
}

export interface CentralView {
  sourcing?: CentralRun;
  scraping?: CentralRun;
  members?: CentralRun;
  hunting?: CentralRun;
  /** The agent may embed orchestration status here instead of (or
   * as well as) serving GET /agent/orchestration. */
  orchestration?: OrchestrationView;
}

const BITBROWSER_WAIT =
  /bitbrowser/i;
const REACHABILITY =
  /(unreachable|not reachable|cannot reach|can't reach|connection|refused|timed? ?out|waiting|retry|not responding|offline)/i;

/** Normalise one account's status for display. An account that is
 * only waiting for / retrying BitBrowser reachability is shown as
 * waiting/retrying. A terminal "failed" entry stays failed even
 * when its detail mentions BitBrowser/administrator mode; turning
 * it back into waiting resurrects finished runs and makes
 * Pause/Stop appear broken. */
export function centralAccountDisplayStatus(
  account: Pick<CentralAccountStatus, "status" | "detail" | "waitingFor">,
): CentralDisplayStatus {
  const status = String(account.status || "queued").toLowerCase();
  const detail = account.detail || "";
  const waitingFor = account.waitingFor || "";
  if (
    ["waiting", "retrying", "queued", "starting"].includes(status) &&
    (/bitbrowser-admin/i.test(waitingFor) ||
      /administrator mode|run as administrator/i.test(detail))
  ) {
    return "waiting-admin";
  }
  const bitbrowserWait =
    /bitbrowser/i.test(waitingFor) ||
    (BITBROWSER_WAIT.test(detail) && REACHABILITY.test(detail));
  if (
    bitbrowserWait &&
    ["waiting", "retrying", "queued", "starting"].includes(status)
  ) {
    return status === "retrying" || /retry/i.test(detail)
      ? "retrying-bitbrowser"
      : "waiting-bitbrowser";
  }
  if (status === "waiting" && /retry/i.test(detail)) return "retrying";
  return status as CentralDisplayStatus;
}

const ACTIVE_DISPLAY: ReadonlySet<string> = new Set([
  "queued",
  "starting",
  "running",
  "waiting",
  "retrying",
  "waiting-bitbrowser",
  "retrying-bitbrowser",
  "waiting-admin",
  "paused",
  "stopping",
]);

/** Is this run still in flight (queued, running, waiting, paused or
 * stopping) rather than finished? Drives Pause/Stop visibility and
 * disables starting a second run of the same kind. */
export function centralIsActive(run: CentralRun | undefined | null): boolean {
  if (!run || run.live === false) return false;
  const accounts = run.accounts ?? [];
  if (accounts.length > 0) {
    if (accounts.some((a) => ACTIVE_DISPLAY.has(centralAccountDisplayStatus(a))))
      return true;
    // Natural rotation resting between rounds: active, but waiting.
    return (
      run.phase === "waiting-next-round" &&
      !run.stopRequested &&
      accounts.some((a) =>
        ["done", "started"].includes(centralAccountDisplayStatus(a)),
      )
    );
  }
  if (run.paused) return true;
  const status = String(run.status || run.state || "").toLowerCase();
  if (ACTIVE_DISPLAY.has(status)) return true;
  if (["stopped", "done", "failed", "skipped", "interrupted"].includes(status))
    return false;
  return Boolean(run.running);
}

/** Overall display status derived from per-account truth first:
 * Done + Stopped with 0 running can never read Running, whatever a
 * stale run flag says. Waiting-next-round reads Waiting. */
export function centralRunDisplayStatus(
  run: CentralRun | undefined | null,
): CentralDisplayStatus | "not-started" {
  if (!run) return "not-started";
  const accounts = run.accounts ?? [];
  const displays = accounts.map((a) => centralAccountDisplayStatus(a));
  if (run.live === false && displays.some((d) => ACTIVE_DISPLAY.has(d))) {
    return run.stopRequested ? "stopped" : "interrupted";
  }
  if (accounts.length > 0) {
    if (run.paused && displays.some((d) => ACTIVE_DISPLAY.has(d))) return "paused";
    if (displays.some((d) => ["running", "starting"].includes(d)))
      return "running";
    if (displays.some((d) => d === "stopping")) return "stopping";
    if (displays.some((d) => d === "waiting-admin")) return "waiting-admin";
    if (displays.some((d) => d === "retrying-bitbrowser" || d === "retrying"))
      return displays.includes("retrying-bitbrowser")
        ? "retrying-bitbrowser"
        : "retrying";
    if (displays.some((d) => d === "waiting-bitbrowser" || d === "waiting"))
      return displays.includes("waiting-bitbrowser")
        ? "waiting-bitbrowser"
        : "waiting";
    if (displays.some((d) => d === "paused") || (run.paused && displays.some((d) => ACTIVE_DISPLAY.has(d)))) return "paused";
    if (displays.some((d) => d === "queued")) return "queued";
    if (
      run.phase === "waiting-next-round" &&
      !run.stopRequested &&
      displays.some((d) => d === "done" || d === "started")
    )
      return "waiting";
    if (displays.every((d) => ["done", "skipped", "started"].includes(d))) return "done";
    if (displays.some((d) => d === "interrupted")) return "interrupted";
    if (displays.some((d) => d === "stopped")) return "stopped";
    if (displays.some((d) => d === "failed")) return "failed";
  }
  if (run.paused) return "paused";
  const status = String(run.status || run.state || "").toLowerCase();
  if (status) return status as CentralDisplayStatus;
  return run.running ? "running" : "done";
}

export interface CentralCounts {
  total: number;
  done: number;
  running: number;
  waiting: number;
  queued: number;
  failed: number;
  stopped: number;
  paused: number;
  interrupted: number;
}

export function centralCounts(run: CentralRun | undefined | null): CentralCounts {
  const counts: CentralCounts = {
    total: 0,
    done: 0,
    running: 0,
    waiting: 0,
    queued: 0,
    failed: 0,
    stopped: 0,
    paused: 0,
    interrupted: 0,
  };
  for (const account of run?.accounts ?? []) {
    counts.total += 1;
    const d = centralAccountDisplayStatus(account);
    if (d === "done" || d === "skipped") counts.done += 1;
    else if (["running", "starting"].includes(d)) counts.running += 1;
    else if (d.includes("waiting") || d.includes("retrying")) counts.waiting += 1;
    else if (d === "queued") counts.queued += 1;
    else if (d === "failed") counts.failed += 1;
    else if (d === "paused") counts.paused += 1;
    else if (d === "interrupted") counts.interrupted += 1;
    else if (d === "stopped" || d === "stopping") counts.stopped += 1;
  }
  return counts;
}

export async function centralGet(agentUrl: string): Promise<ChatResult<CentralView>> {
  return call(agentUrl, "/agent/central", undefined, 10000);
}

export async function centralStart(
  agentUrl: string,
  kind: CentralKind,
  body: Record<string, unknown>,
): Promise<ChatResult<CentralRun>> {
  return call(agentUrl, `/agent/central/${kind}`, jsonPost(body), 30000);
}

/** Pause a queued/running central run. The queue and per-account
 * progress are kept; Resume continues where it left off. */
export async function centralPause(
  agentUrl: string,
  kind: CentralKind,
): Promise<ChatResult<CentralRun>> {
  return call(agentUrl, `/agent/central/${kind}/pause`, jsonPost({}), 30000);
}

/** Resume a paused central run. */
export async function centralResume(
  agentUrl: string,
  kind: CentralKind,
): Promise<ChatResult<CentralRun>> {
  return call(agentUrl, `/agent/central/${kind}/resume`, jsonPost({}), 30000);
}

/** Stop a central run cleanly: no new account is started, queued
 * accounts are marked stopped, and the run can be restarted. */
export async function centralStop(
  agentUrl: string,
  kind: CentralKind,
): Promise<ChatResult<CentralRun>> {
  return call(agentUrl, `/agent/central/${kind}/stop`, jsonPost({}), 30000);
}

/** Clean restart: start the same kind again from the beginning with
 * the last-used settings the agent kept for it. */
export async function centralRestart(
  agentUrl: string,
  kind: CentralKind,
): Promise<ChatResult<CentralRun>> {
  return call(agentUrl, `/agent/central/${kind}/restart`, jsonPost({}), 30000);
}

/** Daily unique post/story + outreach status per account. Older
 * agents do not serve this yet; callers treat any error as "not
 * reported yet" and fall back to stable-mode / global settings. */
export async function orchestrationGet(
  agentUrl: string,
): Promise<ChatResult<OrchestrationView>> {
  return call(agentUrl, "/agent/orchestration", undefined, 10000);
}

/** Pause every central run at once (sourcing, scraping, members, hunting).
 * Returns the whole central view. */
export async function centralPauseAll(agentUrl: string): Promise<ChatResult<CentralView>> {
  return call(agentUrl, "/agent/central/pause-all", jsonPost({}), 30000);
}

/** Resume every paused central run. Returns the whole central view. */
export async function centralResumeAll(agentUrl: string): Promise<ChatResult<CentralView>> {
  return call(agentUrl, "/agent/central/resume-all", jsonPost({}), 30000);
}

/** Stop every central run cleanly. Returns the whole central view. */
export async function centralStopAll(agentUrl: string): Promise<ChatResult<CentralView>> {
  return call(agentUrl, "/agent/central/stop-all", jsonPost({}), 30000);
}
