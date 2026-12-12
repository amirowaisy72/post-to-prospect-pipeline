/**
 * LeadHunter store — the single data layer the UI talks to.
 * State is held in React and persisted to localStorage. All rules live in
 * ./leadhunter-service.ts; replace these actions with REST calls later.
 */
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import { toast } from "sonner";

import { isAgentDownError } from "./agent-error";

import {
  agentBrowserRelaunch,
  agentLogs,
  agentReloadMessenger,
  agentSessionCheck,
  agentSignin,
  agentStatus,
  agentsGet,
  agentUnwatch,
  chatComplete,
  chatFirstMessage,
  chatForget,
  deleteAccountAgent,
  chatInstructions,
  auditDismiss,
  chatCancel,
  auditLeads,
  auditView,
  draftApprove,
  draftDiscard,
  type AuditProgress,
  chatStartBatch,
  chatLimits,
  commentApprove,
  commentReject,
  commentLinks,
  commentStartBatch,
  commentEligibility,
  duplicateReviewResolve,
  registerInboxClients,
  syncAccountNames,
  chatHealth,
  chatMessagesPage,
  chatStart,
  chatResume,
  chatStop,
  chatThreads,
  chatWatch,
  sheetTrust,
  sheetUpdate,
} from "./chat-client";
import type {
  AgentReloadResult,
  AgentStatus,
  ChatLimits,
  ChatResult,
  CommentStartItem,
  DuplicateReviewInfo,
  SessionCheckResult,
} from "./chat-client";
import type { LiveChatThread } from "./leadhunter-service";
import * as svc from "./leadhunter-service";
import * as sheet from "./sheet";
import { createDefaultSettings, createSeedState } from "./seed";
import type {
  AccountStatus,
  AppState,
  ChatScript,
  ChatThread,
  ChatThreadStatus,
  InboxSourceType,
  Lead,
  LeadStatus,
  Settings,
} from "./types";
import { translate as tr } from "@/lib/i18n";

const STORAGE_KEY = "leadhunter:v2";
// v1 stored the demo data — purged on first load so the app starts empty.
const LEGACY_STORAGE_KEY = "leadhunter:v1";

const newId = (prefix: string) => `${prefix}-${crypto.randomUUID().slice(0, 8)}`;
const nowIso = () => new Date().toISOString();

interface StoreValue {
  state: AppState;
  hydrated: boolean;
  activeAccount: AppState["accounts"][number] | undefined;
  setActiveAccount: (id: string) => void;
  setWorkingAsAll: (on: boolean) => void;
  setDefaultAccount: (id: string) => void;
  createAccount: (input: {
    name: string;
    facebookName: string;
    facebookCreatedAt?: string | null;
  }) => boolean;
  setAccountStatus: (id: string, status: AccountStatus) => void;
  /** Set an existing account's Facebook created date (the daily chat
   * cap reads it at once). Empty clears it back to the date the
   * account was added here. */
  setFacebookCreatedAt: (id: string, facebookCreatedAt: string | null) => boolean;
  /** Delete one account everywhere in LeadHunter. The agent deletes
   * first; when it is unreachable or refuses, nothing is deleted
   * locally. The Facebook account / BitBrowser profile stay. */
  deleteAccount: (id: string) => Promise<boolean>;
  /** Add one source by hand (name, Facebook link, member count). Type is derived from the link. */
  addSource: (input: { name: string; url: string; memberCount: number }) => boolean;
  /** Remove a source from LeadHunter only (its posts and derived leads go too). It stays joined on Facebook. */
  deleteSource: (sourceId: string) => boolean;
  runAnalysis: (postIds: string[]) => svc.AnalysisResult;
  saveLeads: (leads: Lead[], postCount: number) => void;
  setLeadStatus: (leadId: string, status: LeadStatus) => void;
  /** Move leads (all open ones, or the given ones) to the Inbox. The
   * auto sequence then runs by itself: friend request first (status at
   * the top of the chat), the agent decides Messenger vs comment, and
   * the first message/comment is sent with no approval wait. */
  moveLeadsToInbox: (leadIds?: string[]) => {
    moved: number;
    threadIds: string[];
    alreadyInInbox: number;
    badLink: number;
    error?: string;
  };
  /** Start "Not started" chats the chosen way: a first Messenger message, or a comment
   * under the person's comment (they message us first). */
  startChats: (
    threadIds: string[],
    way: "messenger" | "comment" | "auto",
    options?: { noApproval?: boolean; autoSequence?: boolean },
  ) => Promise<{ queued: number; rejected: number; notJoined: number; noLink: number; preparing?: number; error?: string }>;
  /** Round 3: reach a Problem chat through a comment instead (the group must be Joined). */
  reachViaComment: (threadId: string) => Promise<{ ok: boolean; error?: string }>;
  /** Live per-chat info from the agent (not saved): timeline, comment flow, link recovery. */
  liveInfo: Record<string, LiveInfo>;
  /** New chats paused? (Facebook's message-request limit) - for the banner. */
  limits: ChatLimits | null;
  /** Comment flow review mode: approve or reject the AI's drafted comment. */
  approveComment: (threadId: string, text?: string) => Promise<boolean>;
  rejectComment: (threadId: string) => Promise<boolean>;
  /** Duplicate review: Continue takes over with this account after
   * reviewing which account already tried the person and how far
   * it got; Keep original leaves the first account's attempt alone.
   * Either way the thread stops waiting on the review. */
  resolveDuplicateReview: (threadId: string, decision: "continue" | "keep-original") => Promise<boolean>;
  /** Remove a wrongly picked lead from Leads (only when no chat exists). */
  removeLead: (leadId: string) => boolean;
  /** Google Sheet: take the ticked rows into Leads. */
  importSheetLeads: (tab: string, rows: sheet.SheetRow[]) => { added: number; badLink: number; already: number };
  /** Move one sheet lead to the Inbox ("Not started") and return its chat id. */
  sheetChat: (leadId: string) => string;
  skipSheetLead: (leadId: string) => void;
  /** Remember that a friend request went out (the sheet is updated from this). */
  markFriend: (threadId: string, value: "sent" | "friends") => void;
  /** Why the last write into the sheet failed ("" = fine). */
  sheetError: string;
  /** Default chat instructions for NEW chats pushed from Leads. */
  updateChatDefaults: (d: { topic: string; endGoal: string }) => void;
  /** What the AI should talk about in this chat + the end goal. */
  updateThreadInstructions: (threadId: string, instructions: { topic: string; endGoal: string }) => void;
  /** Instructions on a lead (copied to its chat when the chat starts). */
  updateLeadInstructions: (leadId: string, instructions: { topic: string; endGoal: string }) => void;
  /** Mark a chat Completed (end goal reached) or reopen it. The agent
   * never writes to a completed chat. */
  completeThread: (threadId: string, completed: boolean) => Promise<void>;
  /** Live reply queue per chat (not saved): pending / drafting / ready. */
  replyQueue: Record<string, { state: string; waitingSince: string | null }>;
  /** Save the opening message you edited for a lead. */
  editLeadFirstMessage: (leadId: string, text: string) => void;
  /** Ask the local AI to write this lead's opening message again. */
  regenerateLeadFirstMessage: (leadId: string) => void;
  updateSettings: (settings: Settings) => boolean;
  /** Start a chat thread; the agent's first message is composed from the script. */
  createChatThread: (input: {
    profileUrl: string;
    profileName: string;
    sourceType: InboxSourceType;
    sourceText: string;
    sourceUrl: string;
    shortlistNote: string;
  }) => { thread: ChatThread } | null;
  /** Append a message to a thread (agent draft or a pasted candidate reply). */
  addChatMessage: (threadId: string, role: "agent" | "candidate", text: string) => boolean;
  setThreadStatus: (threadId: string, status: ChatThreadStatus) => void;
  updateChatScript: (script: ChatScript) => boolean;
  /** Hand a new thread's first message to the chat agent for live
   * Messenger delivery. Marks it "pending-messenger" while the agent
   * sends it; the poll reports "sent" or "failed" against the same id.
   * Pass the state the thread was just created in (see deliver). */
  startChatDelivery: (
    thread: ChatThread,
    firstMessageId: string,
    stateOverride?: AppState,
  ) => Promise<boolean>;
  /** Type a message as yourself: stored on your (agent) side and
   * sent live through the same delivery path when the agent runs. A
   * failed hand-off leaves it as a draft with a retry. */
  sendOwnMessage: (threadId: string, text: string) => Promise<boolean>;
  /** Delete a chat thread from LeadHunter only — the agent forgets
   * it too. Messages already sent on Facebook stay sent. Frees the
   * profile, so a New chat with the same person is allowed again. */
  deleteChatThread: (threadId: string) => Promise<boolean>;
  /** Poll the agent for live thread states and merge them in.
   * Returns whether the agent is reachable and watching. */
  refreshChatLive: (openThreadId?: string) => Promise<{ online: boolean; watching: boolean }>;
  /** Load one older page of an open chat. Resolves with whether more remain. */
  loadOlderMessages: (threadId: string) => Promise<{ loaded: number; hasMore: boolean }>;
  /** (Re)send the approved-thread watch list + script + key to the
   * agent, so it watches Messenger for replies. No-op when there is
   * nothing active to watch. */
  sendChatWatch: () => Promise<boolean>;
  /** Stop ALL chatting immediately (agent watcher + in-flight sends). */
  stopAllChatting: () => Promise<boolean>;
  /** Send / drop the AI reply that waits for your review. */
  approveDraft: (threadId: string, text: string) => Promise<boolean>;
  discardDraft: (threadId: string) => Promise<boolean>;
  /** "This is a good lead": lift the audit flag. */
  dismissAudit: (profileUrl: string) => Promise<boolean>;
  /** Cancel a queued, not yet sent message. */
  cancelQueued: (threadId: string) => Promise<boolean>;
  /** The audit running on the agent (null = nothing running). */
  auditProgress: AuditProgress | null;
  /** "Stop all chatting" is on (kept by the agent across restarts). */
  chatStopped: boolean;
  resumeChatting: () => Promise<boolean>;
  // --- Agent Control (src/routes/agent-control.tsx) -----------------
  // These return the agent's answer as-is (no toasts) — the page
  // renders each outcome inline, success or failure.
  /** Agent Control status: profile, browser, watching, sends today. */
  refreshAgentStatus: () => Promise<ChatResult<AgentStatus>>;
  /** Re-check the Facebook session on the Messenger page. */
  runAgentSessionCheck: () => Promise<ChatResult<SessionCheckResult>>;
  /** Close the browser and launch it fresh from the same profile. */
  relaunchAgentBrowser: () => Promise<ChatResult<{ relaunched: boolean; browser: string; profile: string; headed: boolean }>>;
  /** Load the Messenger page fresh and re-check the session. */
  reloadAgentMessenger: () => Promise<ChatResult<AgentReloadResult>>;
  /** Open a visible Chrome window so the user signs in himself, once. */
  signInAgent: () => Promise<ChatResult<{ ok: boolean; accountId: string; profile: string; detail: string }>>;
  /** Stop watching only — in-flight sends keep running. */
  unwatchAgent: () => Promise<ChatResult<{ watching: boolean }>>;
  /** Last ~50 agent log lines (newest last). */
  refreshAgentLogs: () => Promise<ChatResult<{ lines: string[] }>>;
}

