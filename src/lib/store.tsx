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

import {
  agentBrowserRelaunch,
  agentLogs,
  agentReloadMessenger,
  agentSessionCheck,
  agentSignin,
  agentStatus,
  agentUnwatch,
  chatComplete,
  chatFirstMessage,
  chatForget,
  chatInstructions,
  chatStartBatch,
  chatHealth,
  chatMessagesPage,
  chatStart,
  chatStop,
  chatThreads,
  chatWatch,
} from "./chat-client";
import type {
  AgentReloadResult,
  AgentStatus,
  ChatResult,
  SessionCheckResult,
} from "./chat-client";
import * as svc from "./leadhunter-service";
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
  /** Add one source by hand (name, Facebook link, member count). Type is derived from the link. */
  addSource: (input: { name: string; url: string; memberCount: number }) => boolean;
  /** Remove a source from LeadHunter only (its posts and derived leads go too). It stays joined on Facebook. */
  deleteSource: (sourceId: string) => boolean;
  runAnalysis: (postIds: string[]) => svc.AnalysisResult;
  saveLeads: (leads: Lead[], postCount: number) => void;
  setLeadStatus: (leadId: string, status: LeadStatus) => void;
  /** "Select All To Initiate Chat": start a chat with every lead that
   * has none yet. The agent sends the opening messages one at a
   * time with human pauses, inside the daily limit. */
  initiateLeadChats: () => Promise<{
    queued: number;
    waitingForMessage: number;
    alreadyChatted: number;
    badLink: number;
    error?: string;
  }>;
  /** Remove a wrongly picked lead from Leads (only when no chat exists). */
  removeLead: (leadId: string) => boolean;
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
  }) => { thread: ChatThread; firstMessageId: string; state: AppState } | null;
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

const StoreContext = createContext<StoreValue | null>(null);

