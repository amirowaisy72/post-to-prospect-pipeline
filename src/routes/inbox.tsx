import { createFileRoute, Link } from "@tanstack/react-router";
import {
  AlertCircle,
  ArrowLeft,
  Ban,
  Check,
  CheckCheck,
  CheckCircle2,
  Clock,
  ExternalLink,
  Flag,
  MessageSquarePlus,
  PanelRightClose,
  PanelRightOpen,
  Search,
  Send,
  Sparkles,
  Trash2,
  UserPlus,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { toast } from "sonner";

import { AgentHelpCard } from "@/components/agent-help-card";
import { ChatStoppedBanner } from "@/components/chat-stopped-banner";
import { AgentQuestionsCard } from "@/components/agent-questions-card";
import { AgentSchedulesCard } from "@/components/agent-schedules-card";
import { cleanFbLink, FbLink } from "@/components/fb-link";
import { assistCancel, assistConfirm, assistStart, chatRetry, commentEligibility, followUpSweep, friendRecheck, shotUrl } from "@/lib/chat-client";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { EmptyState } from "@/components/page-header";
import { tAgent, useLang, useT } from "@/lib/i18n";
import { dailyChatLimit, leadForThread, outreachSettings, profileUrlForThread, sendStatusCaption, threadsForAccount, visibleThreads as visibleAccountThreads } from "@/lib/leadhunter-service";
import { useActiveAccountData, useStore } from "@/lib/store";
import type { ChatMessage, ChatThread, InboxSourceType } from "@/lib/types";

export const Route = createFileRoute("/inbox")({
  head: () => ({
    meta: [
      { title: "Inbox — LeadHunter" },
      { name: "description", content: "Chat with the leads you started a conversation with." },
      { property: "og:title", content: "Inbox — LeadHunter" },
      { property: "og:description", content: "Chat with the leads you started a conversation with." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: InboxPage,
});

type View = "all" | "approval" | "not-started" | "active" | "completed" | "done" | "attention";
const PAGE_OF_MESSAGES = 50;
const LIST_LIMIT = 100;
const READ_KEY = "leadhunter:inbox-read";

const readMap = (): Record<string, string> => {
  try {
    const raw = window.localStorage.getItem(READ_KEY);
    const v = raw ? (JSON.parse(raw) as unknown) : {};
    return v && typeof v === "object" ? (v as Record<string, string>) : {};
  } catch {
    return {};
  }
};
const writeMap = (m: Record<string, string>) => {
  try {
    window.localStorage.setItem(READ_KEY, JSON.stringify(m));
  } catch {
    /* storage can be blocked: unread badges then reset on reload */
  }
};

const initials = (name: string) =>
  name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((p) => p[0]!.toUpperCase())
    .join("") || "?";

const dayKey = (iso: string) => {
  const d = new Date(iso);
  return `${d.getFullYear()}-${d.getMonth()}-${d.getDate()}`;
};

/* ------------------------------------------------------------------ */
/* Hold badges: every wait says WHY, by name.                          */
/*                                                                     */
/* Live fault: every hold rendered as "Comment: sending" or            */
/* "Sending to Messenger" with no reason, so a gate hold, a daily     */
/* cap, a review, a comment route, waiting for friend acceptance, a   */
/* wrong account, pending approval, verifying and plain queued all   */
/* looked identical — and "sending" was claimed when nothing was      */
/* being sent. These pure functions map whatever status fields exist  */
/* (thread hold, comment state/lastError, friend status, problem,     */
/* message send stage, review/duplicate/audit) to a named badge.      */
/* They also read defensive future fields (holdCode, holdReason,      */
/* route, stage, waitingFor, gateReason, capState, accountMismatch,   */
/* comment.holdCode) so the badge sharpens as soon as the backend     */
/* sends them, with no UI change. "sending" is only returned when a   */
/* real sending/posting stage is present.                             */
/* ------------------------------------------------------------------ */

export type HoldReason =
  | "gate"
  | "cap"
  | "review"
  | "route-comment"
  | "route-messenger"
  | "wait-acceptance"
  | "wrong-account"
  | "pending-approval"
  | "verifying"
  | "queued"
  | "sending"
  | "failed"
  | "sent";

export interface HoldBadge {
  reason: HoldReason;
  /** English source label; the component passes it through t(). */
  label: string;
  variant: "info" | "success" | "danger" | "warning" | "neutral";
  /** Full plain reason for the tooltip ('' when the label says it all). */
  title: string;
}

export interface HoldBadgeInput {
  [key: string]: unknown;
  hold?: string | undefined;
  channel?: string | undefined;
  accountId?: string;
  activeAccountId?: string;
  workingAsAll?: boolean;
  friendStatus?: string;
  friendDetail?: string;
  problem?: string;
  problemText?: string;
  unverified?: boolean;
  linkPending?: boolean;
  review?: { reason?: string } | null;
  duplicateReview?: { pointReached?: string } | null;
  audit?: { reason?: string } | null;
  comment?: {
    state?: string;
    lastError?: string;
    [key: string]: unknown;
  } | null;
  lastMessage?: {
    delivery?: string;
    sendStage?: string | null;
    sendStageDetail?: string | null;
  } | null;
}

const fieldStr = (o: Record<string, unknown> | null | undefined, ...keys: string[]): string => {
  for (const k of keys) {
    const v = o?.[k];
    if (typeof v === "string" && v.trim()) return v.trim();
  }
  return "";
};

const REASON_LABEL: Record<HoldReason, string> = {
  gate: "send gate",
  cap: "daily cap",
  review: "needs your review",
  "route-comment": "comment approach queued",
  "route-messenger": "route is Messenger",
  "wait-acceptance": "waiting for friend acceptance",
  "wrong-account": "wrong account",
  "pending-approval": "pending approval",
  verifying: "verifying sent",
  queued: "queued",
  sending: "sending",
  failed: "failed",
  sent: "sent",
};

const REASON_VARIANT: Record<HoldReason, HoldBadge["variant"]> = {
  gate: "warning",
  cap: "warning",
  review: "warning",
  "route-comment": "info",
  "route-messenger": "info",
  "wait-acceptance": "info",
  "wrong-account": "warning",
  "pending-approval": "warning",
  verifying: "info",
  queued: "neutral",
  sending: "info",
  failed: "danger",
  sent: "success",
};

/** Classify a plain hold/error sentence into a named reason. */
export function classifyHoldText(text: string): HoldReason | null {
  const s = ` ${(text || "").toLowerCase()} `;
  if (!s.trim()) return null;
  if (/pending[^.]*approv|waiting for[^.]*(group )?admin|admin approval/.test(s)) return "pending-approval";
  if (/wrong account|another account|already (tried|contacted) by|handled by another|duplicate/.test(s)) return "wrong-account";
  if (/daily[^.]*\b(cap|limit)\b|cap reached|limit reached|message request limit|new chats paused/.test(s)) return "cap";
  if (/route is not comment|strategy is messenger|route[^.]*messenger/.test(s)) return "route-messenger";
  if (/route is not messenger|strategy is comment|route[^.]*comment/.test(s)) return "route-comment";
  if (/waiting for (friend )?acceptance|not accepted yet|friend request[^.]*waiting|wait[^.]*accept/.test(s)) return "wait-acceptance";
  if (/send gate|pre-send|does not belong|written again|origin|forbidden|gate (refused|said|held)|held by the gate|friend request goes before|friend-first|before any outreach/.test(s)) return "gate";
  if (/unverified|not verified|verifying|maybe[- ]sent|link (will appear|pending)/.test(s)) return "verifying";
  if (/needs your review|waiting approval|your approval|review/.test(s)) return "review";
  if (/queued|in queue|waiting its turn|waiting: |contact already|paused/.test(s)) return "queued";
  return null;
}

const badge = (reason: HoldReason, prefix: string, title = ""): HoldBadge => ({
  reason,
  label: `${prefix}${REASON_LABEL[reason]}`,
  variant: REASON_VARIANT[reason],
  title,
});

/** Structured future fields win over text classification. */
function structuredReason(input: HoldBadgeInput): HoldReason | null {
  const code = fieldStr(input, "holdCode", "hold_code", "waitingFor", "waiting_for", "capState", "gateReason")
    .toLowerCase()
    .replace(/[_\s]+/g, "-");
  const known: HoldReason[] = [
    "gate", "cap", "review", "route-comment", "route-messenger", "wait-acceptance",
    "wrong-account", "pending-approval", "verifying", "queued",
  ];
  if ((known as string[]).includes(code)) return code as HoldReason;
  if (code === "friend-acceptance" || code === "acceptance") return "wait-acceptance";
  if (input["accountMismatch"] === true) return "wrong-account";
  const route = fieldStr(input, "route", "strategy").toLowerCase();
  const stage = fieldStr(input, "stage").toLowerCase();
  if (route === "wait" || stage.includes("waiting")) return "wait-acceptance";
  return null;
}

function holdTextOf(input: HoldBadgeInput): string {
  return (
    fieldStr(input, "hold", "holdReason", "hold_reason", "reason", "gateReason") ||
    input.comment?.lastError?.trim() ||
    fieldStr(input.comment ?? undefined, "holdReason", "hold_reason") ||
    input.problemText?.trim() ||
    input.friendDetail?.trim() ||
    ""
  );
}

/** The comment approach badge: named reason, never a bare "sending"
 * for a comment that is only queued/held. */
export function commentBadgeFor(input: HoldBadgeInput): HoldBadge | null {
  const c = input.comment ?? null;
  const channel = input.channel ?? "";
  if (!c && channel !== "comment") return null;
  const state = (c?.state ?? "").toLowerCase();
  const heldText = c?.lastError?.trim() || holdTextOf(input);
  const held = structuredReason(input) ?? classifyHoldText(heldText);
  switch (state) {
    case "posted":
    case "followed-up":
    case "replied":
    case "no-response":
    case "they-messaged":
      return { reason: "sent", label: "Comment: sent", variant: "success", title: "" };
    case "failed":
      return held && held !== "queued"
        ? badge(held, "Comment held: ", heldText)
        : { reason: "failed", label: "Comment: failed", variant: "danger", title: heldText };
    case "review":
      return { reason: "review", label: "Comment: waiting approval", variant: "warning", title: heldText };
    case "pending":
      // Facebook is holding the comment for approval: not sent yet.
      return { reason: "pending-approval", label: "Comment: pending approval", variant: "warning", title: heldText };
    case "sending":
    case "posting":
      return { reason: "sending", label: "Comment: sending", variant: "info", title: "" };
    case "approved":
      return held
        ? badge(held, "Comment held: ", heldText)
        : { reason: "queued", label: "Comment: approved, queued", variant: "info", title: "" };
    case "queued":
      return held && held !== "queued"
        ? badge(held, "Comment held: ", heldText)
        : { reason: "queued", label: "Comment: queued", variant: "info", title: heldText };
    default:
      // Channel is comment but no comment action exists yet: it is
      // waiting to be drafted/queued, or held for a named reason.
      if (held) return badge(held, "Comment held: ", heldText);
      if (input.friendStatus === "sent") return badge("wait-acceptance", "Comment: ");
      return { reason: "queued", label: "Comment: queued", variant: "info", title: "" };
  }
}

/** The Messenger first-message badge from the message's real stage. */
export function messengerBadgeFor(input: HoldBadgeInput): HoldBadge | null {
  const m = input.lastMessage;
  if (!m || m.delivery !== "pending-messenger") return null;
  const stage = (m.sendStage ?? "").toLowerCase();
  const detail = (m.sendStageDetail ?? "").trim();
  const held = structuredReason(input) ?? classifyHoldText(detail) ?? classifyHoldText(holdTextOf(input));
  if (/verif/.test(stage)) return badge("verifying", "Messenger: ", detail);
  if (stage && stage !== "queued") return badge("sending", "Messenger: ", detail);
  if (held && held !== "queued") return badge(held, "Messenger held: ", detail || holdTextOf(input));
  // Pending with no live stage is queued with the agent — it is
  // not being sent yet, and must not claim "Sending to Messenger".
  return { reason: "queued", label: "Messenger: queued", variant: "neutral", title: detail };
}

/** The overall named hold for a chat row/header, or null when
 * nothing is held. Comment-specific holds are left to
 * commentBadgeFor unless there is no comment badge to show them. */
export function holdBadgeFor(input: HoldBadgeInput): HoldBadge | null {
  if (input.audit?.reason) return badge("review", "Held: ", input.audit.reason);
  if (input.duplicateReview) {
    return badge("wrong-account", "Held: ", input.duplicateReview.pointReached ?? "");
  }
  if (!input.workingAsAll && input.accountId && input.activeAccountId && input.accountId !== input.activeAccountId) {
    return badge("wrong-account", "Held: ");
  }
  if (input.review) return badge("review", "Held: ", input.review.reason ?? "");
  const structured = structuredReason(input);
  const text = holdTextOf(input);
  const classified = structured ?? classifyHoldText(text);
  if (classified && classified !== "queued") return badge(classified, "Held: ", text);
  if (input.problem) {
    const r = classifyHoldText(input.problemText ?? "") ?? classifyHoldText(input.problem);
    return r ? badge(r, "Held: ", input.problemText ?? "") : { reason: "failed", label: "Held: problem", variant: "danger", title: input.problemText ?? "" };
  }
  if (input.unverified || input.linkPending) return badge("verifying", "Held: ");
  if (input.friendStatus === "capped") return badge("cap", "Held: friend ", input.friendDetail ?? "");
  if (input.friendStatus === "waiting") {
    const r = classifyHoldText(input.friendDetail ?? "") ?? "wrong-account";
    return badge(r, "Held: ", input.friendDetail ?? "");
  }
  const messenger = messengerBadgeFor(input);
  if (messenger) return messenger;
  if (classified === "queued") return badge("queued", "Held: ", text);
  return null;
}

/** Timeline proof thumbnails: message/comment/friend events carry
 * proof screenshots; problem/error events carry problem shots. */
export function proofLabelForEvent(kind: string): string | null {
  if (["friend", "comment", "sent", "message", "reply", "info"].includes(kind)) return "Proof screenshot";
  if (["problem", "error"].includes(kind)) return "Screenshot of the problem";
  return null;
}


function Avatar({ name, size = "md" }: { name: string; size?: "md" | "lg" }) {
  return (
    <span
      className={`grid shrink-0 place-items-center rounded-full bg-primary/15 font-semibold text-primary ${
        size === "lg" ? "size-11 text-sm" : "size-9 text-xs"
      }`}
      aria-hidden="true"
    >
      {initials(name)}
    </span>
  );
}

function DeliveryIcon({ m }: { m: ChatMessage }) {
  if (m.role !== "agent") return null;
  if (m.delivery === "sent") return <CheckCheck className="size-3 text-success" aria-hidden="true" />;
  if (m.delivery === "failed") return <AlertCircle className="size-3 text-destructive" aria-hidden="true" />;
  if (m.delivery === "pending-messenger") return <Clock className="size-3" aria-hidden="true" />;
  return <Check className="size-3" aria-hidden="true" />;
}

function InboxPage() {
  const {
    state,
    createChatThread,
    addChatMessage,
    setThreadStatus,
    startChatDelivery,
    sendOwnMessage,
    deleteChatThread,
    refreshChatLive,
    loadOlderMessages,
    sendChatWatch,
    stopAllChatting,
    completeThread,
    updateThreadInstructions,
    replyQueue,
    liveInfo,
    limits,
    cancelQueued,
    approveDraft,
    discardDraft,
    dismissAudit,
    approveComment,
    rejectComment,
    resolveDuplicateReview,
    startChats,
    reachViaComment,
  } = useStore();
  const t = useT();
  const { lang } = useLang();
  const { accountId } = useActiveAccountData();
  const account = state.accounts.find((a) => a.id === accountId);
  const workingAsAll = !!state.workingAsAll;
  const accountLabelOf = (id: string) => {
    const a = state.accounts.find((x) => x.id === id);
    return a ? `${a.name} · ${a.facebookName}` : id;
  };

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [draftEdit, setDraftEdit] = useState<Record<string, string>>({});
  const [joinedMap, setJoinedMap] = useState<Record<string, boolean>>({});
  const [view, setView] = useState<View>("all");
  const [search, setSearch] = useState("");
  const [listLimit, setListLimit] = useState(LIST_LIMIT);
  const [detailsOpen, setDetailsOpen] = useState(true);
  const [mobileDetails, setMobileDetails] = useState(false);
  const [newOpen, setNewOpen] = useState(false);
  const [profileUrl, setProfileUrl] = useState("");
  const [profileName, setProfileName] = useState("");
  const [sourceType, setSourceType] = useState<InboxSourceType>("comment");
  const [sourceText, setSourceText] = useState("");
  const [sourceUrl, setSourceUrl] = useState("");
  const [shortlistNote, setShortlistNote] = useState("");
  const [formError, setFormError] = useState("");
  const [replyText, setReplyText] = useState("");
  const [ownText, setOwnText] = useState("");
  const [topicText, setTopicText] = useState("");
  const [goalText, setGoalText] = useState("");
  const [agentOnline, setAgentOnline] = useState<boolean | null>(null);
  const [watching, setWatching] = useState(false);
  const [sending, setSending] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [shown, setShown] = useState(PAGE_OF_MESSAGES);
  const [olderBusy, setOlderBusy] = useState(false);
  const [noMoreOlder, setNoMoreOlder] = useState(false);
  const [readAt, setReadAt] = useState<Record<string, string>>({});
  // Two-click in-page delete confirm: first click arms, second deletes (8 s).
  const [armedOpen, setArmedOpen] = useState(false);
  const [armedRowId, setArmedRowId] = useState<string | null>(null);
  const armTimer = useRef<number | null>(null);
  const scrollRef = useRef<HTMLDivElement>(null);
  const stickRef = useRef(true);
  useEffect(
    () => () => {
      if (armTimer.current) window.clearTimeout(armTimer.current);
    },
    [],
  );

  // Switching account resets the page.
  useEffect(() => {
    setSelectedId(null);
    setNewOpen(false);
    setArmedOpen(false);
    setArmedRowId(null);
  }, [accountId, workingAsAll]);

  // Light polling of the agent: small answers, faster while a chat is open.
  const liveRef = useRef({ refreshChatLive, sendChatWatch });
  liveRef.current = { refreshChatLive, sendChatWatch };
  useEffect(() => {
    let cancelled = false;
    const poll = () => {
      void liveRef.current.refreshChatLive(selectedId ?? undefined).then((r) => {
        if (cancelled) return;
        setAgentOnline(r.online);
        setWatching(r.watching);
        if (r.online && !r.watching) {
          void liveRef.current.sendChatWatch().then((ok) => {
            if (!cancelled && ok) setWatching(true);
          });
        }
      });
    };
    poll();
    const timer = window.setInterval(poll, selectedId ? 4000 : 10000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [accountId, selectedId]);

  // One pass over the messages: per-chat lists (sorted) for the whole page.
  const byThread = useMemo(() => {
    const map = new Map<string, ChatMessage[]>();
    for (const m of state.chatMessages) {
      const list = map.get(m.threadId);
      if (list) list.push(m);
      else map.set(m.threadId, [m]);
    }
    for (const list of map.values()) list.sort((a, b) => a.createdAt.localeCompare(b.createdAt));
    return map;
  }, [state.chatMessages]);

  // Working as all: every account's chats in one combined list (like
  // Leads). An individual account shows only its own chats. Stale
  // accounts' chats (Master) are hidden, never deleted.
  const allThreads = useMemo(
    () =>
      visibleAccountThreads(
        state,
        workingAsAll
          ? [...state.threads].sort((a, b) => b.createdAt.localeCompare(a.createdAt))
          : threadsForAccount(state, accountId),
      ),
    [state, accountId, workingAsAll],
  );
  const lastOf = useCallback((id: string) => byThread.get(id)?.at(-1), [byThread]);

  // Unread = replies newer than what you last looked at. A chat seen for
  // the first time counts as read (old replies are not "new").
  useEffect(() => {
    const m = readMap();
    let changed = false;
    for (const th of allThreads) {
      if (!m[th.id]) {
        m[th.id] = lastOf(th.id)?.createdAt ?? new Date().toISOString();
        changed = true;
      }
    }
    if (changed) writeMap(m);
    setReadAt(m);
  }, [allThreads, lastOf]);
  const unreadOf = (id: string) => {
    const r = readAt[id];
    return (byThread.get(id) ?? []).filter((m) => m.role === "candidate" && (!r || m.createdAt > r)).length;
  };

  // The chat where something happened last is on top. Silent background checks do not count.
  const activityOf = (th: ChatThread) => {
    const info = liveInfo[th.id];
    let at = lastOf(th.id)?.createdAt ?? th.createdAt ?? "";
    for (const e of info?.events ?? []) if (e.kind !== "check" && e.kind !== "info" && e.createdAt > at) at = e.createdAt;
    const commented = info?.comment?.commentedAt ?? "";
    return commented > at ? commented : at;
  };
  // flagged chats and replies waiting for you live under "Needs attention"; flagged ones leave the other lists
  const flagOf = (th: ChatThread) => th.audit?.reason ?? "";
  const reviewOf = (th: ChatThread) => (th.status === "active" ? (liveInfo[th.id]?.review ?? null) : null);
  const holdOf = (th: ChatThread) => th.hold ?? "";
  const wantsYou = (th: ChatThread) => !!flagOf(th) || !!reviewOf(th) || !!holdOf(th);
  // A comment or a reply the AI wrote that waits for your OK.
  const needsApproval = (th: ChatThread) => liveInfo[th.id]?.comment?.state === "review" || !!reviewOf(th);
  // Chats that need you rise to the top by themselves: first anything
  // waiting for your review/approval or with a problem, then chats whose
  // last word is the person's (waiting for a reply); the rest follow by
  // latest activity.
  const priorityOf = (th: ChatThread) => {
    if (wantsYou(th) || needsApproval(th) || (liveInfo[th.id]?.problem && th.status === "active")) return 0;
    if (th.status === "active" && (lastOf(th.id)?.role === "candidate" || unreadOf(th.id) > 0)) return 1;
    return 2;
  };
  const sortedAll = useMemo(
    () =>
      [...allThreads].sort(
        (a, b) => priorityOf(a) - priorityOf(b) || activityOf(b).localeCompare(activityOf(a)),
      ),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [allThreads, byThread, liveInfo, readAt],
  );
  const inView = (th: ChatThread, v: View) =>
    v === "all" ? true : v === "attention" ? wantsYou(th) : v === "approval" ? needsApproval(th) : th.status === v && !flagOf(th);
  const countOf = (v: View) => sortedAll.filter((x) => inView(x, v)).length;
  const notStartedIds = sortedAll.filter((x) => inView(x, "not-started")).map((x) => x.id);
  const channelOf = (th: ChatThread): "messenger" | "comment" | null =>
    th.status === "not-started" ? null : (liveInfo[th.id]?.channel ?? th.channel ?? "messenger");
  const bulkWay = async (way: "messenger" | "comment" | "auto") => {
    if (notStartedIds.length === 0) return;
    const ok = window.confirm(
      way === "messenger"
        ? t("Send the first message to {n} Not started chat(s)?", { n: notStartedIds.length })
        : way === "auto"
          ? t("Auto mode for {n} Not started chat(s)? The agent decides the way for each client.", { n: notStartedIds.length })
          : t("Let {n} Not started chat(s) message you first (a comment is posted under theirs)?", { n: notStartedIds.length }),
    );
    if (!ok) return;
    const r = await startChats(notStartedIds, way);
    if (r.error) toast.error(r.error);
    else toast.success(t("{n} chat(s) started.", { n: r.queued }));
    if (r.notJoined) toast(t("{n} in groups that are not Joined (use Messenger)", { n: r.notJoined }));
    if (r.noLink) toast(t("{n} without a comment link (re-sync the source)", { n: r.noLink }));
  };
  const term = search.trim().toLowerCase();
  const visibleThreads = sortedAll.filter(
    (x) =>
      inView(x, view) &&
      (!term || `${x.profileName} ${lastOf(x.id)?.text ?? ""}`.toLowerCase().includes(term)),
  );
  const selected = sortedAll.find((x) => x.id === selectedId) ?? null;
  const selLive = selected ? liveInfo[selected.id] : undefined;
  const selLead = selected ? leadForThread(state, selected) : undefined;
  // Automatic friend request position (queued by itself on Inbox add).
  // Every hold badge names its reason (gate / cap / review / route /
  // waiting for acceptance / wrong account / pending approval /
  // verifying / queued) from whatever fields exist; defensive reads
  // pick up structured backend fields as soon as they are sent.
  const holdInputOf = (th: ChatThread): HoldBadgeInput => {
    const live = liveInfo[th.id] as (typeof liveInfo)[string] & Record<string, unknown> | undefined;
    const last = lastOf(th.id);
    return {
      ...th,
      ...(live ?? {}),
      hold: th.hold ?? (live?.["hold"] as string) ?? (live?.["holdReason"] as string) ?? "",
      channel: live?.channel ?? th.channel,
      comment: live?.comment ?? null,
      review: live?.review ?? null,
      friendStatus: live?.friendStatus ?? "",
      friendDetail: live?.friendDetail ?? "",
      problem: live?.problem ?? "",
      problemText: live?.problemText ?? "",
      unverified: !!live?.unverified,
      linkPending: !!live?.linkPending,
      activeAccountId: accountId,
      workingAsAll,
      lastMessage: last
        ? { delivery: last.delivery, sendStage: last.sendStage ?? null, sendStageDetail: last.sendStageDetail ?? null }
        : null,
    };
  };
  const withT = (b: HoldBadge | null) =>
    b ? { ...b, label: t(b.label), title: b.title ? tAgent(b.title) : "" } : null;
  // Comment-first approach position, always visible in list + chat.
  const commentStatusOf = (th: ChatThread) => withT(commentBadgeFor(holdInputOf(th)));
  // Named hold badge; hidden when it would repeat the comment badge.
  const holdStatusOf = (th: ChatThread) => {
    const hold = holdBadgeFor(holdInputOf(th));
    const comment = commentBadgeFor(holdInputOf(th));
    if (!hold || (comment && hold.label === comment.label)) return null;
    // A client who messaged first is already talking to us: a plain "queued" hold is meaningless there.
    if (th.sourceType === "inbound" && hold.reason === "queued") return null;
    return withT(hold);
  };
  const friendStatusOf = (th: ChatThread) => {
    const live = liveInfo[th.id];
    if (live?.friendStatus) return live.friendDetail || live.friendStatus;
    if (th.friend === "friends") return t("Already friends");
    if (th.friend === "sent") return t("Friend request sent");
    return t("Friend request: queued");
  };
  // Compact friend status for list/header badges: one short label
  // ("Friend: sent"), button-sized — the full detail lives only in
  // the hover tooltip, so long failure text never stretches the row.
  const friendShortOf = (th: ChatThread) => {
    const live = liveInfo[th.id];
    const state = live?.friendStatus || th.friend || "queued";
    const short: Record<string, string> = {
      sent: t("Friend: sent"),
      friends: t("Friend: friends"),
      trying: t("Friend: trying"),
      failed: t("Friend: failed"),
      queued: t("Friend: queued"),
      waiting: t("Friend: waiting"),
      capped: t("Friend: daily limit"),
      off: t("Friend: off"),
      blocked: t("Friend: blocked"),
      unavailable: t("Friend: unavailable"),
      follow: t("Friend: follow"),
    };
    return short[state] ?? t("Friend: queued");
  };
  // The badge above reads the LIVE agent status, so the Recheck
  // button must use the same source: the stored thread field is
  // stale/empty even after the request went out, which left the
  // button sitting next to a "Friend request sent" badge.
  const friendSent = (th: ChatThread) => {
    const live = liveInfo[th.id];
    return (
      th.friend === "sent" ||
      th.friend === "friends" ||
      live?.friend === "sent" ||
      live?.friend === "friends" ||
      live?.friendStatus === "sent" ||
      live?.friendStatus === "friends"
    );
  };
  const selCommentUrl = selected?.commentUrl || selLead?.commentUrl || "";
  const selPostUrl = selLead?.sourcePostUrl || selected?.sourceUrl || "";
  // The comment flow needs the group to be Joined: ask the agent when a Not started chat is open.
  const selId = selected?.id ?? "";
  const selNotStarted = selected?.status === "not-started";
  const selProblem = !!selLive?.problem && selected?.status === "active" && (selLive?.channel ?? "messenger") === "messenger";
  useEffect(() => {
    if (!(selNotStarted || selProblem) || !selId || !selPostUrl) return;
    let off = false;
    void commentEligibility(state.settings.agentUrl, [{ threadId: selId, postUrl: selPostUrl }]).then((r) => {
      if (!off && r.ok) setJoinedMap((m) => ({ ...m, [selId]: r.value.items[0]?.joined !== false }));
    });
    return () => {
      off = true;
    };
  }, [selNotStarted, selProblem, selId, selPostUrl, state.settings.agentUrl]);

  // ---- Round 3: Problem chat helpers (Retry / comment way / browser help / screenshot viewer)
  const [shotOpen, setShotOpen] = useState<string | null>(null);
  const [problemBusy, setProblemBusy] = useState("");
  const [followUpBusy, setFollowUpBusy] = useState(false);
  const [recheckBusy, setRecheckBusy] = useState(false);
  // Recheck friend: re-read the profile on Facebook (no click).
  // A request sent by hand, or confirmed late, shows as sent;
  // a still-unsent client is tried again by the auto sequence.
  const recheckFriend = async () => {
    if (!selected) return;
    setRecheckBusy(true);
    const r = await friendRecheck(state.settings.agentUrl, selected.id);
    setRecheckBusy(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    await refreshChatLive();
    if (r.value.state === "queued") {
      // The agent was busy with another job: the recheck is queued
      // and the status updates by itself — this is not an error, so
      // it must never show as a red "agent is busy" toast while the
      // header shows the agents idle.
      toast(t("Recheck queued — the agent is busy with another job, the friend status will update by itself."));
      window.setTimeout(() => void refreshChatLive(), 15000);
    } else if (r.value.state === "sent" || r.value.state === "friends") {
      toast.success(t("Friend request confirmed: {detail}", { detail: r.value.detail }));
    } else if (r.value.state === "follow") {
      toast(t("Follow button — no friend request to send, the agent approaches by comment or Messenger."));
    } else if (r.value.state === "add") {
      toast(t("No friend request sent yet — the agent will try again."));
    } else {
      toast.error(t("Friend recheck: {detail}", { detail: r.value.detail }));
    }
  };
  // Inbox "Follow up": the agent overviews all chats and follows
  // up where a client has gone quiet (last word ours, 24h+ silent,
  // no follow-up in the last 48h) — one soft message per client.
  const runFollowUp = async () => {
    setFollowUpBusy(true);
    const r = await followUpSweep(state.settings.agentUrl, workingAsAll ? "" : accountId);
    setFollowUpBusy(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    const v = r.value;
    if (v.queued === 0) {
      toast(t("No chat needs a follow-up right now — everyone is either replied to, too recent, or already followed up."));
      return;
    }
    toast.success(t("Follow-up queued for {n} client(s) — soft and natural, one per client.", { n: v.queued }));
    for (const d of v.done) toast(t("Follow-up for {name}: {text}", { name: d.name, text: d.text }));
  };
  const caps = () => ({
    dailyCap: (() => {
      const a = state.accounts.find((x) => x.id === selected?.accountId) ?? account;
      return a ? dailyChatLimit(a, new Date().toISOString()) : 45;
    })(),
    newChatCap: outreachSettings(state.settings).newChatCap,
  });
  const retryProblem = async () => {
    if (!selected) return;
    const maybeSent = selLive?.problem === "maybe-sent";
    if (maybeSent && !window.confirm(t("Check Messenger first, it may already be sent. Send it now?"))) return;
    setProblemBusy("retry");
    const r = await chatRetry(state.settings.agentUrl, {
      threadId: selected.id,
      ...caps(),
      ...(maybeSent ? { confirmedResend: true } : {}),
    });
    setProblemBusy("");
    if (!r.ok) toast.error(r.error);
    else toast.success(t("Retrying — the agent tries 3 ways to open the chat. Nothing is sent twice."));
  };
  const commentInstead = async () => {
    if (!selected) return;
    setProblemBusy("comment");
    const r = await reachViaComment(selected.id);
    setProblemBusy("");
    if (!r.ok) toast.error(r.error ?? t("Could not start the comment way"));
    else toast.success(t("{n} comment(s) are being drafted — approve them in the Inbox.", { n: 1 }));
  };
  const openHelpBrowser = async () => {
    if (!selected) return;
    setProblemBusy("assist");
    const r = await assistStart(state.settings.agentUrl, selected.id);
    setProblemBusy("");
    if (!r.ok) toast.error(r.error);
    else toast(t("The agent's browser is open. Open this person's chat yourself, then press “I'm in the chat”."));
  };
  const inTheChat = async () => {
    if (!selected) return;
    setProblemBusy("confirm");
    const r = await assistConfirm(state.settings.agentUrl, { threadId: selected.id, ...caps() });
    setProblemBusy("");
    if (!r.ok) toast.error(r.error);
    else toast.success(t("Chat saved. The agent sends the message now."));
  };
  const cancelHelp = async () => {
    setProblemBusy("cancel");
    await assistCancel(state.settings.agentUrl);
    setProblemBusy("");
  };
  const messages = selected ? (byThread.get(selected.id) ?? []) : [];
  const shownMessages = messages.slice(-shown);
  const hiddenLocal = messages.length - shownMessages.length;
  const queue = selected ? replyQueue[selected.id] : undefined;

  // Opening a chat: mark it read, show the newest page, follow its instructions.
  useEffect(() => {
    setTopicText(selected?.topic ?? "");
    setGoalText(selected?.endGoal ?? "");
  }, [selected?.id, selected?.topic, selected?.endGoal]);
  useEffect(() => {
    setShown(PAGE_OF_MESSAGES);
    setNoMoreOlder(false);
    stickRef.current = true;
    setArmedOpen(false);
  }, [selectedId]);
  const newestAt = messages.at(-1)?.createdAt;
  useEffect(() => {
    if (!selected || !newestAt) return;
    setReadAt((prev) => {
      if (prev[selected.id] && prev[selected.id]! >= newestAt) return prev;
      const next = { ...prev, [selected.id]: newestAt };
      writeMap(next);
      return next;
    });
  }, [selected, newestAt]);

  // Auto-scroll to the newest message (unless you scrolled up to read).
  const hasPendingSend = messages.some((m) => m.delivery === "pending-messenger");
  useEffect(() => {
    const el = scrollRef.current;
    if (el && stickRef.current) el.scrollTop = el.scrollHeight;
  }, [messages.length, selectedId, queue?.state]);
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!hasPendingSend) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [hasPendingSend]);

  const onScroll = () => {
    const el = scrollRef.current;
    if (el) stickRef.current = el.scrollHeight - el.scrollTop - el.clientHeight < 80;
  };

  const showOlder = async () => {
    if (!selected || olderBusy) return;
    if (hiddenLocal > 0) {
      setShown((n) => n + PAGE_OF_MESSAGES);
      return;
    }
    setOlderBusy(true);
    stickRef.current = false;
    const r = await loadOlderMessages(selected.id);
    setOlderBusy(false);
    if (!r.hasMore || r.loaded === 0) setNoMoreOlder(true);
    setShown((n) => n + PAGE_OF_MESSAGES);
  };

  const captionOf = (m: ChatMessage) => {
    if (m.role === "agent" && m.delivery === "failed" && m.sendStageDetail)
      return `${t("Failed to send to Messenger")} — ${tAgent(m.sendStageDetail)}`;
    // A pending message with a known hold names the hold instead
    // of the identical "Sending to Messenger…" every hold wore.
    if (selected && m.role === "agent" && m.delivery === "pending-messenger" && !m.sendStage) {
      const hold = holdBadgeFor({ ...holdInputOf(selected), lastMessage: { delivery: m.delivery, sendStage: m.sendStage ?? null, sendStageDetail: m.sendStageDetail ?? null } });
      if (hold) return hold.title ? `${t(hold.label)} — ${tAgent(hold.title)}` : t(hold.label);
      if (m.sendStageDetail) return `${t("Messenger: queued")} — ${tAgent(m.sendStageDetail)}`;
    }
    return t(sendStatusCaption(m, nowMs));
  };
  const timeOf = (iso: string) =>
    new Date(iso).toLocaleTimeString(lang === "zh" ? "zh-CN" : [], { hour: "2-digit", minute: "2-digit" });
  const dateLabel = (iso: string) => {
    const d = new Date(iso);
    const today = new Date();
    const y = new Date();
    y.setDate(today.getDate() - 1);
    if (dayKey(iso) === dayKey(today.toISOString())) return t("Today");
    if (dayKey(iso) === dayKey(y.toISOString())) return t("Yesterday");
    return d.toLocaleDateString(lang === "zh" ? "zh-CN" : [], { day: "numeric", month: "short", year: "numeric" });
  };
  const rowTime = (iso: string) =>
    dayKey(iso) === dayKey(new Date().toISOString()) ? timeOf(iso) : dateLabel(iso);

  const startChat = () => {
    setFormError("");
    if (!accountId) {
      setFormError(t("Create an account first — chats belong to an account."));
      return;
    }
    const created = createChatThread({ profileUrl, profileName, sourceType, sourceText, sourceUrl, shortlistNote });
    if (!created) return; // the store already showed the validation error
    setProfileUrl("");
    setProfileName("");
    setSourceType("comment");
    setSourceText("");
    setSourceUrl("");
    setShortlistNote("");
    setNewOpen(false);
    setSelectedId(created.thread.id);

  };

  const retryMessage = (message: ChatMessage) => {
    if (!selected || sending) return;
    const maybeSent =
      selLive?.problem === "maybe-sent" || /may (already )?(be|have been) sent|not verified|not found after reload/i.test(message.sendStageDetail ?? "");
    if (maybeSent && !window.confirm(t("Check Messenger first, it may already be sent. Send it now?"))) return;
    setSending(true);
    void startChatDelivery(selected, message.id)
      .then((ok) => {
        if (ok) {
          void sendChatWatch().then((joined) => {
            if (joined) setWatching(true);
          });
        }
      })
      .finally(() => setSending(false));
  };

  /** Optimistic send: the text clears and the message shows at once. */
  const sendOwn = () => {
    const text = ownText.trim();
    if (!selected || !text) return;
    setOwnText("");
    stickRef.current = true;
    void sendOwnMessage(selected.id, text);
  };

  const deleteOpenThread = () => {
    if (!selected || deleting) return;
    if (!armedOpen) {
      setArmedOpen(true);
      armTimer.current = window.setTimeout(() => setArmedOpen(false), 8000);
      return;
    }
    if (armTimer.current) window.clearTimeout(armTimer.current);
    setArmedOpen(false);
    setDeleting(true);
    void deleteChatThread(selected.id).finally(() => {
      setDeleting(false);
      setSelectedId(null);
    });
  };

  const deleteRowThread = (threadId: string) => {
    if (deleting) return;
    if (armedRowId !== threadId) {
      setArmedRowId(threadId);
      armTimer.current = window.setTimeout(() => setArmedRowId(null), 8000);
      return;
    }
    if (armTimer.current) window.clearTimeout(armTimer.current);
    setArmedRowId(null);
    setDeleting(true);
    void deleteChatThread(threadId).finally(() => {
      setDeleting(false);
      if (selectedId === threadId) setSelectedId(null);
    });
  };

  const addReply = () => {
    if (!selected || !replyText.trim()) return;
    if (addChatMessage(selected.id, "candidate", replyText)) setReplyText("");
  };
  const instructionsChanged =
    !!selected && (topicText.trim() !== (selected.topic ?? "") || goalText.trim() !== (selected.endGoal ?? ""));
  const saveInstructions = () => {
    if (!selected) return;
    updateThreadInstructions(selected.id, { topic: topicText, endGoal: goalText });
    toast.success(t("Instructions saved — the AI will follow only these in this chat"));
  };

  const doneLabel = (th: ChatThread) => (th.status === "done" && th.outcome === "not-a-fit" ? t("Done - not a fit") : statusLabel(th.status));
  const statusLabel = (s: ChatThread["status"]) =>
    s === "not-started" ? t("Not started") : s === "active" ? t("Active") : s === "completed" ? t("Completed") : t("Done");
  const statusVariant = (s: ChatThread["status"]) =>
    s === "active" ? "success" : s === "completed" ? "info" : s === "not-started" ? "warning" : "neutral";
  const channelBadge = (th: ChatThread) => {
    const c = channelOf(th);
    return c ? <Badge variant={c === "comment" ? "info" : "neutral"}>{c === "comment" ? t("Comment") : t("Messenger")}</Badge> : null;
  };

  const queueText = queue
    ? queue.state === "ready"
      ? t("Reply ready — sending soon")
      : queue.state === "drafting"
        ? t("AI is writing a reply…")
        : t("Waiting for the AI to write a reply")
    : "";

  /* ------------------------------ render ------------------------------ */
  let lastDay = "";
  // Messages and small system lines ("Commented on post 10:15") in one timeline.
  type TimelineRow =
    | { kind: "msg"; at: string; m: ChatMessage }
    | { kind: "event"; at: string; e: { id: string; kind: string; text: string; createdAt: string; shot?: string; url?: string; resolved?: boolean } }
    | { kind: "comment"; at: string };
  const posted = selLive?.comment?.postedText ? selLive.comment : null;
  // Routine watch checks ("Checked Inbox, Requests and Spam:
  // nothing") run every minute: show only the latest one, as one
  // quiet "last checked" line — never a row per check.
  const liveEvents = selLive?.events ?? [];
  const lastCheckIdx = liveEvents.map((e) => e.kind).lastIndexOf("check");
  const shownEvents = liveEvents.filter((e, i) => e.kind !== "check" || i === lastCheckIdx);
  const timeline: TimelineRow[] = [
    ...shownMessages.map((m): TimelineRow => ({ kind: "msg", at: m.createdAt, m })),
    ...shownEvents.map((e): TimelineRow => ({ kind: "event", at: e.createdAt, e })),
    ...(posted ? [{ kind: "comment" as const, at: posted.commentedAt ?? selected?.createdAt ?? "" }] : []),
  ].sort((a, b) => a.at.localeCompare(b.at));

  return (
    <div className="flex h-full min-h-0 w-full flex-col">
      {/* Top strip: agent state + actions */}
      <div className="flex shrink-0 flex-wrap items-center gap-x-3 gap-y-1 border-b bg-card px-3 py-2 sm:px-4">
        <h1 className="text-base font-bold tracking-tight">{t("Inbox")}</h1>
        <span
          className={`inline-flex items-center gap-1.5 rounded-full px-2 py-0.5 text-xs font-medium ${
            agentOnline ? "bg-success/15 text-success" : "bg-muted text-muted-foreground"
          }`}
          title={
            agentOnline
              ? t("New chats send their first message to Messenger right away, and replies are written by the local AI.")
              : t("The chat agent is not running, so agent messages are drafts stored in LeadHunter; they have not been sent to Facebook Messenger. Start the agent (run-agent.bat).")
          }
        >
          <span className={`size-1.5 rounded-full ${agentOnline ? "bg-success" : "bg-muted-foreground"}`} />
          {agentOnline === null
            ? t("Checking the chat agent…")
            : agentOnline
              ? `${t("Live — Messenger connected")}${watching ? ` · ${t("watching for replies")}` : ""}`
              : t("In-app only — Messenger delivery is not connected.")}
        </span>
        <div className="ml-auto flex items-center gap-2">
          {agentOnline && (
            <Button
              variant="outline"
              size="sm"
              disabled={followUpBusy}
              onClick={() => void runFollowUp()}
              title={t("The agent looks over all chats and follows up where a client has gone quiet — one soft message per client, only where it is due.")}
            >
              <Send /> {followUpBusy ? t("Following up…") : t("Follow up")}
            </Button>
          )}
          {agentOnline && (
            <Button
              variant="outline"
              size="sm"
              disabled={stopping}
              onClick={() => {
                setStopping(true);
                void stopAllChatting().finally(() => {
                  setStopping(false);
                  setWatching(false);
                });
              }}
            >
              <Ban /> {stopping ? t("Stopping…") : t("Stop all chatting")}
            </Button>
          )}
          <Button size="sm" onClick={() => setNewOpen(true)} disabled={!account}>
            <MessageSquarePlus /> {t("New chat")}
          </Button>
        </div>
      </div>

      {limits?.paused && (
        <div className="shrink-0 border-b border-warning/40 bg-warning/10 px-4 py-1.5 text-xs" role="status">
          <strong>{t("New chats paused")}</strong>{" "}
          {t("until {time} — Facebook's message request limit. They continue by themselves.", {
            time: limits.until ? new Date(limits.until).toLocaleString() : "…",
          })}
        </div>
      )}

      {/* Things that need you (appear only when there is something) */}
      <div className="max-h-[32vh] shrink-0 overflow-y-auto px-3 pt-2 empty:hidden sm:px-4">
        <ChatStoppedBanner />
        <AgentHelpCard />
        <AgentQuestionsCard />
        <AgentSchedulesCard />
      </div>

      {!account && (
        <div className="p-6">
          <EmptyState title={t("No account yet")}>
            {t("Create an account on the")}{" "}
            <Link to="/accounts" className="font-semibold text-primary">
              {t("Accounts")}
            </Link>{" "}
            {t("page first.")}
          </EmptyState>
        </div>
      )}

      <div className={`relative min-h-0 flex-1 ${account ? "flex" : "hidden"}`}>
        {/* ---------------- Left: chat list ---------------- */}
        <aside
          className={`min-h-0 w-full shrink-0 flex-col border-r bg-card md:w-[320px] lg:w-[350px] ${
            selected ? "hidden md:flex" : "flex"
          }`}
          aria-label={t("Chats")}
        >
          <div className="space-y-2 border-b p-3">
            <div className="relative">
              <Search className="absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
              <Input
                className="h-9 pl-8"
                value={search}
                onChange={(e) => setSearch(e.target.value)}
                placeholder={t("Search chats…")}
                aria-label={t("Search chats")}
              />
            </div>
            <div className="flex flex-wrap gap-1" role="tablist" aria-label={t("Filter chats")}>
              {(
                [
                  ["all", t("All"), sortedAll.length],
                  ["approval", t("To approve"), countOf("approval")],
                  ["not-started", t("Not started"), countOf("not-started")],
                  ["active", t("Active"), countOf("active")],
                  ["completed", t("Completed"), countOf("completed")],
                  ["done", t("Done"), countOf("done")],
                  ["attention", t("Needs attention"), countOf("attention")],
                ] as const
              ).map(([key, label, n]) => (
                <Button
                  key={key}
                  size="sm"
                  role="tab"
                  aria-selected={view === key}
                  variant={view === key ? "default" : "outline"}
                  className="h-7 px-2.5 text-xs"
                  onClick={() => {
                    setView(key);
                    setListLimit(LIST_LIMIT);
                  }}
                >
                  {label} · {n}
                </Button>
              ))}
            </div>
          </div>
          {notStartedIds.length > 0 && (
            <div className="flex flex-wrap gap-1.5 border-b bg-muted/30 p-2">
              <span className="w-full text-[11px] text-muted-foreground">
                {t("{n} Not started — nothing was sent. Select all →", { n: notStartedIds.length })}
              </span>
              <Button size="sm" className="h-7 px-2 text-xs" onClick={() => void bulkWay("messenger")}>
                {t("Send first message")}
              </Button>
              <Button size="sm" variant="outline" className="h-7 px-2 text-xs" onClick={() => void bulkWay("comment")}>
                {t("Let them message first")}
              </Button>
              <Button size="sm" variant="outline" className="h-7 px-2 text-xs" onClick={() => void bulkWay("auto")}>
                {t("Auto mode")}
              </Button>
            </div>
          )}
          <div className="min-h-0 flex-1 overflow-y-auto">
            {visibleThreads.length === 0 ? (
              <div className="p-4">
                <EmptyState title={sortedAll.length === 0 ? t("No chats yet") : t("No chats in this view")}>
                  {sortedAll.length === 0
                    ? t("Add leads from AI Analysis, then press Select All To Initiate Chat on the Leads page.")
                    : t("Pick another tab or clear the search.")}
                </EmptyState>
              </div>
            ) : (
              <ul>
                {visibleThreads.slice(0, listLimit).map((th) => {
                  const last = lastOf(th.id);
                  const unread = unreadOf(th.id);
                  const on = th.id === selectedId;
                  const armed = armedRowId === th.id;
                  const q = replyQueue[th.id];
                  return (
                    <li key={th.id} className={`group flex items-stretch border-b ${needsApproval(th) ? `border-l-4 border-l-amber-500 ${on ? "bg-amber-500/25" : "bg-amber-500/15"}` : on ? "bg-accent/60" : "hover:bg-muted/50"}`}>
                      <button onClick={() => setSelectedId(th.id)} className="flex min-w-0 flex-1 items-start gap-3 p-3 text-left">
                        <Avatar name={th.profileName} />
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center justify-between gap-2">
                            <span className="flex min-w-0 items-center gap-1.5">
                              <span className={`truncate text-sm ${unread ? "font-bold" : "font-semibold"} text-foreground`}>{th.profileName}</span>
                              {wantsYou(th) && (
                                <span
                                  className="grid size-4 shrink-0 place-items-center rounded-full bg-warning text-[10px] font-bold leading-none text-warning-foreground"
                                  title={flagOf(th) ? `${t("Wrong lead (auto-audit)")} — ${flagOf(th)}` : tAgent(reviewOf(th)?.reason ?? holdOf(th))}
                                  aria-label={flagOf(th) ? t("Wrong lead") : t("Needs your review")}
                                >
                                  !
                                </span>
                              )}
                              {liveInfo[th.id]?.problem && th.status === "active" && !wantsYou(th) && (
                                <span
                                  className="grid size-4 shrink-0 place-items-center rounded-full bg-destructive text-[10px] font-bold leading-none text-destructive-foreground"
                                  title={tAgent(liveInfo[th.id]?.problemText ?? "") || t("This chat has a problem")}
                                  aria-label={t("This chat has a problem")}
                                >
                                  !
                                </span>
                              )}
                            </span>
                            {activityOf(th) && <span className="shrink-0 text-[11px] text-muted-foreground tabular">{rowTime(activityOf(th))}</span>}
                          </span>
                          {workingAsAll && (
                            <span className="block truncate text-[11px] text-muted-foreground">{accountLabelOf(th.accountId)}</span>
                          )}
                          <span className="mt-0.5 flex items-center gap-1.5">
                            <span className={`line-clamp-1 flex-1 text-xs ${unread ? "text-foreground" : "text-muted-foreground"}`}>
                              {q && th.status === "active"
                                ? q.state === "drafting"
                                  ? t("AI is writing a reply…")
                                  : q.state === "ready"
                                    ? t("Reply ready — sending soon")
                                    : t("Waiting for the AI to write a reply")
                                : last
                                  ? `${last.role === "agent" ? `${t("You")}: ` : ""}${last.text}`
                                  : th.sourceType === "inbound"
                                    ? t("Messaged first")
                                    : th.sourceType === "comment"
                                      ? t("From a comment")
                                      : t("From a post")}
                            </span>
                            {unread > 0 && (
                              <span className="grid min-w-5 shrink-0 place-items-center rounded-full bg-primary px-1.5 text-[11px] font-bold text-primary-foreground" aria-label={t("{n} unread", { n: unread })}>
                                {unread}
                              </span>
                            )}
                          </span>
                          <span className="mt-1 flex flex-wrap gap-1">
                            {th.sourceType !== "inbound" && (
                              <Badge variant="outline" className="gap-1" title={t(friendStatusOf(th))}>
                                <UserPlus className="size-3" />
                                {friendShortOf(th)}
                              </Badge>
                            )}
                            {commentStatusOf(th) && (
                              <Badge variant={commentStatusOf(th)!.variant} title={commentStatusOf(th)!.title}>{commentStatusOf(th)!.label}</Badge>
                            )}
                            {holdStatusOf(th) && (
                              <Badge variant={holdStatusOf(th)!.variant} title={holdStatusOf(th)!.title}>{holdStatusOf(th)!.label}</Badge>
                            )}
                            {needsApproval(th) && !holdStatusOf(th) && !commentStatusOf(th) && <Badge variant="warning">{t("Needs approval")}</Badge>}
                            {th.status !== "active" && (
                              <Badge variant={statusVariant(th.status)}>{doneLabel(th)}</Badge>
                            )}
                            {flagOf(th) && <Badge variant="danger">{t("Wrong lead")}</Badge>}
                            {(reviewOf(th) || holdOf(th)) && !holdStatusOf(th) && <Badge variant="warning">{t("Needs your review")}</Badge>}
                            {th.status === "not-started" && leadForThread(state, th)?.firstMessageState === "pending" && (
                              <Badge variant="info">{t("Preparing message")}</Badge>
                            )}
                            {/* The channel badge ("Comment") says the
                            same thing as the comment status badge
                            ("Comment: sent") — showing both doubles
                            the status, so the channel badge is hidden
                            whenever a comment status is shown. */}
                            {!commentStatusOf(th) && channelBadge(th)}
                          </span>
                        </span>
                      </button>
                      {profileUrlForThread(state, th) && (
                        <a
                          href={profileUrlForThread(state, th)}
                          target="_blank"
                          rel="noreferrer"
                          onClick={(e) => e.stopPropagation()}
                          title={t("Open Facebook profile")}
                          aria-label={`${t("Open Facebook profile of")} ${th.profileName}`}
                          className="m-1 grid size-7 shrink-0 place-items-center self-center rounded-md text-muted-foreground opacity-0 hover:bg-muted hover:text-foreground focus:opacity-100 group-hover:opacity-100"
                        >
                          <ExternalLink className="size-3.5" />
                        </a>
                      )}
                      <Button
                        variant={armed ? "destructive" : "ghost"}
                        size="icon"
                        className={`m-1 size-7 shrink-0 self-center ${armed ? "" : "opacity-0 focus:opacity-100 group-hover:opacity-100"}`}
                        aria-label={
                          armed
                            ? `${t("Confirm delete chat with")} ${th.profileName}`
                            : `${t("Delete chat with")} ${th.profileName}`
                        }
                        title={
                          armed
                            ? t("Click again to confirm — this deletes the chat from LeadHunter only")
                            : t("Delete this chat from LeadHunter only")
                        }
                        disabled={deleting}
                        onClick={() => deleteRowThread(th.id)}
                      >
                        <Trash2 className="size-3.5" />
                      </Button>
                    </li>
                  );
                })}
                {visibleThreads.length > listLimit && (
                  <li className="p-3">
                    <Button variant="outline" size="sm" className="w-full" onClick={() => setListLimit((n) => n + LIST_LIMIT)}>
                      {t("Show more")} ({visibleThreads.length - listLimit})
                    </Button>
                  </li>
                )}
              </ul>
            )}
          </div>
        </aside>

        {/* ---------------- Middle: conversation ---------------- */}
        <section className={`min-h-0 min-w-0 flex-1 flex-col bg-background ${selected ? "flex" : "hidden md:flex"}`}>
          {!selected ? (
            <div className="grid flex-1 place-items-center p-6">
              <EmptyState title={t("Pick a chat, or start a new one")}>
                {t("Click a chat on the left to see the full conversation.")}
              </EmptyState>
            </div>
          ) : (
            <>
              <header className="flex shrink-0 items-center gap-3 border-b bg-card px-3 py-2.5 sm:px-4">
                <Button variant="ghost" size="icon" className="size-8 md:hidden" onClick={() => setSelectedId(null)} aria-label={t("Back to chats")}>
                  <ArrowLeft />
                </Button>
                <Avatar name={selected.profileName} size="lg" />
                <div className="min-w-0 flex-1">
                  {profileUrlForThread(state, selected) ? (
                    <a
                      href={profileUrlForThread(state, selected)}
                      target="_blank"
                      rel="noreferrer"
                      className="inline-flex max-w-full items-center gap-1 truncate text-sm font-semibold hover:text-primary"
                    >
                      <span className="truncate">{selected.profileName}</span> <ExternalLink className="size-3 shrink-0" />
                    </a>
                  ) : (
                    <span className="inline-flex max-w-full items-center gap-1 truncate text-sm font-semibold">
                      <span className="truncate">{selected.profileName}</span>
                    </span>
                  )}
                  <div className="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <Badge variant={statusVariant(selected.status)}>{doneLabel(selected)}</Badge>
                    {/* Channel badge hidden when a comment status is
                    shown: "Comment: sent" + "Comment" is the same
                    status twice (see the list row). */}
                    {!commentStatusOf(selected) && channelBadge(selected)}
                    <span className="truncate">
                      {selected.sourceType === "inbound" ? t("Messaged first") : selected.sourceType === "comment" ? t("From a comment") : t("From a post")}
                      {workingAsAll ? ` · ${accountLabelOf(selected.accountId)}` : ""}
                    </span>
                  </div>
                </div>
                <div className="flex min-w-0 max-w-[55%] flex-wrap items-center justify-end gap-1.5">
                {commentStatusOf(selected) && (
                  <Badge variant={commentStatusOf(selected)!.variant} className="hidden max-w-full shrink-0 sm:inline-flex" title={commentStatusOf(selected)!.title}>
                    {commentStatusOf(selected)!.label}
                  </Badge>
                )}
                {holdStatusOf(selected) && (
                  <Badge variant={holdStatusOf(selected)!.variant} className="hidden shrink-0 sm:inline-flex" title={holdStatusOf(selected)!.title}>
                    {holdStatusOf(selected)!.label}
                  </Badge>
                )}
                {selected.sourceType !== "inbound" && (
                <Badge variant="outline" className="shrink-0 gap-1" title={t(friendStatusOf(selected))}>
                  <UserPlus className="size-3" />
                  <span>{friendShortOf(selected)}</span>
                </Badge>
                )}
                {selected.sourceType !== "inbound" && !friendSent(selected) && (
                  <Button
                    variant="ghost"
                    size="sm"
                    className="shrink-0"
                    disabled={recheckBusy}
                    onClick={() => void recheckFriend()}
                    title={t("Re-read this profile on Facebook (no click): if the request was sent after all, it shows as sent; if not, it is tried again.")}
                  >
                    {recheckBusy ? t("Rechecking…") : t("Recheck friend")}
                  </Button>
                )}
                </div>
                <Button
                  variant="ghost"
                  size="icon"
                  className="hidden size-8 xl:inline-flex"
                  onClick={() => setDetailsOpen((o) => !o)}
                  aria-label={detailsOpen ? t("Hide details") : t("Show details")}
                  title={detailsOpen ? t("Hide details") : t("Show details")}
                >
                  {detailsOpen ? <PanelRightClose /> : <PanelRightOpen />}
                </Button>
                <Button
                  variant="ghost"
                  size="icon"
                  className="size-8 xl:hidden"
                  onClick={() => setMobileDetails(true)}
                  aria-label={t("Show details")}
                  title={t("Show details")}
                >
                  <PanelRightOpen />
                </Button>
              </header>

              {selected.status === "completed" && (
                <div className="shrink-0 border-b border-success/40 bg-success/10 px-4 py-2 text-sm">
                  <strong>{t("Completed.")}</strong>{" "}
                  {t("The end goal was reached, so this lead is final. The AI will not write to this person any more.")}
                </div>
              )}

              {flagOf(selected) && (
                <div className="flex shrink-0 flex-wrap items-center gap-2 border-b border-destructive/40 bg-destructive/5 px-4 py-2 text-sm" role="alert">
                  <span className="min-w-0 flex-1">
                    <strong>{t("Wrong lead (auto-audit)")}</strong> — {flagOf(selected)}. {t("Nothing is sent to this person automatically.")}
                  </span>
                  <Button size="sm" variant="outline" onClick={() => void dismissAudit(selected.profileUrl)}>
                    {t("This is a good lead")}
                  </Button>
                </div>
              )}
              {reviewOf(selected) && (
                <div className="shrink-0 space-y-2 border-b border-warning/40 bg-warning/10 px-4 py-2 text-sm">
                  <p className="flex items-start gap-2">
                    <AlertCircle className="mt-0.5 size-4 shrink-0 text-warning" aria-hidden="true" />
                    <span>
                      <strong>{t("Needs your review")}</strong> — {tAgent(reviewOf(selected)!.reason)}
                    </span>
                  </p>
                  <Textarea
                    aria-label={t("Reply waiting for your approval")}
                    rows={2}
                    value={draftEdit[`r:${selected.id}`] ?? reviewOf(selected)!.draft}
                    onChange={(e) => setDraftEdit((d) => ({ ...d, [`r:${selected.id}`]: e.target.value }))}
                  />
                  <div className="flex flex-wrap gap-2">
                    <Button size="sm" onClick={() => void approveDraft(selected.id, draftEdit[`r:${selected.id}`] ?? reviewOf(selected)!.draft)}>
                      <Check /> {t("Approve and send")}
                    </Button>
                    <Button size="sm" variant="outline" onClick={() => void discardDraft(selected.id)}>
                      {t("Discard draft")}
                    </Button>
                  </div>
                </div>
              )}

              <div ref={scrollRef} onScroll={onScroll} className="min-h-0 flex-1 space-y-1 overflow-y-auto px-3 py-4 sm:px-6" aria-label={t("Messages")}>
                {(hiddenLocal > 0 || (!noMoreOlder && messages.length >= PAGE_OF_MESSAGES)) && (
                  <div className="flex justify-center pb-2">
                    <Button variant="outline" size="sm" disabled={olderBusy} onClick={() => void showOlder()}>
                      {olderBusy ? t("Loading…") : t("Show older messages")}
                    </Button>
                  </div>
                )}
                {selProblem && selLive && (
                  <div className="mx-auto max-w-xl space-y-2 rounded-xl border border-destructive/40 bg-destructive/5 p-3 text-sm" role="alert">
                    <p className="flex items-start gap-2 font-semibold">
                      <AlertCircle className="mt-0.5 size-4 shrink-0 text-destructive" aria-hidden="true" />
                      <span>{tAgent(selLive.problemText) || t("This chat has a problem")}</span>
                    </p>
                    <p className="text-xs text-muted-foreground">{t("Nothing was typed in Facebook. Pick what to do:")}</p>
                    <div className="flex flex-wrap gap-2">
                      {selLive.assist ? (
                        <>
                          <Button size="sm" disabled={!!problemBusy} onClick={() => void inTheChat()}>
                            <Check /> {problemBusy === "confirm" ? t("Saving…") : t("I'm in the chat")}
                          </Button>
                          <Button size="sm" variant="outline" disabled={!!problemBusy} onClick={() => void cancelHelp()}>
                            {t("Cancel")}
                          </Button>
                        </>
                      ) : (
                        <>
                          <Button size="sm" disabled={!!problemBusy} onClick={() => void retryProblem()}>
                            {problemBusy === "retry" ? t("Retrying…") : t("Retry")}
                          </Button>
                          <span
                            title={
                              joinedMap[selected.id] === false
                                ? t("The group is not Joined — the comment way is only possible in a group your account has joined. Use Messenger.")
                                : !selCommentUrl && !selPostUrl
                                  ? t("No comment link stored — re-sync the source first.")
                                  : ""
                            }
                          >
                            <Button
                              size="sm"
                              variant="outline"
                              disabled={!!problemBusy || joinedMap[selected.id] === false || (!selCommentUrl && !selPostUrl)}
                              onClick={() => void commentInstead()}
                            >
                              {t("Reach via comment")}
                            </Button>
                          </span>
                          <Button size="sm" variant="outline" disabled={!!problemBusy} onClick={() => void openHelpBrowser()}>
                            {problemBusy === "assist" ? t("Opening…") : t("Open browser and help")}
                          </Button>
                        </>
                      )}
                    </div>
                    {selLive.assist && (
                      <p className="text-xs text-muted-foreground">
                        {t("The agent's browser is paused. Open this person's chat there by hand, then press “I'm in the chat”.")}
                      </p>
                    )}
                  </div>
                )}
                {selected.status === "not-started" && (
                  <div className="mx-auto max-w-xl space-y-3 rounded-xl border bg-card p-4 text-sm">
                    <p className="font-semibold">{t("Not started — nothing has been sent to this person.")}</p>
                    <p className="text-xs text-muted-foreground">{t("The auto sequence is already running for this client — friend request first, then the agent decides Messenger or comment and sends by itself. No choice needed. The buttons below are only if you want to override it:")}</p>
                    {holdOf(selected) && (
                      <p className="rounded-md border border-warning/40 bg-warning/10 p-2 text-xs" role="alert">
                        <strong>{t("Needs your review")}</strong> — {tAgent(holdOf(selected))}
                      </p>
                    )}
                    {selected.duplicateReview && (
                      <div className="space-y-2 rounded-md border border-warning/40 bg-warning/10 p-2 text-xs" role="alert">
                        <p>
                          <strong>{t("Already tried by another account")}</strong>
                        </p>
                        <p>{selected.duplicateReview.pointReached}</p>
                        {selected.duplicateReview.lastEvent && (
                          <p className="text-muted-foreground">{selected.duplicateReview.lastEvent}</p>
                        )}
                        <div className="flex flex-wrap gap-2">
                          <Button size="sm" onClick={() => void resolveDuplicateReview(selected.id, "continue")}>
                            {t("Continue with this account")}
                          </Button>
                          <Button
                            size="sm"
                            variant="outline"
                            onClick={() => void resolveDuplicateReview(selected.id, "keep-original")}
                          >
                            {t("Keep the other account")}
                          </Button>
                        </div>
                      </div>
                    )}
                    {selLead?.firstMessageState === "pending" && (
                      <p className="text-xs text-muted-foreground" role="status">{t("Preparing message…")}</p>
                    )}
                    {selLead && !selLead.firstMessage && selLead.noMessageReason && (
                      <p className="text-xs text-muted-foreground">{t("Why there is no message:")} {selLead.noMessageReason}</p>
                    )}
                    {selLead?.firstMessage && (
                      <blockquote className="rounded-md border-l-2 border-primary bg-muted/50 p-2 text-xs italic text-muted-foreground">
                        {selLead.firstMessage}
                      </blockquote>
                    )}
                    <div className="flex flex-wrap gap-2">
                      <Button
                        size="sm"
                        onClick={() => void startChats([selected.id], "messenger")}
                      >
                        {t("Send first message")}
                      </Button>
                      <span
                        title={
                          joinedMap[selected.id] === false
                            ? t("The group is not Joined — the comment way is only possible in a group your account has joined. Use Messenger.")
                            : !selCommentUrl && !selPostUrl
                              ? t("No comment link stored — re-sync the source first.")
                              : ""
                        }
                      >
                        <Button
                          size="sm"
                          variant="outline"
                          disabled={joinedMap[selected.id] === false || (!selCommentUrl && !selPostUrl)}
                          onClick={() => void startChats([selected.id], "comment")}
                        >
                          {t("Let them message first")}
                        </Button>
                      </span>
                      <Button size="sm" variant="outline" onClick={() => void startChats([selected.id], "auto")}>
                        {t("Auto mode")}
                      </Button>
                    </div>
                    {joinedMap[selected.id] === false && (
                      <p className="text-xs text-warning">{t("Comment way disabled: this group is not Joined. Inbox (Messenger) only.")}</p>
                    )}
                  </div>
                )}
                {selLive?.comment?.state === "review" && (
                  <div className="mx-auto max-w-xl space-y-2 rounded-xl border border-primary/40 bg-primary/5 p-3 text-sm">
                    <p className="font-semibold">{t("Review the comment the AI wrote")}</p>
                    <Textarea
                      rows={3}
                      value={draftEdit[selected.id] ?? selLive.comment.draft}
                      onChange={(e) => setDraftEdit((d) => ({ ...d, [selected.id]: e.target.value }))}
                    />
                    <div className="flex flex-wrap gap-2">
                      <Button size="sm" onClick={() => void approveComment(selected.id, draftEdit[selected.id])}>
                        <Check /> {t("Approve and post")}
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => void rejectComment(selected.id)}>
                        {t("Write another")}
                      </Button>
                      <FbLink url={selLive.comment.commentUrl} fallbackUrl={selLive.comment.postUrl} stop={false} />
                    </div>
                  </div>
                )}
                {(selLive?.comment?.state === "queued" || selLive?.comment?.state === "approved" || (!selLive?.comment && selected.channel === "comment" && selected.status === "active")) && (
                  <div className="mx-auto max-w-xl rounded-xl border border-dashed p-3 text-sm" role="status">
                    <p className="font-semibold">
                      {commentStatusOf(selected)?.label ?? t("Comment: queued")}
                      {" — "}
                      {commentStatusOf(selected)?.title
                        ? tAgent(commentStatusOf(selected)!.title)
                        : t("the agent posts it under their comment/post when its turn comes. It has not been sent yet.")}
                    </p>
                  </div>
                )}
                {selLive?.comment && ["posted", "followed-up", "replied", "no-response", "they-messaged"].includes(selLive.comment.state) && (
                  <div className="mx-auto max-w-xl rounded-xl border border-success/40 bg-success/10 p-3 text-sm" role="status">
                    <p className="font-semibold">{t("Comment sent — waiting for them to message you.")}</p>
                    {selLive.comment.postedText && <p className="mt-1 whitespace-pre-wrap break-words">{selLive.comment.postedText}</p>}
                  </div>
                )}
                {selLive?.comment?.state === "pending" && (
                  <div className="mx-auto max-w-xl space-y-1 rounded-xl border border-dashed border-amber-500/60 bg-amber-500/10 p-3 text-sm" role="status">
                    <p className="font-semibold">{t("Comment pending — Facebook is holding it for approval, so it is not sent yet. The agent checks again and marks it sent once Facebook publishes it.")}</p>
                    <p className="whitespace-pre-wrap break-words">{selLive.comment.draft || selLive.comment.postedText}</p>
                    <div className="flex flex-wrap items-center gap-2 pt-1">
                      <Button size="sm" onClick={() => void approveComment(selected.id, undefined)}>
                        <Check /> {t("Retry posting")}
                      </Button>
                      <FbLink url={selLive.comment.commentUrl} fallbackUrl={selLive.comment.postUrl} stop={false} />
                    </div>
                  </div>
                )}
                {selLive?.comment?.state === "approved" && selLive.comment.draft && (
                  <div className="mx-auto max-w-xl space-y-1 rounded-xl border border-dashed border-violet-500/60 bg-violet-500/10 p-3 text-sm" role="status">
                    <p className="whitespace-pre-wrap break-words">{selLive.comment.draft}</p>
                  </div>
                )}
                {selLive?.comment?.state === "failed" && (
                  <div className="mx-auto max-w-xl space-y-2 rounded-xl border border-destructive/40 bg-destructive/5 p-3 text-sm" role="alert">
                    <p className="font-semibold">{t("The comment could not be posted")}</p>
                    {selLive.comment.lastError && <p className="text-xs">{tAgent(selLive.comment.lastError)}</p>}
                    <p className="text-xs text-muted-foreground">{t("Open it on Facebook to check, then retry if it is not there.")}</p>
                    <div className="flex flex-wrap items-center gap-2">
                      <Button size="sm" onClick={() => void approveComment(selected.id, undefined)}>
                        <Check /> {t("Retry posting")}
                      </Button>
                      <FbLink url={selLive.comment.commentUrl} fallbackUrl={selLive.comment.postUrl} stop={false} />
                    </div>
                  </div>
                )}
                {selLive?.unverified && (
                  <div className="flex flex-wrap items-center justify-center gap-2 text-center text-[11px] text-muted-foreground" role="status">
                    <span>{t("Sent (not verified yet) — the agent checks again later and never sends it twice by itself.")}</span>
                    <button
                      type="button"
                      className="underline hover:text-primary"
                      onClick={() => {
                        const last = messages.filter((m) => m.role === "agent").at(-1);
                        if (last && window.confirm(t("Check Messenger first, it may already be sent. Send it now?"))) void sendOwnMessage(selected.id, last.text);
                      }}
                    >
                      {t("Send again…")}
                    </button>
                  </div>
                )}
                {selLive?.linkPending && (
                  <p className="text-center text-[11px] text-muted-foreground">
                    {t("Sent. The chat link will appear in Messenger soon — it is recovered in the background (nothing is sent again).")}
                  </p>
                )}
                {messages.length === 0 && selected.status !== "not-started" && !(selLive?.events?.length) && (
                  <EmptyState title={t("No messages yet")} />
                )}
                {timeline.map((row) => {
                  const dk = dayKey(row.at);
                  const sep = dk !== lastDay;
                  lastDay = dk;
                  if (row.kind === "comment") {
                    return (
                      <div key="posted-comment">
                        {sep && (
                          <div className="my-3 flex items-center gap-3 text-[11px] font-medium text-muted-foreground">
                            <span className="h-px flex-1 bg-border" />
                            {dateLabel(row.at)}
                            <span className="h-px flex-1 bg-border" />
                          </div>
                        )}
                        <div className="flex justify-end">
                          <div className="max-w-[85%] space-y-1 rounded-2xl rounded-br-sm border border-violet-500/60 bg-violet-500/15 px-3.5 py-2 text-sm sm:max-w-[70%]">
                            <p className="flex items-center gap-1 text-[11px] font-semibold uppercase tracking-wide text-violet-600 dark:text-violet-300">
                              <CheckCheck className="size-3" aria-hidden="true" />
                              {selected.sourceType === "post" ? t("Public comment on their post") : t("Public reply to their comment")} · {timeOf(row.at)}
                            </p>
                            <p className="whitespace-pre-wrap break-words">{posted?.postedText}</p>
                            {(() => {
                              const proof = [...(selLive?.events ?? [])].reverse().find((e) => e.kind === "comment" && e.shot);
                              return proof?.shot ? (
                                <button type="button" className="block overflow-hidden rounded border bg-muted" onClick={() => setShotOpen(proof.shot ?? null)} title={t("Open the proof screenshot")}>
                                  <img src={shotUrl(state.settings.agentUrl, proof.shot)} alt={t("Proof screenshot")} data-proof-kind="comment" className="h-14 w-24 cursor-zoom-in object-cover object-top" loading="lazy" />
                                </button>
                              ) : null;
                            })()}
                            <FbLink url={posted?.postedUrl || posted?.commentUrl} fallbackUrl={posted?.postUrl} label={t("Check it on Facebook")} stop={false} />
                            {!cleanFbLink(posted?.postedUrl || posted?.commentUrl) && !cleanFbLink(posted?.postUrl) && (
                              <p className="text-[11px] text-muted-foreground">{t("Re-sync to get the exact comment link")}</p>
                            )}
                          </div>
                        </div>
                      </div>
                    );
                  }
                  if (row.kind === "event") {
                    return (
                      <div key={`e-${row.e.id}`}>
                        {sep && (
                          <div className="my-3 flex items-center gap-3 text-[11px] font-medium text-muted-foreground">
                            <span className="h-px flex-1 bg-border" />
                            {dateLabel(row.at)}
                            <span className="h-px flex-1 bg-border" />
                          </div>
                        )}
                        <p className={`py-0.5 text-center text-[11px] text-muted-foreground ${row.e.resolved ? "opacity-50" : ""}`}>
                          {row.e.kind === "check" ? (
                            <>
                              · {t("Last checked Inbox, Requests and Spam")} · {timeOf(row.at)} — {t("nothing new")}
                            </>
                          ) : (
                            <>
                              · {tAgent(row.e.text)} · {timeOf(row.at)}
                              {row.e.resolved ? ` · ${t("resolved")}` : ""}
                            </>
                          )}
                        </p>
                        {(row.e.shot || row.e.url) && (
                          <div className="flex flex-col items-center gap-1 py-1">
                            {row.e.shot && (
                              <button
                                type="button"
                                className="overflow-hidden rounded border bg-muted"
                                onClick={() => setShotOpen(row.e.shot ?? null)}
                                title={t(proofLabelForEvent(row.e.kind) ?? "Open the screenshot")}
                              >
                                <img
                                  src={shotUrl(state.settings.agentUrl, row.e.shot)}
                                  alt={t(proofLabelForEvent(row.e.kind) ?? "Screenshot of the problem")}
                                  data-proof-kind={row.e.kind}
                                  className="h-14 w-24 cursor-zoom-in object-cover object-top"
                                  loading="lazy"
                                />
                              </button>
                            )}
                            {/* Proof screenshot + its exact Facebook link,
                                so the issue can be physically double-verified.
                                Old events have no stored url: fall back to
                                this chat's comment/post link. */}
                            <FbLink
                              url={row.e.url || posted?.postedUrl || posted?.commentUrl}
                              fallbackUrl={posted?.postUrl}
                              label={t("Check it on Facebook")}
                              stop={false}
                            />
                          </div>
                        )}
                      </div>
                    );
                  }
                  const m = row.m;
                  const mine = m.role === "agent";
                  return (
                    <div key={m.id}>
                      {sep && (
                        <div className="my-3 flex items-center gap-3 text-[11px] font-medium text-muted-foreground">
                          <span className="h-px flex-1 bg-border" />
                          {dateLabel(m.createdAt)}
                          <span className="h-px flex-1 bg-border" />
                        </div>
                      )}
                      <div className={`flex ${mine ? "justify-end" : "justify-start"}`}>
                        <div className="max-w-[85%] space-y-1 sm:max-w-[70%]">
                          <div
                            className={`whitespace-pre-wrap break-words rounded-2xl px-3.5 py-2 text-sm ${
                              mine
                                ? `rounded-br-sm bg-primary text-primary-foreground ${m.delivery === "pending-messenger" ? "opacity-80" : ""} ${m.delivery === "failed" ? "ring-2 ring-destructive" : ""}`
                                : "rounded-bl-sm bg-muted text-foreground"
                            }`}
                          >
                            {m.text}
                          </div>
                          <p className={`flex items-center gap-1 text-[11px] text-muted-foreground tabular ${mine ? "justify-end" : ""}`}>
                            <DeliveryIcon m={m} />
                            <span>
                              {captionOf(m)} · {timeOf(m.createdAt)}
                            </span>
                          </p>
                          {/* "Auto retrying" is a claim about a real
                          retry: show it only when the send stage
                          actually is a queued retry (stage "queued"
                          or a retry detail). A plain pending message
                          with no retry queued must not wear the label
                          — the live caption above already shows its
                          real stage ("Sending to Messenger…"). */}
                          {mine && m.delivery === "pending-messenger" &&
                            ((m.sendStageDetail && /retry/i.test(m.sendStageDetail)) || m.sendStage === "queued") && (
                            <div className="flex flex-col items-end gap-1">
                              <p className="text-[11px] text-muted-foreground">
                                {t("Auto retrying — the agent keeps trying until this is sent. No need to press anything.")}
                              </p>
                              <Button variant="outline" size="sm" onClick={() => void cancelQueued(selected.id)}>
                                {t("Cancel")}
                              </Button>
                            </div>
                          )}
                          {mine && (m.delivery === "in-app" || m.delivery === "failed") && (
                            selLive?.accountRest ? (
                              <p className="text-right text-[11px] text-amber-600">
                                {t("This account is resting")}: {tAgent(selLive.accountRest)}
                              </p>
                            ) : (
                              <div className={`flex ${mine ? "justify-end" : ""}`}>
                                <Button variant="outline" size="sm" onClick={() => retryMessage(m)} disabled={sending}>
                                  <Send /> {sending ? t("Sending…") : t("Send to Messenger now")}
                                </Button>
                              </div>
                            )
                          )}
                        </div>
                      </div>
                    </div>
                  );
                })}
                {selected.status === "active" && queue && (
                  <div className="flex justify-end pt-1" role="status" aria-live="polite">
                    <div className="flex items-center gap-2 rounded-2xl rounded-br-sm border border-dashed bg-card px-3 py-2 text-xs text-muted-foreground">
                      {queue.state === "drafting" ? (
                        <span className="flex gap-0.5" aria-hidden="true">
                          <span className="size-1.5 animate-bounce rounded-full bg-primary [animation-delay:-0.3s]" />
                          <span className="size-1.5 animate-bounce rounded-full bg-primary [animation-delay:-0.15s]" />
                          <span className="size-1.5 animate-bounce rounded-full bg-primary" />
                        </span>
                      ) : (
                        <Clock className="size-3" aria-hidden="true" />
                      )}
                      {queueText}
                    </div>
                  </div>
                )}
              </div>

              {/* Composer, pinned at the bottom */}
              {selected.status === "not-started" ? (
                <div className="shrink-0 border-t bg-muted/40 px-4 py-3 text-center text-sm text-muted-foreground">
                  {t("Not started — the auto sequence is already running for this client. Nothing to pick here.")}
                </div>
              ) : selected.status === "active" && channelOf(selected) === "comment" ? (
                <div className="shrink-0 border-t bg-muted/40 px-4 py-3 text-center text-sm text-muted-foreground">
                  {t("Waiting for them to message you. When they do, this becomes a normal chat and the AI continues.")}
                </div>
              ) : selected.status === "active" ? (
                <div className="shrink-0 border-t bg-card p-3 sm:px-4">
                  <div className="flex items-end gap-2">
                    <Textarea
                      aria-label={t("Type a message as yourself")}
                      className="max-h-32 min-h-10 resize-none"
                      rows={1}
                      value={ownText}
                      onChange={(e) => setOwnText(e.target.value)}
                      onKeyDown={(e) => {
                        if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
                          e.preventDefault();
                          sendOwn();
                        }
                      }}
                      placeholder={t("Write your own message… (Enter to send, Shift+Enter for a new line)")}
                    />
                    <Button onClick={sendOwn} disabled={!ownText.trim()} aria-label={t("Send as yourself")}>
                      <Send /> <span className="hidden sm:inline">{t("Send")}</span>
                    </Button>
                  </div>
                </div>
              ) : (
                <div className="shrink-0 border-t bg-muted/40 px-4 py-3 text-center text-sm text-muted-foreground">
                  {selected.status === "completed"
                    ? t("This chat is Completed. Reopen it from the details panel to write again.")
                    : t("This chat is marked Done. Reopen it from the details panel to write again.")}
                </div>
              )}
            </>
          )}
        </section>

        {/* ---------------- Right: details ---------------- */}
        {selected && (
          <>
            {mobileDetails && (
              <button
                aria-label={t("Hide details")}
                className="fixed inset-0 z-20 bg-black/40 xl:hidden"
                onClick={() => setMobileDetails(false)}
              />
            )}
            <aside
              className={`min-h-0 w-[320px] max-w-[92vw] shrink-0 flex-col overflow-y-auto border-l bg-card ${
                mobileDetails ? "fixed inset-y-0 right-0 z-30 flex shadow-xl xl:static xl:shadow-none" : "hidden"
              } ${detailsOpen ? "xl:flex" : ""}`}
              aria-label={t("Details")}
            >
              <div className="flex items-center justify-between border-b px-4 py-3 xl:hidden">
                <span className="text-sm font-semibold">{t("Details")}</span>
                <Button variant="ghost" size="sm" onClick={() => setMobileDetails(false)}>
                  {t("Close")}
                </Button>
              </div>
              <div className="space-y-5 p-4">
                <section>
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Lead")}</h3>
                  <p className="mt-1.5 text-sm">
                    <a href={selected.profileUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 text-primary hover:underline">
                      {t("Open Facebook profile")} <ExternalLink className="size-3" />
                    </a>
                  </p>
                  {selected.shortlistNote && <p className="mt-1 text-sm text-muted-foreground">{selected.shortlistNote}</p>}
                  <p className="mt-1 text-xs text-muted-foreground">
                    {t("Chat started")} {new Date(selected.createdAt).toLocaleDateString(lang === "zh" ? "zh-CN" : [])}
                  </p>
                </section>

                <section>
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Why this person")}</h3>
                  <blockquote className="mt-1.5 rounded-md border-l-2 border-primary bg-muted/50 p-3 text-sm italic text-muted-foreground">
                    “{selected.sourceText}”
                  </blockquote>
                  <FbLink
                    className="mt-1.5"
                    url={selCommentUrl}
                    fallbackUrl={selPostUrl}
                    label={selected.sourceType === "comment" ? t("Open the comment") : t("Open the post")}
                    stop={false}
                  />
                </section>

                <section className="space-y-2">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Chat instructions")}</h3>
                  <p className="text-xs text-muted-foreground">
                    {t("The AI follows this script and works only toward this end goal. If the person asks about something else, it asks you instead of answering.")}
                  </p>
                  <div className="space-y-1.5">
                    <Label htmlFor="chat-topic">{t("What to talk about")}</Label>
                    <Textarea
                      id="chat-topic"
                      rows={6}
                      maxLength={1500}
                      value={topicText}
                      onChange={(e) => setTopicText(e.target.value)}
                      placeholder={t("Script for this person (intro, tone, steps, rules)")}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="chat-goal">{t("End goal")}</Label>
                    <Textarea
                      id="chat-goal"
                      rows={2}
                      value={goalText}
                      onChange={(e) => setGoalText(e.target.value)}
                      placeholder={t("e.g. The person joins my WhatsApp group (when they do, the chat is marked Completed)")}
                    />
                  </div>
                  <Button size="sm" disabled={!instructionsChanged} onClick={saveInstructions}>
                    {t("Save instructions")}
                  </Button>
                </section>

                <section className="flex flex-col gap-2">
                  {selected.status === "active" && (
                    <Button
                      variant="outline"
                      size="sm"
                      title={t("The end goal is reached: the lead becomes Completed and the AI stops writing to this person")}
                      onClick={() => void completeThread(selected.id, true)}
                    >
                      <Flag /> {t("Mark completed")}
                    </Button>
                  )}
                  <Button
                    variant="outline"
                    size="sm"
                    onClick={() =>
                      selected.status === "completed"
                        ? void completeThread(selected.id, false)
                        : setThreadStatus(selected.id, selected.status === "active" ? "done" : "active")
                    }
                  >
                    <CheckCircle2 />
                    {selected.status === "active" ? t("Mark done") : t("Reopen")}
                  </Button>
                  <Button
                    variant={armedOpen ? "destructive" : "outline"}
                    size="sm"
                    disabled={deleting}
                    title={
                      armedOpen
                        ? t("Click again to confirm — this deletes the chat from LeadHunter only; messages already sent on Facebook stay sent")
                        : t("Delete this chat from LeadHunter only — messages already sent on Facebook stay sent")
                    }
                    onClick={deleteOpenThread}
                  >
                    <Trash2 />
                    {deleting ? t("Deleting…") : armedOpen ? t("Confirm delete?") : t("Delete")}
                  </Button>
                </section>

                {selected.status === "active" && (
                  <details className="rounded-md border p-3 text-sm">
                    <summary className="cursor-pointer font-medium">{t("Manual tools")}</summary>
                    <div className="mt-3 space-y-2">
                      <Label htmlFor="candidate-reply">{t("Paste the candidate's reply from Messenger")}</Label>
                      <Textarea
                        id="candidate-reply"
                        value={replyText}
                        onChange={(e) => setReplyText(e.target.value)}
                        placeholder={t("Paste what they actually replied…")}
                        rows={2}
                      />
                      <div className="flex flex-wrap gap-2">
                        <Button size="sm" onClick={addReply} disabled={!replyText.trim()}>
                          <Send /> {t("Add reply")}
                        </Button>

                      </div>
                      <p className="text-xs text-muted-foreground">
                        {t("Local draft helper — when the agent is watching, live replies are written automatically by the local AI. Use this only to draft a reply by hand.")}
                      </p>
                    </div>
                  </details>
                )}
              </div>
            </aside>
          </>
        )}
      </div>

      {/* New chat (manual) */}
      <Dialog open={!!shotOpen} onOpenChange={(o) => !o && setShotOpen(null)}>
        <DialogContent className="max-h-[92vh] max-w-5xl overflow-auto">
          <DialogHeader>
            <DialogTitle>{t("Screenshot of the problem")}</DialogTitle>
            <DialogDescription>{t("This is what the agent's browser showed when the problem happened.")}</DialogDescription>
          </DialogHeader>
          {shotOpen && <img src={shotUrl(state.settings.agentUrl, shotOpen)} alt={t("Screenshot of the problem")} className="w-full rounded border" />}
        </DialogContent>
      </Dialog>
      <Dialog open={newOpen} onOpenChange={setNewOpen}>
        <DialogContent className="max-h-[90vh] overflow-y-auto sm:max-w-lg">
          <DialogHeader>
            <DialogTitle>{t("New chat")}</DialogTitle>
            <DialogDescription>{t("Who are you chatting with, and where did you find them?")}</DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="profile-url">{t("Profile link *")}</Label>
              <Input id="profile-url" value={profileUrl} onChange={(e) => setProfileUrl(e.target.value)} placeholder="https://www.facebook.com/someone" />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="profile-name">{t("Name *")}</Label>
              <Input id="profile-name" value={profileName} onChange={(e) => setProfileName(e.target.value)} placeholder="e.g. Sana Mirza" />
            </div>
            <div className="space-y-1.5">
              <Label>{t("Found from")}</Label>
              <Select value={sourceType} onValueChange={(v) => setSourceType(v as InboxSourceType)}>
                <SelectTrigger>
                  <SelectValue />
                </SelectTrigger>
                <SelectContent>
                  <SelectItem value="comment">{t("A comment")}</SelectItem>
                  <SelectItem value="post">{t("A post")}</SelectItem>
                </SelectContent>
              </Select>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="source-text">{sourceType === "comment" ? t("Their comment *") : t("Their post *")}</Label>
              <Textarea id="source-text" value={sourceText} onChange={(e) => setSourceText(e.target.value)} placeholder={t("Paste the exact comment or post text…")} rows={3} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="source-url">{t("Link to that comment / post")}</Label>
              <Input id="source-url" value={sourceUrl} onChange={(e) => setSourceUrl(e.target.value)} placeholder="https://www.facebook.com/groups/…/posts/…" />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="shortlist-note">{t("Note (optional)")}</Label>
              <Input id="shortlist-note" value={shortlistNote} onChange={(e) => setShortlistNote(e.target.value)} placeholder={t("Why this person? e.g. asked where to start")} />
            </div>
            {formError && <p className="text-sm text-destructive">{formError}</p>}
            <p className="text-xs text-muted-foreground">
              {t("Starting a chat composes the first message from your script right away")}
              {agentOnline === false
                ? ` ${t("— as an in-app draft, because the agent is not running.")}`
                : ` ${t("— and sends it to Messenger when the agent is running.")}`}
            </p>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setNewOpen(false)}>
              {t("Cancel")}
            </Button>
            <Button onClick={startChat} disabled={sending}>
              <Send /> {sending ? t("Starting chat…") : t("Start chat")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}