export interface LiveInfo {
  friend?: string;
  friendStatus?: string;
  friendDetail?: string;
  /** Why this chat's account is resting (security check / limit); '' when it works. */
  accountRest?: string;
  channel: "messenger" | "comment";
  linkPending: boolean;
  /** Round 3: '' = fine; otherwise the kind of problem, with a plain sentence. */
  problem: string;
  problemText: string;
  assist: boolean;
  unverified: boolean;
  events: { id: string; kind: string; text: string; createdAt: string; shot?: string; url?: string; resolved?: boolean }[];
  comment: LiveChatThread["comment"] | null;
  holdCode?: string;
  holdReason?: string;
  route?: string;
  strategy?: string;
  contactState?: string;
  lastContactError?: string;
  nextAttemptAt?: string;
  /** A reply waiting for your approval (null = none). */
  review?: LiveChatThread["review"];
}

const StoreContext = createContext<StoreValue | null>(null);

export function StoreProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AppState>(() => createSeedState());
  const [hydrated, setHydrated] = useState(false);
  const stateRef = useRef(state);
  stateRef.current = state;
  const [replyQueue, setReplyQueue] = useState<
    Record<string, { state: string; waitingSince: string | null }>
  >({});
  const [liveInfo, setLiveInfo] = useState<Record<string, LiveInfo>>({});
  const [limits, setLimits] = useState<ChatLimits | null>(null);
  const [chatStopped, setChatStopped] = useState(false);
  const chatStoppedRef = useRef(false);
  const chatWatchInFlight = useRef<Promise<boolean> | null>(null);
  const chatWatchFailure = useRef("");
  const chatWatchBusy = useRef({ text: "", count: 0, shown: false });
  const chatWatchRetry = useRef<number | null>(null);
  chatStoppedRef.current = chatStopped;
  const [auditProgress, setAuditProgress] = useState<AuditProgress | null>(null);

  // The agent audits every lead / chat with its local models. Leads live in this browser, so
  // the ones it has not seen are sent to it, and its results are applied here.
  const auditAsked = useRef(new Set<string>());
  const [sheetError, setSheetError] = useState("");
  const syncAudit = useCallback(async (): Promise<void> => {
    const s = stateRef.current;
    if (s.leads.length === 0 && s.threads.length === 0) return;
    const r = await auditView(s.settings.agentUrl);
    if (!r.ok || !Array.isArray(r.value?.people)) return; // agent not running: tried again later
    setState((prev) => svc.applyAudit(prev, r.value.people));
    const progress = r.value.progress?.running ? r.value.progress : null;
    setAuditProgress((prev) => (JSON.stringify(prev) === JSON.stringify(progress) ? prev : progress));
    const known = new Set([...r.value.people.map((p) => p.personKey), ...auditAsked.current]);
    const items = svc.auditItems(stateRef.current, known);
    if (items.length === 0) return;
    const sent = await auditLeads(s.settings.agentUrl, {
      items,
      models: {
        analysisModel: s.settings.provider === "ollama" ? s.settings.model : "",
        verifyModel: s.settings.verifyModel ?? "",
        writeModel: s.settings.writeModel ?? "",
        ollamaUrl: s.settings.ollamaUrl,
      },
    });
    if (sent.ok) for (const it of items) auditAsked.current.add(svc.personKey(it.profileUrl));
  }, []);
  useEffect(() => {
    if (!hydrated) return;
    const first = window.setTimeout(() => void syncAudit(), 1500);
    const every = window.setInterval(() => void syncAudit(), 30000);
    return () => {
      window.clearTimeout(first);
      window.clearInterval(every);
    };
  }, [hydrated, state.leads.length, syncAudit]);

  // The agent must know who its own accounts are (an account never messages / friends itself).
  const namesSent = useRef("");
  useEffect(() => {
    if (!hydrated) return;
    const list = state.accounts.map((a) => ({ id: a.id, name: a.name, facebookName: a.facebookName }));
    const key = JSON.stringify(list);
    if (key === namesSent.current) return;
    void syncAccountNames(stateRef.current.settings.agentUrl, list).then((r) => {
      if (r.ok) namesSent.current = key;
    });
  }, [hydrated, state.accounts, state.settings.agentUrl]);

  // Every client in the Inbox gets an automatic friend request queued
  // by itself (own account's agent, daily cap + gap). No manual click.
  const registeredInbox = useRef(new Set<string>());
  useEffect(() => {
    if (!hydrated) return;
    const register = () => {
      const s = stateRef.current;
      const byAccount = new Map<string, typeof s.threads>();
      for (const t of s.threads) {
        if (!t.profileUrl || registeredInbox.current.has(t.id)) continue;
        const list = byAccount.get(t.accountId) ?? [];
        list.push(t);
        byAccount.set(t.accountId, list);
      }
      for (const [accountId, threads] of byAccount) {
        void registerInboxClients(
          s.settings.agentUrl,
          accountId,
          threads.map((t) => ({
            threadId: t.id, accountId: t.accountId, profileUrl: t.profileUrl,
            profileName: t.profileName, sourceType: t.sourceType, sourceText: t.sourceText,
          })),
        ).then((r) => {
          if (r.ok) for (const t of threads) registeredInbox.current.add(t.id);
        });
      }
    };
    register();
    const every = window.setInterval(register, 30000);
    return () => window.clearInterval(every);
  }, [hydrated, state.threads]);

  // Leads / chats saved before their source was synced get the exact comment link from the agent.
  const askedLinks = useRef(new Set<string>());
  useEffect(() => {
    if (!hydrated) return;
    const timer = window.setTimeout(() => {
      const todo = svc.missingCommentLinks(stateRef.current).filter((q) => !askedLinks.current.has(q.key)).slice(0, 500);
      if (todo.length === 0) return;
      void commentLinks(stateRef.current.settings.agentUrl, todo).then((r) => {
        if (!r.ok || !Array.isArray(r.value.links)) return; // agent not running: asked again later
        for (const q of todo) askedLinks.current.add(q.key);
        setState((prev) => svc.applyCommentLinks(prev, r.value.links));
      });
    }, 800);
    return () => window.clearTimeout(timer);
  }, [hydrated, state.leads.length, state.threads.length]);

  // Opening messages for new leads are written by the LOCAL model
  // (Ollama via the agent), one lead at a time so the PC never
  // hangs. The loop lives here (not in a page) so it keeps going
  // when you leave the Leads / Analysis page. A lead stays
  // "pending" until its message arrives; if the agent is down the
  // loop stops and picks up again on the next save / reload.
  const writingFirst = useRef(false);
  const writeFirstMessages = useCallback(async (isRecheck = false): Promise<void> => {
    if (writingFirst.current) {
      // Already running: callers that need the result wait for it.
      while (writingFirst.current) await new Promise((res) => window.setTimeout(res, 300));
      return;
    }
    writingFirst.current = true;
    let agentDown = false;
    const tried = new Set<string>(); // each lead once per run: never loops forever
    try {
      for (;;) {
        const s = stateRef.current;
        const lead = s.leads.find((l) => l.firstMessageState === "pending" && !tried.has(l.id));
        if (!lead) break;
        tried.add(lead.id);
        const r = await chatFirstMessage(s.settings.agentUrl, {
          name: lead.name,
          where: lead.quoteWhere ?? "comment",
          quote: lead.quotedComment,
          profileUrl: lead.profileUrl,
          writeModel: s.settings.writeModel ?? "",
          ...(() => {
            const i = svc.effectiveInstructions(s, lead);
            return { ...(i.topic ? { topic: i.topic } : {}), ...(i.endGoal ? { endGoal: i.endGoal } : {}) };
          })(),
          script: s.chatScript,
          provider: "ollama",
          model: s.settings.provider === "ollama" ? s.settings.model : "",
          ollamaUrl: s.settings.ollamaUrl,
        });
        if (!r.ok) {
          agentDown = true; // leave it pending, try again later
          break;
        }
        if (r.value.noNeed || r.value.refused) {
          setState((prev) =>
            svc.setNoFirstMessage(prev, lead.id, r.value.refused ? "The checks do not allow a message to this person" : r.value.error),
          );
          continue;
        }
        if (r.value.source !== "ai" || !r.value.text) {
          if (r.value.unavailable) {
            agentDown = true; // the model does not answer: stays "Preparing", tried again later
            break;
          }
          setState((prev) => svc.setFirstMessageFailed(prev, lead.id, r.value.error));
          continue;
        }
        setState((prev) =>
          svc.setLeadFirstMessage(
            prev,
            lead.id,
            r.value.text,
            "ready",
            true,
            r.value.promptVersion ? { version: r.value.promptVersion } : {},
          ),
        );
      }
    } finally {
      writingFirst.current = false;
      // A lead saved while the last request ran may not have been
      // visible yet: look once more after a moment.
      if (!agentDown && !isRecheck && tried.size > 0) window.setTimeout(() => void writeFirstMessages(true), 400);
    }
  }, []);

  // Load saved data after hydration (browser storage is not available during SSR).
  //
  // INSTALLER SEED (first-run only): the setup copies the owner's
  // exported data to public/seed.json, served at /seed.json. When this
  // browser has no saved data yet, the seed loads once and is then
  // saved to localStorage like any other state. It NEVER overwrites
  // existing data: a browser that already has leadhunter:v2 never
  // reads the seed file. A missing seed file (an install built without
  // one) is normal — the app starts empty, as before.
  //
  // The seed is the owner's data as exported, including the Gemini API
  // key he chose to share with his partner — the seed loads it as-is
  // so Configurations comes pre-filled. The partner can replace the
  // key with their own in Configurations at any time.
  useEffect(() => {
    let cancelled = false;
    // Shared merge: a saved AppState (from localStorage or the bundled
    // seed file) is merged over the empty seed state. Arrays are only
    // taken when they really are arrays; settings and the chat script
    // are merged through the service so unknown fields stay safe.
    const loadSaved = (saved: unknown): boolean => {
      if (!saved || typeof saved !== "object") return false;
      const s = saved as AppState;
      const seed = createSeedState();
      const arrays = <T,>(v: unknown): T[] => (Array.isArray(v) ? (v as T[]) : []);
      const accounts = arrays<AppState["accounts"][number]>(s.accounts);
      const pick = (id: unknown) =>
        typeof id === "string" && accounts.some((a) => a.id === id) ? id : "";
      setState(svc.cleanOldTexts({
        ...seed,
        ...s,
        accounts,
        sources: arrays(s.sources),
        posts: arrays(s.posts),
        leads: arrays(s.leads),
        activity: arrays(s.activity),
        threads: arrays(s.threads),
        chatMessages: arrays(s.chatMessages),
        chatScript: svc.mergeChatScript(s.chatScript),
        ...(s.chatDefaults && typeof s.chatDefaults === "object"
          ? {
              chatDefaults: {
                topic: String(s.chatDefaults.topic ?? ""),
                endGoal: String(s.chatDefaults.endGoal ?? ""),
              },
            }
          : {}),
        // Never sit on an account id that no longer exists.
        activeAccountId:
          pick(s.activeAccountId) || pick(s.defaultAccountId) || accounts[0]?.id || "",
        defaultAccountId: pick(s.defaultAccountId) || accounts[0]?.id || "",
        workingAsAll: s.workingAsAll === true && accounts.length > 0,
        staleAccountIds: arrays<string>(s.staleAccountIds).filter((id) =>
          accounts.some((a) => a.id === id)),
        agentKnownAccountIds: arrays<string>(s.agentKnownAccountIds),
        settings: svc.mergeSettings(createDefaultSettings(), s.settings),
      }));
      return true;
    };
    // First-run data seed (installer): public/seed.json, served at
    // /seed.json. Loads ONLY when this browser has no saved data yet.
    const loadSeed = async (): Promise<void> => {
      try {
        const res = await fetch("/seed.json", { cache: "no-store" });
        if (!res.ok) return;
        const parsed = (await res.json()) as AppState;
        if (!cancelled) loadSaved(parsed);
      } catch {
        /* no seed file — start empty, as before */
      }
    };
    const hydrate = async (): Promise<void> => {
      try {
        // The old key held the demo data — drop it so the app starts empty.
        window.localStorage.removeItem(LEGACY_STORAGE_KEY);
        const raw = window.localStorage.getItem(STORAGE_KEY);
        if (raw) {
          loadSaved(JSON.parse(raw));
        } else {
          await loadSeed();
        }
      } catch {
        /* corrupted storage — fall back to the empty state */
      }
      // Hydrated is set only after the seed (if any) has loaded, so
      // the persist effect below can never write the empty state over
      // a seed that is still on its way in.
      if (!cancelled) setHydrated(true);
    };
    void hydrate();
    return () => {
      cancelled = true;
    };
  }, []);

  useEffect(() => {
    if (hydrated) window.localStorage.setItem(STORAGE_KEY, JSON.stringify(state));
  }, [state, hydrated]);

  const apply = useCallback((r: svc.Result<AppState>, success?: string) => {
    if (!r.ok) {
      toast.error(tr(r.error));
      return false;
    }
    setState(r.value);
    if (success) toast.success(tr(success));
    return true;
  }, []);

  const value = useMemo<StoreValue>(() => {
    const activeId = state.activeAccountId;
    // Hand one own message to the chat agent for live Messenger
    // delivery. Shared by the first message and by messages typed
    // as yourself: the agent sends the exact text (POST /chat/start)
    // and the poll reports "sent" or "failed" against the same id.
    // stateOverride is the state the message was just created in:
    // setState has not re-rendered yet when this runs in the same
    // tick, so stateRef.current would not contain the message and
    // the send would silently never happen. The mark step below
    // re-reads stateRef.current after the await, when it is fresh.
    const deliver = async (
      thread: ChatThread,
      messageId: string,
      stateOverride?: AppState,
      manual = false,
      attempt = 0,
    ): Promise<boolean> => {
      const s = stateOverride ?? stateRef.current;
      const account = s.accounts.find((a) => a.id === thread.accountId);
      if (!account) return false;
      const message = svc
        .messagesForThread(s, thread.id)
        .find((m) => m.id === messageId);
      if (!message) return false;
      const r = await chatStart(s.settings.agentUrl, {
        accountId: thread.accountId,
        threadId: thread.id,
        messageId,
        profileUrl: thread.profileUrl,
        profileName: thread.profileName,
        sourceType: thread.sourceType,
        sourceText: thread.sourceText,
        firstMessage: message.text,
        panelText: message.text,
        origin: message.origin ?? "",
        promptVersion: message.promptVersion ?? "",
        script: s.chatScript,
        // Chat AI is always the local model (Ollama), never a cloud one.
        model: s.settings.provider === "ollama" ? s.settings.model : "",
        ollamaUrl: s.settings.ollamaUrl,
        ...(thread.topic ? { topic: thread.topic } : {}),
        ...(thread.endGoal ? { endGoal: thread.endGoal } : {}),
        dailyCap: svc.dailyChatLimit(account, nowIso()),
        ...(manual ? { manualOwnerSend: true } : {}),
      });
      if (!r.ok) {
        // Manual send + transport ambiguity (busy/timeout/502):
        // the hub may already have queued it durably. Keep it
        // pending and retry with the SAME id — never a dead
        // in-app draft, never an "agent busy" failure toast.
        if (manual && /agent is busy|did not answer|took too long|agent error 5/i.test(r.error)) {
          if (attempt === 0) toast(tr("Queued — the agent will send it by itself."));
          if (attempt < 5) {
            window.setTimeout(() => void deliver(thread, messageId, undefined, true, attempt + 1), 15000);
          }
          return true;
        }
        toast.error(tr("Messenger send failed: {error}", { error: r.error }));
        return false;
      }
      if (r.value.status === "already-sent") {
        const done = svc.markMessageDelivery(stateRef.current, messageId, "sent");
        if (done.ok) setState(done.value);
        return true;
      }
      if (r.value.status === "duplicate-review" && r.value.duplicateReview) {
        // Duplicate review, not a rejection: the message stays
        // unsent and Inbox shows who already tried and how far
        // it got, with a Continue button.
        const review = r.value.duplicateReview;
        setState((prev) => ({
          ...prev,
          threads: prev.threads.map((t) =>
            t.id === thread.id
              ? { ...t, hold: review.pointReached, duplicateReview: review }
              : t),
        }));
        toast(tr("Already tried by another account — review it in Inbox before sending."));
        return false;
      }
      const marked = svc.markMessageDelivery(
        stateRef.current,
        messageId,
        "pending-messenger",
      );
      if (marked.ok) setState(marked.value);
      return true;
    };
    return {
      state,
      hydrated,
      activeAccount: state.accounts.find((a) => a.id === activeId),
      setActiveAccount: (id) =>
        setState((s) => ({ ...s, activeAccountId: id, workingAsAll: false })),
      setWorkingAsAll: (on) =>
        setState((s) => ({ ...s, workingAsAll: on && s.accounts.length > 0 })),
      setDefaultAccount: (id) => setState((s) => ({ ...s, defaultAccountId: id })),
      createAccount: (input) =>
        apply(
          svc.createAccount(stateRef.current, input, newId("acc"), nowIso()),
          tr("Account “{name}” created", { name: input.name.trim() }),
        ),
      setAccountStatus: (id, status) => setState((s) => svc.setAccountStatus(s, id, status)),
      setFacebookCreatedAt: (id, facebookCreatedAt) =>
        apply(
          svc.setFacebookCreatedAt(stateRef.current, id, facebookCreatedAt),
          "Facebook created date saved — daily chat limit updated",
        ),
      deleteAccount: async (id) => {
        const s = stateRef.current;
        const account = s.accounts.find((a) => a.id === id);
        if (!account) return false;
        // Agent first: if it cannot delete (offline, a job is
        // running, a sidecar would not stop), the account stays
        // here too — the two sides never disagree.
        const r = await deleteAccountAgent(s.settings.agentUrl, id);
        if (!r.ok) {
          toast.error(`${tr("Could not delete the account:")} ${r.error}`);
          return false;
        }
        const threadIds = new Set(
          stateRef.current.threads.filter((t) => t.accountId === id).map((t) => t.id),
        );
        const res = svc.deleteAccount(stateRef.current, id, nowIso());
        if (!res.ok) {
          toast.error(tr(res.error));
          return false;
        }
        setState(res.value);
        if (threadIds.size > 0) {
          setLiveInfo((prev) =>
            Object.fromEntries(Object.entries(prev).filter(([tid]) => !threadIds.has(tid))),
          );
          setReplyQueue((prev) =>
            Object.fromEntries(Object.entries(prev).filter(([tid]) => !threadIds.has(tid))),
          );
        }
        toast.success(tr("Deleted {name} from LeadHunter", { name: account.name }));
        return true;
      },
      addSource: (input) => {
        const s = stateRef.current;
        const accountId = s.activeAccountId;
        if (!accountId) {
          toast.error(tr("Create an account first — sources belong to an account"));
          return false;
        }
        const r = svc.addSource(s, { ...input, id: newId("src") }, accountId, nowIso());
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        setState(r.value);
        toast.success(tr("Source “{name}” added", { name: input.name.trim() }));
        return true;
      },
      deleteSource: (sourceId) => {
        const s = stateRef.current;
        const source = s.sources.find((x) => x.id === sourceId);
        if (!source) return false;
        const r = svc.deleteSource(s, sourceId, nowIso());
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        setState(r.value);
        toast.success(tr("Removed {name} from LeadHunter", { name: source.name }));
        return true;
      },
      runAnalysis: (postIds) =>
        svc.analysePosts(stateRef.current, postIds, activeId, () => newId("lead")),
      saveLeads: (leads, postCount) => {
        setState((s) => svc.addLeads(s, leads, activeId, postCount, nowIso()).state);
        window.setTimeout(() => void writeFirstMessages(), 0);
      },
      moveLeadsToInbox: (leadIds) => {
        const s = stateRef.current;
        // Working as all: move every account's open leads, each into its
        // own account's Inbox. Otherwise only the active account's.
        const accountId = s.workingAsAll ? null : s.activeAccountId;
        const empty = { moved: 0, threadIds: [] as string[], alreadyInInbox: 0, badLink: 0 };
        if (s.accounts.length === 0) return { ...empty, error: "Create an account first." };
        const plan = svc.planMoveToInbox(s, accountId, leadIds);
        if (plan.eligible.length === 0) return { ...empty, alreadyInInbox: plan.alreadyInInbox, badLink: plan.badLink };
        const made = svc.moveLeadsToInbox(s, accountId ?? s.activeAccountId, plan.eligible, newId, nowIso());
        stateRef.current = made.state;
        setState(made.state);
        return { moved: made.threadIds.length, threadIds: made.threadIds, alreadyInInbox: plan.alreadyInInbox, badLink: plan.badLink };
      },
      startChats: async (threadIds, way, options) => {
        const s0 = stateRef.current;
        const none = { queued: 0, rejected: 0, notJoined: 0, noLink: 0 };
        if (s0.accounts.length === 0) return { ...none, error: "Create an account first." };
        // Each chat is sent from its own account (Working as all mixes
        // accounts), with that account's daily limit.
        const capOf = (accountId: string) => {
          const a = s0.accounts.find((x) => x.id === accountId);
          return a ? svc.dailyChatLimit(a, nowIso()) : 0;
        };
        const ids = threadIds.filter((id) => s0.threads.find((t) => t.id === id)?.status === "not-started");
        if (ids.length === 0) return none;
        if (way === "auto") {
          // Auto mode: the agent decides per client. Already friends ->
          // Messenger. A joined group with a comment/post link -> comment
          // way (they message first). Anything else -> Messenger. A comment
          // the agent refuses (not joined / no link) falls back to Messenger.
          const eligItems = ids.flatMap((id) => {
            const t = s0.threads.find((x) => x.id === id)!;
            const lead = svc.leadForThread(s0, t);
            const postUrl = lead?.sourcePostUrl || t.sourceUrl || "";
            return postUrl ? [{ threadId: id, postUrl }] : [];
          });
          const joined = new Map<string, boolean>();
          if (eligItems.length > 0) {
            const r = await commentEligibility(s0.settings.agentUrl, eligItems);
            if (r.ok) for (const i of r.value.items) joined.set(i.threadId, i.joined);
          }
          const commentIds: string[] = [];
          const messengerIds: string[] = [];
          for (const id of ids) {
            const t = s0.threads.find((x) => x.id === id)!;
            const lead = svc.leadForThread(s0, t);
            const hasTarget = !!(t.commentUrl || lead?.commentUrl || lead?.sourcePostUrl || t.sourceUrl);
            if (t.friend !== "friends" && hasTarget && joined.get(id) !== false) commentIds.push(id);
            else messengerIds.push(id);
          }
          const total = { queued: 0, rejected: 0, notJoined: 0, noLink: 0, preparing: 0, error: "" };
          const add = (r: { queued: number; rejected: number; notJoined: number; noLink: number; preparing?: number; error?: string }) => {
            total.queued += r.queued; total.rejected += r.rejected;
            total.notJoined += r.notJoined; total.noLink += r.noLink;
            total.preparing += r.preparing ?? 0;
            if (r.error && !total.error) total.error = r.error;
          };
          if (commentIds.length > 0) {
            const r = await value.startChats(commentIds, "comment", { noApproval: true });
            add(r);
            const refused = commentIds.filter(
              (id) => stateRef.current.threads.find((t) => t.id === id)?.status === "not-started",
            );
            if (refused.length > 0 && (r.rejected > 0 || r.noLink > 0)) {
              total.rejected -= Math.min(total.rejected, refused.length);
              total.notJoined = 0; total.noLink = 0;
              add(await value.startChats(refused, "messenger"));
            }
          }
          if (messengerIds.length > 0) add(await value.startChats(messengerIds, "messenger", { autoSequence: true }));
          return { ...total, ...(total.error ? { error: total.error } : {}) };
        }
        const out = svc.outreachSettings(s0.settings);
        const leadIdsOf = (st: AppState) =>
          ids
            .map((id) => st.threads.find((t) => t.id === id))
            .map((t) => (t ? svc.leadForThread(st, t)?.id : undefined))
            .filter((x): x is string => !!x);
        if (way === "messenger") {
          const sendable = ids.filter((id) => capOf(s0.threads.find((t) => t.id === id)!.accountId) > 0);
          const cappedOut = ids.length - sendable.length;
          if (sendable.length === 0)
            return { ...none, error: "This account is too new to send messages yet (daily limit is 0)." };
          // An opening message written by an older prompt (and not edited by you) is
          // rewritten NOW with the current prompt, just before sending.
          const stale = svc.markStaleFirstMessages(s0, null, leadIdsOf(s0));
          const made = svc.startNotStartedChats(stale.state, sendable, "messenger", newId, nowIso());
          if (made.preparing > 0) {
            toast(tr("{n} first message(s) are being prepared. Press Send again when they are ready.", { n: made.preparing }));
          }
          if (made.started.length === 0) {
            stateRef.current = made.state;
            setState(made.state);
            window.setTimeout(() => void writeFirstMessages(), 0);
            return { ...none, preparing: made.preparing };
          }
          if (made.preparing > 0) window.setTimeout(() => void writeFirstMessages(), 0);
          stateRef.current = made.state;
          setState(made.state);
          const r = await chatStartBatch(
            s0.settings.agentUrl,
            made.started.map(({ thread, messageId }) => ({
              accountId: thread.accountId,
              threadId: thread.id,
              messageId,
              profileUrl: thread.profileUrl,
              profileName: thread.profileName,
              sourceType: thread.sourceType,
              sourceText: thread.sourceText,
              ...(() => {
                const m = made.state.chatMessages.find((x) => x.id === messageId);
                return {
                  firstMessage: m?.text ?? "",
                  panelText: m?.text ?? "",
                  origin: m?.origin ?? ("" as const),
                  promptVersion: m?.promptVersion ?? "",
                };
              })(),
              topic: thread.topic ?? "",
              endGoal: thread.endGoal ?? "",
              dailyCap: capOf(thread.accountId),
              newChatCap: out.newChatCap,
              // The auto sequence decided AND sends: its comments
              // never wait for approval (see the agent's start-batch).
              autoSequence: options?.autoSequence ?? false,
            })),
          );
          const revert = (which: Set<string>) =>
            setState((prev) => {
              let st = prev;
              for (const id of which) st = svc.revertToNotStarted(st, id);
              return st;
            });
          if (!r.ok) {
            revert(new Set(made.started.map((x) => x.thread.id)));
            return { ...none, error: r.error };
          }
          const rejected = new Set(r.value.rejected.map((x) => x.threadId));
          if (rejected.size > 0) {
            revert(rejected);
            const why = new Map(r.value.rejected.map((x) => [x.threadId, x.reason]));
            setState((prev) => ({
              ...prev,
              threads: prev.threads.map((t) => (why.has(t.id) ? { ...t, hold: why.get(t.id)! } : t)),
            }));
          }
          // Duplicate review, not a rejection: back to not-started
          // with the review attached — Inbox shows who already
          // tried and how far it got, with a Continue button.
          const duplicates = r.value.duplicateReview ?? [];
          if (duplicates.length > 0) {
            revert(new Set(duplicates.map((x) => x.threadId)));
            const byId = new Map(duplicates.map((x) => [x.threadId, x]));
            setState((prev) => ({
              ...prev,
              threads: prev.threads.map((t) =>
                byId.has(t.id)
                  ? { ...t, hold: byId.get(t.id)!.pointReached, duplicateReview: byId.get(t.id)! }
                  : t),
            }));
          }
          void value.sendChatWatch();
          return {
            ...none,
            queued: r.value.queued,
            rejected: rejected.size,
            ...(cappedOut > 0
              ? { error: "This account is too new to send messages yet (daily limit is 0)." }
              : {}),
          };
        }
        // --- comment flow: needs the exact comment link and a joined group ---
        const items: CommentStartItem[] = [];
        let noLink = 0;
        for (const id of ids) {
          const t = s0.threads.find((x) => x.id === id);
          if (!t) continue;
          const lead = svc.leadForThread(s0, t);
          const commentUrl = t.commentUrl || lead?.commentUrl || "";
          const postUrl = lead?.sourcePostUrl || t.sourceUrl || "";
          if (!commentUrl && !postUrl) {
            noLink += 1;
            continue;
          }
          items.push({
            threadId: t.id,
            accountId: t.accountId,
            profileUrl: t.profileUrl,
            profileName: t.profileName,
            commentUrl,
            postUrl,
            sourceType: t.sourceType,
            sourceText: t.sourceText,
            topic: t.topic ?? "",
            endGoal: t.endGoal ?? "",
          });
        }
        if (items.length === 0) return { ...none, noLink };
        const r = await commentStartBatch(s0.settings.agentUrl, items, {
          // Auto sequence: the agent decides and sends — never wait for approval.
          review: options?.noApproval ? false : out.commentReview,
          commentCap: out.commentCap,
        });
        if (!r.ok) return { ...none, noLink, error: r.error };
        const rejected = r.value.rejected;
        const rejectedIds = new Set(rejected.map((x) => x.threadId));
        // Duplicate review, not a rejection: never counted as
        // accepted (nothing starts locally) — Inbox shows the
        // review with a Continue button instead.
        const duplicates = r.value.duplicateReview ?? [];
        const dupIds = new Set(duplicates.map((x) => x.threadId));
        const accepted = items.map((i) => i.threadId).filter((id) => !rejectedIds.has(id) && !dupIds.has(id));
        if (duplicates.length > 0) {
          const byId = new Map(duplicates.map((x) => [x.threadId, x]));
          setState((prev) => ({
            ...prev,
            threads: prev.threads.map((t) =>
              byId.has(t.id)
                ? { ...t, hold: byId.get(t.id)!.pointReached, duplicateReview: byId.get(t.id)! }
                : t),
          }));
        }
        if (accepted.length > 0) {
          const made = svc.startNotStartedChats(stateRef.current, accepted, "comment", newId, nowIso());
          stateRef.current = made.state;
          setState(made.state);
        }
        return {
          queued: r.value.queued,
          rejected: rejected.length,
          notJoined: rejected.filter((x) => /not joined/i.test(x.reason)).length,
          noLink: noLink + rejected.filter((x) => /re-sync/i.test(x.reason)).length,
        };
      },
      reachViaComment: async (threadId) => {
        const s0 = stateRef.current;
        const t = s0.threads.find((x) => x.id === threadId);
        if (!t) return { ok: false, error: "Chat not found" };
        const lead = svc.leadForThread(s0, t);
        const commentUrl = t.commentUrl || lead?.commentUrl || "";
        const postUrl = lead?.sourcePostUrl || t.sourceUrl || "";
        if (!commentUrl && !postUrl) return { ok: false, error: "No comment link stored — re-sync the source first." };
        const out = svc.outreachSettings(s0.settings);
        const r = await commentStartBatch(
          s0.settings.agentUrl,
          [
            {
              threadId: t.id,
              accountId: t.accountId,
              profileUrl: t.profileUrl,
              profileName: t.profileName,
              commentUrl,
              postUrl,
              sourceType: t.sourceType,
              sourceText: t.sourceText,
              topic: t.topic ?? "",
              endGoal: t.endGoal ?? "",
            },
          ],
          { review: out.commentReview, commentCap: out.commentCap },
        );
        if (!r.ok) return { ok: false, error: r.error };
        if (r.value.rejected.length > 0) return { ok: false, error: r.value.rejected[0]!.reason };
        setState((prev) => svc.switchToCommentChannel(prev, threadId));
        return { ok: true };
      },
      liveInfo,
      limits,
      approveComment: async (threadId, text) => {
        const r = await commentApprove(stateRef.current.settings.agentUrl, threadId, text);
        if (!r.ok) {
          toast.error(tr("Could not approve: {error}", { error: r.error }));
          return false;
        }
        toast.success(tr("Comment approved — it will be posted soon"));
        return true;
      },
      rejectComment: async (threadId) => {
        const r = await commentReject(stateRef.current.settings.agentUrl, threadId);
        if (!r.ok) {
          toast.error(tr("Could not reject: {error}", { error: r.error }));
          return false;
        }
        return true;
      },
      resolveDuplicateReview: async (threadId, decision) => {
        const r = await duplicateReviewResolve(stateRef.current.settings.agentUrl, threadId, decision);
        if (!r.ok) {
          toast.error(tr("Could not resolve: {error}", { error: r.error }));
          return false;
        }
        if (r.value.alreadyContacted) {
          // The first account already delivered: nothing is sent
          // twice. The review is resolved; the row keeps the reason
          // so the owner can see why this one stays put.
          setState((prev) => ({
            ...prev,
            threads: prev.threads.map((t) => {
              if (t.id !== threadId) return t;
              const { duplicateReview: _dup, ...rest } = t;
              return { ...rest, hold: r.value.reason ?? tr("Already contacted by another account.") };
            }),
          }));
          toast(tr("Already contacted by the other account — nothing sent twice."));
          return true;
        }
        setState((prev) => ({
          ...prev,
          threads: prev.threads.map((t) => {
            if (t.id !== threadId) return t;
            const { hold: _hold, duplicateReview: _dup, ...rest } = t;
            return rest;
          }),
        }));
        if (decision === "continue") {
          toast.success(tr("Continuing with this account — the auto sequence takes over."));
          void value.sendChatWatch();
        }
        return true;
      },
      importSheetLeads: (tab, rows) => {
        const s = stateRef.current;
        const accountId = s.activeAccountId;
        const made = sheet.leadsFromRows(s, tab, rows, accountId, newId);
        if (made.leads.length > 0) {
          const next = svc.addLeads(s, made.leads, accountId, 0, nowIso()).state;
          stateRef.current = next;
          setState(next);
          void sheetTrust(s.settings.agentUrl, made.leads.map((l) => l.profileUrl));
          window.setTimeout(() => void writeFirstMessages(), 0);
        }
        return { added: made.leads.length, badLink: made.badLink, already: made.already };
      },
      sheetChat: (leadId) => {
        const s = stateRef.current;
        const lead = s.leads.find((l) => l.id === leadId);
        if (!lead) return "";
        const old = sheet.threadOfLead(s, lead);
        if (old) return old.id;
        const made = svc.moveLeadsToInbox(s, lead.accountId, [lead], newId, nowIso());
        stateRef.current = made.state;
        setState(made.state);
        return made.threadIds[0] ?? "";
      },
      skipSheetLead: (leadId) => setState((prev) => sheet.skipSheetLead(prev, leadId)),
      markFriend: (threadId, v) => {
        stateRef.current = sheet.markFriend(stateRef.current, threadId, v);
        setState((prev) => sheet.markFriend(prev, threadId, v));
      },
      sheetError,
      removeLead: (leadId) => {
        const s = stateRef.current;
        const next = svc.removeLead(s, leadId);
        if (next === s) return false;
        setState(next);
        return true;
      },
      updateChatDefaults: (d) => setState((s) => svc.setChatDefaults(s, d)),
      updateThreadInstructions: (threadId, instructions) => {
        setState((s) => svc.setThreadInstructions(s, threadId, instructions));
        void chatInstructions(stateRef.current.settings.agentUrl, {
          threadId,
          topic: instructions.topic.trim(),
          endGoal: instructions.endGoal.trim(),
        });
      },
      updateLeadInstructions: (leadId, instructions) =>
        setState((s) => svc.setLeadInstructions(s, leadId, instructions)),
      completeThread: async (threadId, completed) => {
        setState((s) => svc.setThreadStatus(s, threadId, completed ? "completed" : "active"));
        const r = await chatComplete(stateRef.current.settings.agentUrl, threadId, completed);
        if (!r.ok) toast.error(tr("The agent could not be told: {error}", { error: r.error }));
      },
      replyQueue,
      editLeadFirstMessage: (leadId, text) =>
        setState((s) => svc.setLeadFirstMessage(s, leadId, text, "ready", false, { edited: true })),
      regenerateLeadFirstMessage: (leadId) => {
        setState((s) => svc.requestLeadFirstMessage(s, leadId));
        window.setTimeout(() => void writeFirstMessages(), 0);
      },
      setLeadStatus: (leadId, status) =>
        setState((s) => svc.setLeadStatus(s, leadId, status, nowIso())),
      updateSettings: (settings) => {
        const r = svc.validateSettings(settings);
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        setState((s) => ({ ...s, settings: r.value }));
        stateRef.current = { ...stateRef.current, settings: r.value };
        window.setTimeout(() => void value.sendChatWatch(), 0); // review mode / writing model apply at once
        toast.success(tr("Configurations saved on this device"));
        return true;
      },
      createChatThread: (input) => {
        const s = stateRef.current;
        const accountId = s.activeAccountId;
        if (!accountId) {
          toast.error(tr("Create an account first — chats belong to an account"));
          return null;
        }
        const { firstMessageText: _text, ...rest } = input as typeof input & { firstMessageText?: string };
        const r = svc.createChatThread(s, { ...rest, id: newId("thread") }, accountId, newId("msg"), nowIso());
        if (!r.ok) {
          toast.error(tr(r.error));
          return null;
        }
        let next = r.value.state;
        if (!svc.leadForThread(next, r.value.thread)) {
          const t = r.value.thread;
          next = {
            ...next,
            leads: [
              ...next.leads,
              {
                id: newId("lead"), name: t.profileName, profileUrl: t.profileUrl, priority: "other", reason: "Added by you",
                quotedComment: t.sourceText, sourcePostId: "", sourcePostUrl: t.sourceUrl, accountId, status: "new",
                ...(t.sourceType === "inbound" ? {} : { quoteWhere: t.sourceType }), firstMessageState: "pending",
              },
            ],
          };
        }
        stateRef.current = next;
        setState(next);
        toast.success(tr("Chat created — the first message is being prepared. Nothing is sent yet."));
        return { thread: r.value.thread };
      },
      addChatMessage: (threadId, role, text) => {
        const r = svc.addChatMessage(stateRef.current, {
          threadId,
          role,
          text,
          id: newId("msg"),
          now: nowIso(),
        });
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        setState(r.value);
        return true;
      },
      setThreadStatus: (threadId, status) =>
        setState((s) => svc.setThreadStatus(s, threadId, status)),
      updateChatScript: (script) => {
        const r = svc.updateChatScript(stateRef.current, script);
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        setState(r.value);
        toast.success(tr("Chat script saved on this device"));
        return true;
      },
      startChatDelivery: (thread, firstMessageId, stateOverride) =>
        deliver(thread, firstMessageId, stateOverride),
      sendOwnMessage: async (threadId, text) => {
        const s = stateRef.current;
        const thread = s.threads.find((t) => t.id === threadId);
        const clean = text.trim();
        if (!thread || !clean) return false;
        const norm = (x: string) => x.trim().replace(/\s+/g, " ").toLowerCase();
        const existing = svc.messagesForThread(s, threadId).find(
          (m) => m.role === "agent" && norm(m.text) === norm(clean)
            && ["pending-messenger", "failed", "in-app"].includes(m.delivery ?? ""),
        );
        if (existing) {
          const marked = svc.markMessageDelivery(s, existing.id, "pending-messenger");
          const shown = marked.ok ? marked.value : s;
          setState(shown);
          await deliver(thread, existing.id, shown, true);
          return true;
        }
        const messageId = newId("msg");
        const r = svc.addChatMessage(s, {
          threadId,
          role: "agent",
          text: clean,
          id: messageId,
          now: nowIso(),
        });
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        // Optimistic: the message shows at once as "sending" - the agent
        // confirms (or fails) it later through the poll.
        const marked = svc.markMessageDelivery(r.value, messageId, "pending-messenger");
        const shown = marked.ok ? marked.value : r.value;
        setState(shown);
        // Hand it to the agent for live delivery; a failed hand-off
        // leaves it as a draft with a retry. Pass the fresh state -
        // stateRef.current does not contain the message yet.
        const handedOver = await deliver(thread, messageId, shown, true);
        if (!handedOver) {
          setState((prev) => ({
            ...prev,
            chatMessages: prev.chatMessages.map((m) =>
              m.id === messageId && m.delivery === "pending-messenger" ? { ...m, delivery: "in-app" } : m,
            ),
          }));
        }
        return true;
      },
      deleteChatThread: async (threadId) => {
        const s = stateRef.current;
        const thread = s.threads.find((t) => t.id === threadId);
        if (!thread) return false;
        // Tell the agent to forget the thread first: an in-flight
        // send for it aborts, it leaves the watch list, and its rows
        // + stage trail go. Best-effort — when the agent is down
        // there is nothing to forget, and the next watch sync already
        // drops the thread.
        await chatForget(s.settings.agentUrl, threadId);
        const r = svc.deleteChatThread(stateRef.current, threadId, nowIso());
        if (!r.ok) {
          toast.error(tr(r.error));
          return false;
        }
        setState(r.value);
        toast.success(
          tr("Chat with {name} deleted — messages already sent on Facebook stay sent", { name: thread.profileName }),
        );
        return true;
      },
      loadOlderMessages: async (threadId) => {
        const s = stateRef.current;
        const mine = svc.messagesForThread(s, threadId);
        const oldest = mine[0];
        const r = await chatMessagesPage(s.settings.agentUrl, threadId, oldest ? oldest.id : "", 40);
        if (!r.ok) return { loaded: 0, hasMore: false };
        setState((prev) =>
          svc.mergeLiveThreads(prev, [{ threadId, status: "", messages: r.value.messages }]),
        );
        return { loaded: r.value.messages.length, hasMore: r.value.hasMore };
      },
      refreshChatLive: async (openThreadId) => {
        const s = stateRef.current;
        const health = await chatHealth(s.settings.agentUrl, s.activeAccountId);
        if (!health.ok)
          return { online: !isAgentDownError(health.error), watching: false };
        // Working as all: live state (replies, problems, reviews) must
        // refresh for every account, or other accounts' chats never rise.
        // Stale accounts (Master) are never asked at all: their chats
        // must not come back through the live refresh.
        const liveAccountIds = s.workingAsAll
          ? s.accounts.filter((a) => a.status === "active" && !svc.isStaleAccount(s, a.id)).map((a) => a.id)
          : [s.activeAccountId];
        const threadResults = await Promise.all(
          liveAccountIds.map((accountId) =>
            chatThreads(s.settings.agentUrl, {
              light: true,
              accountId,
              ...(openThreadId ? { openThreadId } : {}),
            }),
          ),
        );
        const okResults = threadResults.filter((r) => r.ok);
        const threads = okResults.length
          ? {
              ok: true as const,
              value: {
                watching: okResults.some((r) => r.ok && r.value.watching),
                stopped: okResults.some((r) => r.ok && r.value.stopped),
                threads: okResults.flatMap((r) => (r.ok ? r.value.threads : [])),
              },
            }
          : threadResults[0]!;
        if (threads.ok) {
          // Stale accounts' live rows never reach the merge, the reply
          // queue or the live info — a stale chat the agent still
          // reports must not rise again through a refresh.
          const liveThreads = svc.visibleThreads(stateRef.current, threads.value.threads);
          // They wrote to us first after our comment: the chat becomes a normal Messenger
          // chat, so the reply watcher has to learn about it.
          const turned = liveThreads.some(
            (t) =>
              t.channel === "messenger" &&
              stateRef.current.threads.find((x) => x.id === t.threadId)?.channel === "comment",
          );
          chatStoppedRef.current = !!threads.value.stopped;
          setChatStopped(!!threads.value.stopped);
          setState((prev) => svc.mergeLiveThreads(prev, liveThreads));
          if (turned) window.setTimeout(() => void value.sendChatWatch(), 0);
          const q: Record<string, { state: string; waitingSince: string | null }> = {};
          const info: Record<string, LiveInfo> = {};
          for (const t of liveThreads) {
            if (t.replyState) q[t.threadId] = { state: t.replyState, waitingSince: t.waitingSince ?? null };
            info[t.threadId] = {
              channel: t.channel ?? "messenger",
              linkPending: !!t.linkPending,
              problem: t.problem ?? "",
              problemText: t.problemText ?? "",
              assist: !!t.assist,
              unverified: !!t.unverified,
              events: t.events ?? [],
              comment: t.comment ?? null,
              review: t.review ?? null,
              friend: t.friend ?? "",
              friendStatus: t.friendStatus ?? "",
              friendDetail: t.friendDetail ?? "",
              accountRest: t.accountRest ?? "",
              holdCode: t.holdCode ?? "",
              holdReason: t.holdReason ?? t.hold ?? "",
              route: t.route ?? "",
              strategy: t.strategy ?? "",
              contactState: t.contactState ?? "",
              lastContactError: t.lastContactError ?? "",
              nextAttemptAt: t.nextAttemptAt ?? "",
            };
          }
          setReplyQueue((prev) => (JSON.stringify(prev) === JSON.stringify(q) ? prev : q));
          setLiveInfo((prev) => (JSON.stringify(prev) === JSON.stringify(info) ? prev : info));
          const lim = await chatLimits(s.settings.agentUrl, s.activeAccountId);
          if (lim.ok) setLimits((prev) => (JSON.stringify(prev) === JSON.stringify(lim.value) ? prev : lim.value));
        }
        return { online: true, watching: threads.ok ? threads.value.watching : health.value.watching };
      },
      sendChatWatch: async () => {
        if (chatStoppedRef.current) return false;
        if (chatWatchInFlight.current) return chatWatchInFlight.current;
        const run = (async () => {
          const s = stateRef.current;
          const workingAsAll = s.workingAsAll === true;
          let accountIds = workingAsAll
            ? s.accounts.filter((a) => a.status === "active"
              && !(s.staleAccountIds ?? []).includes(a.id)).map((a) => a.id)
            : [s.activeAccountId];
          // New/unlinked accounts (BT3 before its BitBrowser profile
          // is mapped) have no agent yet: never arm a watcher for
          // them and never show a busy failure. Once mapped, the
          // served list includes BT3 and arming happens normally.
          const agentsView = await agentsGet(s.settings.agentUrl);
          if (agentsView.ok && agentsView.value.backend === "bitbrowser") {
            const served = new Set(agentsView.value.agents
              .filter((a) => a.accountId && a.profileId)
              .map((a) => a.accountId));
            if (served.size > 0) {
              accountIds = accountIds.filter((id) => served.has(id));
            }
          }
          const failures: { accountId: string; text: string }[] = [];
          const results = await Promise.all(accountIds.map(async (accountId) => {
            if (chatStoppedRef.current) return false;
            if ((stateRef.current.workingAsAll === true) !== workingAsAll) return false;
            const account = s.accounts.find((a) => a.id === accountId);
            if (!accountId || !account) return true;
            const active = svc.threadsForAccount(s, accountId)
              .filter((t) => t.status === "active" && t.channel !== "comment");
            // Arm the watcher even with no active chats yet; the
            // agent persists it and restores it after restart.
            const r = await chatWatch(s.settings.agentUrl, {
              accountId,
              threads: active.map((t) => ({
                threadId: t.id, profileUrl: t.profileUrl,
                profileName: t.profileName, sourceType: t.sourceType,
                sourceText: t.sourceText, topic: t.topic ?? "",
                endGoal: t.endGoal ?? "",
              })),
              script: s.chatScript,
              topic: s.chatDefaults?.topic ?? "",
              endGoal: s.chatDefaults?.endGoal ?? "",
              model: s.settings.provider === "ollama" ? s.settings.model : "",
              ollamaUrl: s.settings.ollamaUrl,
              writeModel: s.settings.writeModel ?? "",
              reviewReplies: s.settings.reviewReplies ?? true,
              dailyCap: svc.dailyChatLimit(account, nowIso()),
            });
            if (!r.ok) {
              if (/chatting is stopped/i.test(r.error)) {
                chatStoppedRef.current = true;
                setChatStopped(true);
              } else if (!/not linked|no agent linked|stale account|agent is starting/i.test(r.error)) {
                failures.push({ accountId, text: `${account.name}: ${r.error}` });
              }
              return false;
            }
            return true;
          }));
          // A busy re-arm is not a failure when the watcher is
          // already armed: header can show watching 3/3 while a
          // redundant /chat/watch re-arm times out on BT1/BT2.
          // Recheck live activity and drop busy failures for
          // accounts already watching — never red-toast those.
          let liveFailures = failures;
          if (failures.some((f) =>
            /agent is busy|did not answer this request|took too long to answer/i.test(f.text))) {
            const live = await agentsGet(s.settings.agentUrl);
            if (live.ok) {
              const watching = new Set(live.value.agents
                .filter((a) => a.activity?.watching)
                .map((a) => a.accountId));
              liveFailures = failures.filter((f) =>
                !(/agent is busy|did not answer this request|took too long to answer/i.test(f.text)
                  && watching.has(f.accountId)));
            }
          }
          const failureText = liveFailures.map((f) => f.text).join(" · ");
          const busyOnly = failureText !== "" && liveFailures.every((f) =>
            /agent is busy|did not answer this request|took too long to answer/i.test(f.text));
          if (busyOnly) {
            // Refresh/startup can briefly contend with sidecars.
            // Retry silently; only a persistent busy failure is
            // actionable enough for a red toast.
            const busy = chatWatchBusy.current;
            if (busy.text === failureText) busy.count += 1;
            else chatWatchBusy.current = { text: failureText, count: 1, shown: false };
            if (chatWatchBusy.current.count >= 3 && !chatWatchBusy.current.shown) {
              toast.error(tr("Chat watcher failed: {error}", { error: failureText }));
              chatWatchBusy.current.shown = true;
            } else if (chatWatchRetry.current === null) {
              const delay = chatWatchBusy.current.count === 1 ? 5000 : 15000;
              chatWatchRetry.current = window.setTimeout(() => {
                chatWatchRetry.current = null;
                void value.sendChatWatch();
              }, delay);
            }
          } else {
            chatWatchBusy.current = { text: "", count: 0, shown: false };
            if (failureText && failureText !== chatWatchFailure.current) {
              toast.error(tr("Chat watcher failed: {error}", { error: failureText }));
            }
          }
          chatWatchFailure.current = failureText;
          return results.every(Boolean);
        })();
        chatWatchInFlight.current = run;
        try {
          return await run;
        } finally {
          if (chatWatchInFlight.current === run) chatWatchInFlight.current = null;
        }
      },
      stopAllChatting: async () => {
        const r = await chatStop(stateRef.current.settings.agentUrl);
        if (!r.ok) {
          toast.error(tr("Stop failed: {error}", { error: r.error }));
          return false;
        }
        chatStoppedRef.current = true;
        setChatStopped(true);
        setState((prev) => svc.cancelUnsent(prev));
        toast.success(tr("All chatting stopped"));
        return true;
      },
      approveDraft: async (threadId, text) => {
        const r = await draftApprove(stateRef.current.settings.agentUrl, threadId, text);
        if (!r.ok) {
          toast.error(tr("Could not approve: {error}", { error: r.error }));
          return false;
        }
        toast.success(tr("Reply approved — it will be sent soon"));
        setLiveInfo((prev) => (prev[threadId] ? { ...prev, [threadId]: { ...prev[threadId]!, review: null } } : prev));
        return true;
      },
      discardDraft: async (threadId) => {
        const r = await draftDiscard(stateRef.current.settings.agentUrl, threadId);
        if (!r.ok) {
          toast.error(tr("Could not discard: {error}", { error: r.error }));
          return false;
        }
        setLiveInfo((prev) => (prev[threadId] ? { ...prev, [threadId]: { ...prev[threadId]!, review: null } } : prev));
        return true;
      },
      dismissAudit: async (profileUrl) => {
        const r = await auditDismiss(stateRef.current.settings.agentUrl, profileUrl);
        if (!r.ok) {
          toast.error(tr("The agent could not be told: {error}", { error: r.error }));
          return false;
        }
        await syncAudit();
        toast.success(tr("Marked as a good lead"));
        return true;
      },
      cancelQueued: async (threadId) => {
        const r = await chatCancel(stateRef.current.settings.agentUrl, threadId);
        if (!r.ok) {
          toast.error(tr("Could not cancel: {error}", { error: r.error }));
          return false;
        }
        setState((prev) => svc.cancelUnsent(prev, threadId));
        toast.success(tr("Cancelled — nothing was sent"));
        return true;
      },
      auditProgress,
      chatStopped,
      resumeChatting: async () => {
        const r = await chatResume(stateRef.current.settings.agentUrl);
        if (!r.ok) {
          toast.error(tr("Could not resume: {error}", { error: r.error }));
          return false;
        }
        chatStoppedRef.current = false;
        setChatStopped(false);
        toast.success(tr("Chatting resumed"));
        void value.sendChatWatch();
        return true;
      },
      // --- Agent Control (no toasts — the page renders outcomes) ---
      refreshAgentStatus: async () => {
        const s = stateRef.current;
        const visible = s.accounts.filter((a) =>
          !(s.staleAccountIds ?? []).includes(a.id));
        const accountId = s.workingAsAll
          ? (visible.find((a) => a.id === s.defaultAccountId)?.id
            ?? visible[0]?.id ?? s.activeAccountId)
          : s.activeAccountId;
        let r = await agentStatus(s.settings.agentUrl, accountId);
        if (!r.ok && /agent is busy|did not answer|took too long|not answering/i.test(r.error)) {
          // Status is a health read and must not contradict the
          // header. Retry once silently, then fall back to the
          // aggregated agents view (same source as Agents online).
          await new Promise((resolve) => window.setTimeout(resolve, 750));
          r = await agentStatus(s.settings.agentUrl, accountId);
          if (!r.ok) {
            const agents = await agentsGet(s.settings.agentUrl);
            const entry = agents.ok
              ? agents.value.agents.find((a) => a.accountId === accountId && a.status === "running")
                ?? agents.value.agents.find((a) => a.status === "running")
              : undefined;
            if (entry) {
              return {
                ok: true as const,
                value: {
                  online: true,
                  profile: entry.profileId || entry.accountId,
                  profileExists: !!entry.profileId,
                  headed: false,
                  browser: entry.browser === "alive" || entry.browser === "dead"
                    ? entry.browser : "not-started" as const,
                  watching: !!entry.activity?.watching,
                  watchedThreads: 0,
                  chatStartBusy: false,
                  lastSessionCheck: null,
                  sendsToday: entry.sendsToday ?? 0,
                  sendsTodayDate: new Date().toISOString().slice(0, 10),
                  stableMode: entry.stableMode ?? null,
                  rest: entry.rest ?? null,
                },
              };
            }
          }
        }
        return r;
      },
      runAgentSessionCheck: () =>
        agentSessionCheck(
          stateRef.current.settings.agentUrl,
          stateRef.current.activeAccountId,
        ),
      relaunchAgentBrowser: () =>
        agentBrowserRelaunch(
          stateRef.current.settings.agentUrl,
          stateRef.current.activeAccountId,
        ),
      reloadAgentMessenger: () =>
        agentReloadMessenger(
          stateRef.current.settings.agentUrl,
          stateRef.current.activeAccountId,
        ),
      signInAgent: () =>
        agentSignin(
          stateRef.current.settings.agentUrl,
          stateRef.current.activeAccountId,
        ),
      unwatchAgent: () => agentUnwatch(stateRef.current.settings.agentUrl),
      refreshAgentLogs: () => agentLogs(stateRef.current.settings.agentUrl),
    };
  }, [state, hydrated, apply, replyQueue, liveInfo, limits, chatStopped, auditProgress, syncAudit, sheetError]);

  // Google Sheet leads with a chat: read what happened, then write it into the sheet.
  const live = useRef({ value, liveInfo });
  live.current = { value, liveInfo };

  // Auto sequence for every lead that lands in the Inbox — no waiting
  // for a choice and no approval step:
  //   1. friend request queued by itself (status shows at the top),
  //   2. the agent itself decides Messenger vs comment per client,
  //   3. the first message/comment is decided and sent by the agent.
  // Wrong-lead (auto-audit) chats and a stopped chat switch are the
  // only holds. A failed attempt (agent down, message still being
  // prepared, daily cap) is retried when the lead's message becomes
  // ready, otherwise once a minute — never in a tight loop.
  const autoSeqBusy = useRef(false);
  const autoSeqTried = useRef(new Map<string, { at: number; sig: string }>());
  const autoApproved = useRef(new Set<string>());
  useEffect(() => {
    if (!hydrated) return;
    const run = async () => {
      if (autoSeqBusy.current || chatStoppedRef.current) return;
      autoSeqBusy.current = true;
      try {
        const s = stateRef.current;
        // A first comment drafted earlier must not sit waiting for
        // approval: approve it by itself so the agent posts it.
        for (const [id, info] of Object.entries(live.current.liveInfo)) {
          if (info.comment?.state !== "review" || autoApproved.current.has(id)) continue;
          const th = s.threads.find((t) => t.id === id);
          if (!th || th.audit?.reason) continue;
          autoApproved.current.add(id);
          await commentApprove(s.settings.agentUrl, id);
        }
        const now = Date.now();
        const ids = s.threads
          .filter((t) => t.status === "not-started" && !t.audit?.reason)
          // Opener still being written: wait for it (the effect reruns
          // when it is ready) instead of racing the writer.
          .filter((t) => svc.leadForThread(s, t)?.firstMessageState !== "pending")
          // A manual New chat keeps its press-Send flow; the auto
          // sequence is for leads moved into the Inbox.
          .filter((t) => svc.leadForThread(s, t)?.reason !== "Added by you")
          .filter((t) => {
            const lead = svc.leadForThread(s, t);
            const sig = `${lead?.firstMessageState ?? ""}:${lead?.firstMessageVersion ?? ""}:${t.hold ?? ""}`;
            const tried = autoSeqTried.current.get(t.id);
            if (tried && tried.sig === sig && now - tried.at < 60000) return false;
            autoSeqTried.current.set(t.id, { at: now, sig });
            return true;
          })
          .map((t) => t.id);
        if (ids.length === 0) return;
        // 1) Friend request first, per own account.
        const byAccount = new Map<string, typeof s.threads>();
        for (const id of ids) {
          const t = s.threads.find((x) => x.id === id)!;
          if (!t.profileUrl) continue;
          const list = byAccount.get(t.accountId) ?? [];
          list.push(t);
          byAccount.set(t.accountId, list);
        }
        for (const [accountId, threads] of byAccount) {
          const r = await registerInboxClients(
            s.settings.agentUrl,
            accountId,
            threads.map((t) => ({
              threadId: t.id, accountId: t.accountId, profileUrl: t.profileUrl,
              profileName: t.profileName, sourceType: t.sourceType, sourceText: t.sourceText,
            })),
          );
          if (r.ok) for (const t of threads) registeredInbox.current.add(t.id);
        }
        // 2+3) Agent decides Messenger vs comment and sends, no approval.
        await live.current.value.startChats(ids, "auto");
      } finally {
        autoSeqBusy.current = false;
      }
    };
    void run();
    const every = window.setInterval(() => void run(), 15000);
    return () => window.clearInterval(every);
  }, [hydrated, state.threads, state.leads, chatStopped, liveInfo]);
  const sheetBusy = useRef(false);
  const hasSheetChats = state.threads.length > 0 && state.leads.some((l) => !!l.sheet);
  useEffect(() => {
    if (!hydrated || !hasSheetChats) return;
    const pass = async () => {
      if (sheetBusy.current) return;
      sheetBusy.current = true;
      try {
        await live.current.value.refreshChatLive();
        const s = stateRef.current;
        const comments: Record<string, string> = {};
        for (const [id, info] of Object.entries(live.current.liveInfo)) if (info.comment) comments[id] = info.comment.state;
        const push = s.settings.sheetPush ?? { completed: "", notFit: "", noResponse: "" };
        let failed = "";
        for (const w of sheet.pendingSheetWrites(s, comments, push).slice(0, 5)) {
          const r = await sheetUpdate(s.settings.agentUrl, w);
          if (r.ok) setState((prev) => sheet.applySheetWritten(prev, w.leadId, w.field, w.value));
          else failed = `${w.name}: ${r.error}`;
        }
        setSheetError(failed);
      } finally {
        sheetBusy.current = false;
      }
    };
    const first = window.setTimeout(() => void pass(), 4000);
    const every = window.setInterval(() => void pass(), 45000);
    return () => {
      window.clearTimeout(first);
      window.clearInterval(every);
    };
  }, [hydrated, hasSheetChats]);

  // Any lead waiting for its opening message (new, reloaded, or a flag just lifted) gets one.
  const pendingKey = state.leads.filter((l) => l.firstMessageState === "pending").map((l) => l.id).join(",");
  useEffect(() => {
    if (hydrated) void writeFirstMessages();
  }, [hydrated, pendingKey, writeFirstMessages]);

  const activeKey = state.threads
    .filter((t) => t.status === "active")
    .map((t) => t.id)
    .join(",");
  useEffect(() => {
    if (!hydrated) return;
    void value.sendChatWatch();
    const retry = window.setInterval(() => void value.sendChatWatch(), 60000);
    return () => window.clearInterval(retry);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeKey, hydrated, state.activeAccountId, state.workingAsAll]);

  // Reconcile browser-local accounts with the mapped accounts the
  // agent actually serves. A default browser may contain only old
  // Master while Chrome/agent serve BT1/BT2: import BT1/BT2 locally,
  // retain Master and all its data, but hide Master from the selector.
  // This runs in Working-as-all too; the old effect stopped there,
  // which left Master in the dropdown in the partner screenshot.
  useEffect(() => {
    if (!hydrated) return;
    let off = false;
    const reconcile = async () => {
      const r = await agentsGet(stateRef.current.settings.agentUrl);
      if (off || !r.ok) return;
      const served = (r.value.agents ?? []).filter((a) =>
        a.accountId && (r.value.backend !== "bitbrowser" || a.profileId));
      if (served.length === 0) return;
      const servedIds = served.map((a) => a.accountId);
      setState((s) => {
        const servedLocal = s.accounts.some((a) => servedIds.includes(a.id));
        const known = s.agentKnownAccountIds?.length
          ? s.agentKnownAccountIds
          : servedLocal
            // BT1/BT2 already local + extra BT3: BT3 is a new
            // unlinked account, not stale Master. Keep it visible
            // for mapping; baseline is only served local accounts.
            ? s.accounts.filter((a) => servedIds.includes(a.id)).map((a) => a.id)
            : s.accounts.map((a) => a.id);
        const accounts = [...s.accounts];
        for (const entry of served) {
          if (accounts.some((a) => a.id === entry.accountId)) continue;
          accounts.push({
            id: entry.accountId,
            name: entry.accountName || entry.facebookName || entry.accountId,
            facebookName: entry.facebookName || entry.accountName || "",
            status: (["active", "paused", "blocked"].includes(entry.accountStatus ?? "")
              ? entry.accountStatus : "active") as AccountStatus,
            createdAt: entry.accountCreatedAt || nowIso(),
            facebookCreatedAt: null,
          });
        }
        const latestServedCreated = Math.max(0, ...accounts
          .filter((a) => servedIds.includes(a.id))
          .map((a) => Date.parse(a.createdAt) || 0));
        const staleAccountIds = known.filter((id) => {
          const account = accounts.find((a) => a.id === id);
          if (!account || servedIds.includes(id)) return false;
          // Rescue BT3 if an older build already marked it stale:
          // a newer-than-served local account is awaiting mapping.
          return !(servedLocal
            && (Date.parse(account.createdAt) || 0) > latestServedCreated);
        });
        const agentKnownAccountIds = [...new Set([...known, ...servedIds])];
        const activeStale = staleAccountIds.includes(s.activeAccountId)
          || !accounts.some((a) => a.id === s.activeAccountId);
        const defaultStale = staleAccountIds.includes(s.defaultAccountId)
          || !accounts.some((a) => a.id === s.defaultAccountId);
        const next = {
          ...s,
          accounts,
          staleAccountIds,
          agentKnownAccountIds,
          activeAccountId: activeStale ? servedIds[0]! : s.activeAccountId,
          defaultAccountId: defaultStale ? servedIds[0]! : s.defaultAccountId,
          workingAsAll: s.workingAsAll || activeStale,
        };
        return JSON.stringify(next) === JSON.stringify(s) ? s : next;
      });
    };
    void reconcile();
    const every = window.setInterval(() => void reconcile(), 45000);
    return () => {
      off = true;
      window.clearInterval(every);
    };
  }, [hydrated, state.settings.agentUrl]);

  return <StoreContext.Provider value={value}>{children}</StoreContext.Provider>;
}

export function useStore() {
  const ctx = useContext(StoreContext);
  if (!ctx) throw new Error("useStore must be used inside StoreProvider");
  return ctx;
}

/** Data scoped to the account picked in the header. */
export function useActiveAccountData() {
  const { state } = useStore();
  const id = state.activeAccountId;
  return useMemo(
    () => ({
      accountId: id,
      posts: state.posts.filter((p) => p.accountId === id),
      leads: state.leads.filter((l) => l.accountId === id),
      joinedSources: state.sources.filter((s) => s.joinedByAccountId === id),
      threads: state.threads.filter((t) => t.accountId === id),
    }),
    [state, id],
  );
}