export function StoreProvider({ children }: { children: ReactNode }) {
  const [state, setState] = useState<AppState>(() => createSeedState());
  const [hydrated, setHydrated] = useState(false);
  const stateRef = useRef(state);
  stateRef.current = state;
  const firstTemplates = useRef<Record<string, string>>({});
  const [replyQueue, setReplyQueue] = useState<
    Record<string, { state: string; waitingSince: string | null }>
  >({});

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
          postText: lead.contextText ?? "",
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
        setState((prev) =>
          svc.setLeadFirstMessage(
            prev,
            lead.id,
            r.value.text,
            r.value.source === "ai" ? "ready" : "fallback",
            true,
            r.value.source === "ai" && r.value.promptVersion ? { version: r.value.promptVersion } : {},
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
      setState({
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
        settings: svc.mergeSettings(createDefaultSettings(), s.settings),
      });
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
    ): Promise<boolean> => {
      const s = stateOverride ?? stateRef.current;
      const account = s.accounts.find((a) => a.id === thread.accountId);
      if (!account) return false;
      const message = svc
        .messagesForThread(s, thread.id)
        .find((m) => m.id === messageId);
      if (!message) return false;
      const aiFirstNow =
        message.role === "agent" &&
        svc.messagesForThread(s, thread.id).filter((m) => m.role === "agent").length <= 1;
      if (aiFirstNow) {
        firstTemplates.current[messageId] = firstTemplates.current[messageId] ?? message.text;
        setState((prev) => ({
          ...prev,
          chatMessages: prev.chatMessages.map((m) =>
            m.id === messageId ? { ...m, text: "The AI is writing the first message…" } : m,
          ),
        }));
      }
      const r = await chatStart(s.settings.agentUrl, {
        accountId: thread.accountId,
        threadId: thread.id,
        messageId,
        profileUrl: thread.profileUrl,
        profileName: thread.profileName,
        sourceType: thread.sourceType,
        sourceText: thread.sourceText,
        firstMessage: firstTemplates.current[messageId] ?? message.text,
        aiFirst: svc.messagesForThread(s, thread.id).filter((m) => m.role === "agent").length <= 1,
        script: s.chatScript,
        // Chat AI is always the local model (Ollama), never a cloud one.
        model: s.settings.provider === "ollama" ? s.settings.model : "",
        ollamaUrl: s.settings.ollamaUrl,
        ...(thread.topic ? { topic: thread.topic } : {}),
        ...(thread.endGoal ? { endGoal: thread.endGoal } : {}),
        dailyCap: svc.dailyChatLimit(account, nowIso()),
      });
      if (!r.ok) {
        toast.error(tr("Messenger send failed: {error}", { error: r.error }));
        const original = firstTemplates.current[messageId];
        if (original) {
          setState((prev) => ({
            ...prev,
            chatMessages: prev.chatMessages.map((m) =>
              m.id === messageId ? { ...m, text: original } : m,
            ),
          }));
        }
        return false;
      }
      const marked = svc.markMessageDelivery(
        stateRef.current,
        messageId,
        "pending-messenger",
      );
      if (marked.ok) setState(marked.value);
      const isAiFirst =
        message.role === "agent" &&
        svc.messagesForThread(s, thread.id).filter((m) => m.role === "agent").length <= 1;
      if (Boolean(isAiFirst) && Boolean(0)) {
        firstTemplates.current[messageId] = firstTemplates.current[messageId] ?? message.text;
        setState((prev) => ({
          ...prev,
          chatMessages: prev.chatMessages.map((m) =>
            m.id === messageId ? { ...m, text: "The AI is writing the first message…" } : m,
          ),
        }));
      }
      return true;
    };
    return {
      state,
      hydrated,
      activeAccount: state.accounts.find((a) => a.id === activeId),
      setActiveAccount: (id) => setState((s) => ({ ...s, activeAccountId: id })),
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
      initiateLeadChats: async () => {
        const s = stateRef.current;
        const accountId = s.activeAccountId;
        const account = s.accounts.find((a) => a.id === accountId);
        const empty = { queued: 0, waitingForMessage: 0, alreadyChatted: 0, badLink: 0 };
        if (!account) return { ...empty, error: "Create an account first." };
        // Opening messages written by an older prompt (and not edited by
        // you) are rewritten NOW, with the current prompt, before anything goes out.
        const stale = svc.markStaleFirstMessages(s, accountId);
        if (stale.count > 0) {
          toast(tr("Refreshing {n} opening message(s) with the latest prompt…", { n: stale.count }));
          stateRef.current = stale.state;
          setState(stale.state);
          await writeFirstMessages();
          // The rewritten messages reach stateRef on the next render: wait for
          // them (at most ~3 s; an agent that is down leaves them pending).
          const waitingFor = new Set(stale.ids);
          for (
            let i = 0;
            i < 60 &&
            stateRef.current.leads.some((l) => waitingFor.has(l.id) && l.firstMessageState === "pending");
            i++
          )
            await new Promise((res) => window.setTimeout(res, 50));
        }
        const fresh = stateRef.current;
        const plan = svc.planLeadChats(fresh, accountId);
        const counts = {
          waitingForMessage: plan.waitingForMessage,
          alreadyChatted: plan.alreadyChatted,
          badLink: plan.badLink,
        };
        if (plan.eligible.length === 0) return { queued: 0, ...counts };
        const cap = svc.dailyChatLimit(account, nowIso());
        if (cap <= 0) {
          return {
            queued: 0,
            ...counts,
            error: "This account is too new to send messages yet (daily limit is 0).",
          };
        }
        const made = svc.createLeadChats(fresh, accountId, plan.eligible, newId, nowIso());
        if (made.started.length === 0) return { queued: 0, ...counts };
        setState(made.state);
        const r = await chatStartBatch(
          s.settings.agentUrl,
          made.started.map(({ thread, messageId, lead }) => ({
            accountId,
            threadId: thread.id,
            messageId,
            profileUrl: thread.profileUrl,
            profileName: thread.profileName,
            sourceType: thread.sourceType,
            sourceText: thread.sourceText,
            firstMessage: lead.firstMessage ?? "",
            dailyCap: cap,
          })),
        );
        if (!r.ok) {
          // Agent down: the chats stay in the Inbox as drafts you can send later.
          setState((prev) => ({
            ...prev,
            chatMessages: prev.chatMessages.map((m) =>
              made.started.some((x) => x.messageId === m.id) ? { ...m, delivery: "in-app" } : m,
            ),
          }));
          return { queued: 0, ...counts, error: r.error };
        }
        const rejected = new Set(r.value.rejected.map((x) => x.threadId));
        if (rejected.size > 0) {
          setState((prev) => ({
            ...prev,
            chatMessages: prev.chatMessages.map((m) =>
              made.started.some((x) => x.messageId === m.id && rejected.has(x.thread.id))
                ? { ...m, delivery: "in-app" }
                : m,
            ),
          }));
        }
        void value.sendChatWatch(); // so replies are answered
        return { queued: r.value.queued, ...counts };
      },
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
        const firstMessageId = newId("msg");
        const r = svc.createChatThread(
          s,
          { ...input, id: newId("thread") },
          accountId,
          firstMessageId,
          nowIso(),
        );
        if (!r.ok) {
          toast.error(tr(r.error));
          return null;
        }
        setState(r.value.state);
        toast.success(tr("Chat started with {name}", { name: r.value.thread.profileName }));
        return { thread: r.value.thread, firstMessageId, state: r.value.state };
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
        const handedOver = await deliver(thread, messageId, shown);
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
        const health = await chatHealth(s.settings.agentUrl);
        if (!health.ok) return { online: false, watching: false };
        const threads = await chatThreads(s.settings.agentUrl, {
          light: true,
          ...(openThreadId ? { openThreadId } : {}),
        });
        if (threads.ok) {
          setState((prev) => svc.mergeLiveThreads(prev, threads.value.threads));
          const q: Record<string, { state: string; waitingSince: string | null }> = {};
          for (const t of threads.value.threads)
            if (t.replyState) q[t.threadId] = { state: t.replyState, waitingSince: t.waitingSince ?? null };
          setReplyQueue((prev) => (JSON.stringify(prev) === JSON.stringify(q) ? prev : q));
        }
        return { online: true, watching: threads.ok ? threads.value.watching : health.value.watching };
      },
      sendChatWatch: async () => {
        const s = stateRef.current;
        const accountId = s.activeAccountId;
        const account = s.accounts.find((a) => a.id === accountId);
        if (!accountId || !account) return false;
        const active = svc
          .threadsForAccount(s, accountId)
          .filter((t) => t.status === "active");
        if (active.length === 0) return true; // nothing to watch
        const r = await chatWatch(s.settings.agentUrl, {
          accountId,
          threads: active.map((t) => ({
            threadId: t.id,
            profileUrl: t.profileUrl,
            profileName: t.profileName,
            sourceType: t.sourceType,
            sourceText: t.sourceText,
            topic: t.topic ?? "",
            endGoal: t.endGoal ?? "",
          })),
          script: s.chatScript,
          // Replies are written by the local model (Ollama) only.
          model: s.settings.provider === "ollama" ? s.settings.model : "",
          ollamaUrl: s.settings.ollamaUrl,
          dailyCap: svc.dailyChatLimit(account, nowIso()),
        });
        if (!r.ok) {
          toast.error(tr("Chat watcher failed: {error}", { error: r.error }));
          return false;
        }
        return true;
      },
      stopAllChatting: async () => {
        const r = await chatStop(stateRef.current.settings.agentUrl);
        if (!r.ok) {
          toast.error(tr("Stop failed: {error}", { error: r.error }));
          return false;
        }
        toast.success(tr("All chatting stopped"));
        return true;
      },
      // --- Agent Control (no toasts — the page renders outcomes) ---
      refreshAgentStatus: () =>
        agentStatus(
          stateRef.current.settings.agentUrl,
          stateRef.current.activeAccountId,
        ),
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
  }, [state, hydrated, apply, replyQueue]);

  // After a reload: finish any opening messages still pending.
  useEffect(() => {
    if (hydrated) void writeFirstMessages();
  }, [hydrated, writeFirstMessages]);

  const activeKey = state.threads
    .filter((t) => t.status === "active")
    .map((t) => t.id)
    .join(",");
  useEffect(() => {
    if (hydrated && activeKey) void value.sendChatWatch();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeKey, hydrated]);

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
