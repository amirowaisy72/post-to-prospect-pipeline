import { createFileRoute, Link } from "@tanstack/react-router";
import {
  Ban,
  CheckCircle2,
  ExternalLink,
  Flag,
  Inbox as InboxIcon,
  MessageSquarePlus,
  Send,
  Sparkles,
  Trash2,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Textarea } from "@/components/ui/textarea";
import { EmptyState, PageHeader } from "@/components/page-header";
import { AgentHelpCard } from "@/components/agent-help-card";
import { AgentQuestionsCard } from "@/components/agent-questions-card";
import { AgentSchedulesCard } from "@/components/agent-schedules-card";
import { messagesForThread, sendStatusCaption, threadsForAccount } from "@/lib/leadhunter-service";
import { mockInboxReply } from "@/lib/mock-chat";
import { useActiveAccountData, useStore } from "@/lib/store";
import type { ChatMessage, ChatScript, InboxSourceType } from "@/lib/types";

export const Route = createFileRoute("/inbox")({
  head: () => ({
    meta: [
      { title: "Inbox — LeadHunter" },
      {
        name: "description",
        content:
          "Chat with shortlisted candidates. The agent opens with their comment or post, then follows your script.",
      },
      { property: "og:title", content: "Inbox — LeadHunter" },
      {
        property: "og:description",
        content:
          "Chat with shortlisted candidates. The agent opens with their comment or post, then follows your script.",
      },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: InboxPage,
});

const timeOf = (iso: string) =>
  new Date(iso).toLocaleString([], {
    month: "short",
    day: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  });

/** Per-message delivery label — see sendStatusCaption in
 * leadhunter-service (live send stage + age, or the plain reason
 * when a send failed). */

function InboxPage() {
  const {
    state,
    createChatThread,
    addChatMessage,
    setThreadStatus,
    updateChatScript,
    startChatDelivery,
    sendOwnMessage,
    deleteChatThread,
    refreshChatLive,
    sendChatWatch,
    stopAllChatting,
    completeThread,
    updateThreadInstructions,
    replyQueue,
  } = useStore();
  const { accountId } = useActiveAccountData();
  const account = state.accounts.find((a) => a.id === accountId);

  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [page, setPage] = useState(1);
  const boxRef = useRef<HTMLDivElement>(null);
  const [showForm, setShowForm] = useState(false);
  const [profileUrl, setProfileUrl] = useState("");
  const [profileName, setProfileName] = useState("");
  const [sourceType, setSourceType] = useState<InboxSourceType>("comment");
  const [sourceText, setSourceText] = useState("");
  const [sourceUrl, setSourceUrl] = useState("");
  const [shortlistNote, setShortlistNote] = useState("");
  const [formError, setFormError] = useState("");
  const [replyText, setReplyText] = useState("");
  const [ownText, setOwnText] = useState("");
  const [draft, setDraft] = useState<ChatScript>(state.chatScript);
  // Per-chat instructions (what to talk about / the end goal) being edited.
  const [topicText, setTopicText] = useState("");
  const [goalText, setGoalText] = useState("");
  const [view, setView] = useState<"all" | "active" | "completed" | "done">("all");
  // Live agent state: null = not checked yet.
  const [agentOnline, setAgentOnline] = useState<boolean | null>(null);
  const [watching, setWatching] = useState(false);
  const [sending, setSending] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [deleting, setDeleting] = useState(false);
  // Two-click in-page delete confirm (same pattern as Sources):
  // first click arms, second click deletes. 8 s arm timeout.
  const [armedOpen, setArmedOpen] = useState(false);
  const [armedRowId, setArmedRowId] = useState<string | null>(null);
  const armTimer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (armTimer.current) window.clearTimeout(armTimer.current);
    },
    [],
  );

  // Switching account resets the page.
  useEffect(() => {
    setSelectedId(null);
    setShowForm(false);
    setArmedOpen(false);
    setArmedRowId(null);
  }, [accountId]);
  // Keep the script editor in sync when the saved script changes elsewhere.
  useEffect(() => setDraft(state.chatScript), [state.chatScript]);

  // Poll the chat agent for live thread states; (re)start the watcher
  // when it is down but active threads exist. Polls every 10s while
  // this page is open. The ref holds the latest store actions so the
  // interval never restarts on store changes.
  const liveRef = useRef({ refreshChatLive, sendChatWatch });
  liveRef.current = { refreshChatLive, sendChatWatch };
  useEffect(() => {
    let cancelled = false;
    const poll = () => {
      void liveRef.current.refreshChatLive().then((r) => {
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
    const timer = window.setInterval(poll, 10000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
  }, [accountId]);

  const allThreads = threadsForAccount(state, accountId);
  // Priority: client replied and waiting (0), failed send (1), other active (2), done (3).
  const rank = (t: (typeof allThreads)[number]) => {
    if (t.status !== "active") return 3;
    const last = messagesForThread(state, t.id).at(-1);
    if (!last) return 2;
    if (last.role === "candidate") return 0;
    if (last.delivery === "failed") return 1;
    return 2;
  };
  const lastAt = (id: string) => messagesForThread(state, id).at(-1)?.createdAt ?? "";
  const sortedAll = [...allThreads].sort(
    (a, b) => rank(a) - rank(b) || lastAt(b.id).localeCompare(lastAt(a.id)),
  );
  const countOf = (v: "active" | "completed" | "done") => sortedAll.filter((t) => t.status === v).length;
  const sortedThreads = view === "all" ? sortedAll : sortedAll.filter((t) => t.status === view);
  const PAGE_SIZE = 10;
  const pageCount = Math.max(1, Math.ceil(sortedThreads.length / PAGE_SIZE));
  const curPage = Math.min(page, pageCount);
  const pagedThreads = sortedThreads.slice((curPage - 1) * PAGE_SIZE, curPage * PAGE_SIZE);
  const selected = sortedAll.find((t) => t.id === selectedId) ?? null;
  // Follow the open chat's saved instructions.
  useEffect(() => {
    setTopicText(selected?.topic ?? "");
    setGoalText(selected?.endGoal ?? "");
  }, [selected?.id, selected?.topic, selected?.endGoal]);
  const messages = selected ? messagesForThread(state, selected.id) : [];
  // Wall clock for the send-stage age ("· 45s"). Ticks once a second
  // only while the open thread has a send in flight — otherwise the
  // captions are static and no re-render is needed.
  const hasPendingSend = messages.some((m) => m.delivery === "pending-messenger");
  useEffect(() => {
    const el = boxRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages.length, selectedId]);
  const [nowMs, setNowMs] = useState(() => Date.now());
  useEffect(() => {
    if (!hasPendingSend) return;
    const timer = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => window.clearInterval(timer);
  }, [hasPendingSend]);
  const lastMessage = (threadId: string) => messagesForThread(state, threadId).at(-1);

  const startChat = () => {
    setFormError("");
    if (!accountId) {
      setFormError("Create an account first — chats belong to an account.");
      return;
    }
    const created = createChatThread({
      profileUrl,
      profileName,
      sourceType,
      sourceText,
      sourceUrl,
      shortlistNote,
    });
    if (!created) return; // the store already showed the validation error
    setProfileUrl("");
    setProfileName("");
    setSourceType("comment");
    setSourceText("");
    setSourceUrl("");
    setShortlistNote("");
    setShowForm(false);
    setSelectedId(created.thread.id);
    // Hand the first message to the chat agent for live delivery.
    // A failed hand-off leaves the message as an in-app draft.
    // Pass the state the thread was just created in — the store's
    // ref does not contain it yet in this tick.
    setSending(true);
    void startChatDelivery(created.thread, created.firstMessageId, created.state).finally(() =>
      setSending(false),
    );
  };

  /**
   * Retry any own message that never reached Messenger: the first
   * message of a thread created while the agent was down, a send the
   * agent reported as failed, or a message typed as yourself when
   * the agent was down. Reuses the same hand-off as a fresh chat
   * (delivery flips to Sending… then Sent/Failed via the poll),
   * then joins the watcher like a fresh live chat so replies are
   * answered the moment they arrive. A failed hand-off leaves the
   * draft in place — the button stays, so the user can try again
   * once the agent is up.
   */
  const retryMessage = (message: ChatMessage) => {
    if (!selected || sending) return;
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

  /** Type a message as yourself: it lands on your side of the
   * thread (orange, like the first message) and goes to Messenger
   * through the same live delivery when the agent runs. */
  const sendOwn = () => {
    if (!selected || !ownText.trim() || sending) return;
    setSending(true);
    void sendOwnMessage(selected.id, ownText).finally(() => {
      setSending(false);
      setOwnText("");
    });
  };

  /**
   * Delete the open thread (two-click in-page confirm). Local-only:
   * the chat leaves LeadHunter and the agent forgets it too — a
   * message already sent on Facebook stays sent. The profile is
   * freed, so a New chat with the same person is allowed again.
   */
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

  /** Per-row delete in the Chats list (same two-click confirm). */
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

  const generateReply = () => {
    if (!selected) return;
    const text = mockInboxReply({
      profileName: selected.profileName,
      sourceType: selected.sourceType,
      sourceText: selected.sourceText,
      script: state.chatScript,
      history: messages.map((m) => ({ role: m.role, text: m.text })),
    });
    addChatMessage(selected.id, "agent", text);
  };

  const instructionsChanged =
    !!selected && (topicText.trim() !== (selected.topic ?? "") || goalText.trim() !== (selected.endGoal ?? ""));
  const saveInstructions = () => {
    if (!selected) return;
    updateThreadInstructions(selected.id, { topic: topicText, endGoal: goalText });
    toast.success("Instructions saved — the AI will follow only these in this chat");
  };

  const saveScript = () => {
    updateChatScript(draft);
  };

  return (
    <>
      <AgentHelpCard />
      <AgentQuestionsCard />
      <AgentSchedulesCard />
      <PageHeader
        title="Inbox"
        description="Chat with shortlisted candidates. Start a chat, and the agent opens by referencing their comment or post, introduces itself, then follows your script — the goal is to convince the client and push them to a call."
        actions={
          <Button onClick={() => setShowForm((s) => !s)} disabled={!account}>
            <MessageSquarePlus /> New chat
          </Button>
        }
      />

      <div
        className={`mb-6 flex items-start gap-3 rounded-lg border p-4 ${agentOnline
          ? "border-success/40 bg-success/10"
          : "border-dashed border-primary/40 bg-accent/60"
          }`}
      >
        <InboxIcon className="mt-0.5 size-5 shrink-0 text-primary" />
        <div className="min-w-0 flex-1">
          {agentOnline === null ? (
            <>
              <p className="text-sm font-semibold text-accent-foreground">
                Checking the chat agent…
              </p>
              <p className="text-sm text-muted-foreground">
                Looking for the agent on this PC (run-agent.bat).
              </p>
            </>
          ) : agentOnline ? (
            <>
              <p className="text-sm font-semibold text-accent-foreground">
                Live — Messenger connected{watching ? " · watching for replies" : ""}.
              </p>
              <p className="text-sm text-muted-foreground">
                New chats send their first message to Messenger right away, and the agent
                replies the moment a selected candidate answers. It only ever chats with
                the candidates you started here.
              </p>
            </>
          ) : (
            <>
              <p className="text-sm font-semibold text-accent-foreground">
                In-app only — Messenger delivery is not connected.
              </p>
              <p className="text-sm text-muted-foreground">
                The chat agent is not running, so agent messages below are drafts stored in
                LeadHunter; they have <strong>not</strong> been sent to Facebook Messenger.
                Start the agent (run-agent.bat, agent window), then come back — new chats
                will send live. Until then, paste the candidate&apos;s real replies from
                Messenger here, generate the next draft, and send it yourself.
              </p>
            </>
          )}
        </div>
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
            <Ban /> {stopping ? "Stopping…" : "Stop all chatting"}
          </Button>
        )}
      </div>

      {!account ? (
        <EmptyState title="No account yet">
          Create an account on the{" "}
          <Link to="/accounts" className="font-semibold text-primary">
            Accounts
          </Link>{" "}
          page first.
        </EmptyState>
      ) : (
        <div className="grid items-start gap-6 lg:grid-cols-[340px_1fr]">
          {/* Left: new-chat form + thread list */}
          <div className="space-y-6">
            {showForm && (
              <Card className="shadow-card">
                <CardHeader>
                  <CardTitle className="text-base">New chat</CardTitle>
                  <CardDescription>
                    Who are you chatting with, and what were they shortlisted from?
                  </CardDescription>
                </CardHeader>
                <CardContent className="space-y-4">
                  <div className="space-y-1.5">
                    <Label htmlFor="profile-url">Profile link *</Label>
                    <Input
                      id="profile-url"
                      value={profileUrl}
                      onChange={(e) => setProfileUrl(e.target.value)}
                      placeholder="https://www.facebook.com/someone"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="profile-name">Name *</Label>
                    <Input
                      id="profile-name"
                      value={profileName}
                      onChange={(e) => setProfileName(e.target.value)}
                      placeholder="e.g. Sana Mirza"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label>Shortlisted from</Label>
                    <Select
                      value={sourceType}
                      onValueChange={(v) => setSourceType(v as InboxSourceType)}
                    >
                      <SelectTrigger>
                        <SelectValue />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectItem value="comment">A comment</SelectItem>
                        <SelectItem value="post">A post</SelectItem>
                      </SelectContent>
                    </Select>
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="source-text">
                      {sourceType === "comment" ? "Their comment *" : "Their post *"}
                    </Label>
                    <Textarea
                      id="source-text"
                      value={sourceText}
                      onChange={(e) => setSourceText(e.target.value)}
                      placeholder="Paste the exact comment or post text…"
                      rows={3}
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="source-url">Link to that comment / post</Label>
                    <Input
                      id="source-url"
                      value={sourceUrl}
                      onChange={(e) => setSourceUrl(e.target.value)}
                      placeholder="https://www.facebook.com/groups/…/posts/…"
                    />
                  </div>
                  <div className="space-y-1.5">
                    <Label htmlFor="shortlist-note">Note (optional)</Label>
                    <Input
                      id="shortlist-note"
                      value={shortlistNote}
                      onChange={(e) => setShortlistNote(e.target.value)}
                      placeholder="Why this person? e.g. Rich Beginner, asked where to start"
                    />
                  </div>
                  {formError && <p className="text-sm text-destructive">{formError}</p>}
                  <Button className="w-full" onClick={startChat} disabled={sending}>
                    <Send /> {sending ? "Starting chat…" : "Start chat"}
                  </Button>
                  <p className="text-xs text-muted-foreground">
                    Starting a chat composes the first message from your script right away
                    {agentOnline === false
                      ? " — as an in-app draft, because the agent is not running."
                      : " — and sends it to Messenger when the agent is running."}
                  </p>
                </CardContent>
              </Card>
            )}

            <Card className="shadow-card">
              <CardHeader>
                <CardTitle className="text-base">Chats</CardTitle>
                <CardDescription>
                  {sortedThreads.length} chat{sortedThreads.length === 1 ? "" : "s"} for{" "}
                  {account.name}
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-2">
                {pageCount > 1 && (
                  <div className="flex items-center justify-between pb-1">
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={curPage <= 1}
                      onClick={() => setPage(curPage - 1)}
                    >
                      Prev
                    </Button>
                    <span className="text-xs text-muted-foreground tabular">
                      Page {curPage} / {pageCount}
                    </span>
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={curPage >= pageCount}
                      onClick={() => setPage(curPage + 1)}
                    >
                      Next
                    </Button>
                  </div>
                )}
                <div className="flex flex-wrap gap-1.5 pb-1" role="tablist" aria-label="Filter chats">
                  {(
                    [
                      ["all", "All", sortedAll.length],
                      ["active", "Active", countOf("active")],
                      ["completed", "Completed", countOf("completed")],
                      ["done", "Done", countOf("done")],
                    ] as const
                  ).map(([key, label, n]) => (
                    <Button
                      key={key}
                      size="sm"
                      role="tab"
                      aria-selected={view === key}
                      variant={view === key ? "default" : "outline"}
                      onClick={() => {
                        setView(key);
                        setPage(1);
                      }}
                    >
                      {label} · {n}
                    </Button>
                  ))}
                </div>
                {sortedThreads.length === 0 ? (
                  <EmptyState title={sortedAll.length === 0 ? "No chats yet" : "No chats in this view"}>
                    {sortedAll.length === 0
                      ? "Start your first chat with a shortlisted candidate."
                      : "Pick another tab above."}
                  </EmptyState>
                ) : (
                  pagedThreads.map((t) => {
                    const last = lastMessage(t.id);
                    const on = t.id === selectedId;
                    const armed = armedRowId === t.id;
                    return (
                      <div key={t.id} className="flex items-start gap-1.5">
                        <button
                          onClick={() => setSelectedId(t.id)}
                          className={`min-w-0 flex-1 rounded-lg border p-3 text-left transition-colors ${on ? "border-primary bg-accent/60" : "hover:bg-muted/50"
                            }`}
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="truncate text-sm font-semibold text-foreground">
                              {t.profileName}
                            </span>
                            <Badge
                              variant={t.status === "active" ? "success" : t.status === "completed" ? "info" : "neutral"}
                            >
                              {t.status === "active" ? "Active" : t.status === "completed" ? "Completed" : "Done"}
                            </Badge>
                          </div>
                          <p className="mt-0.5 truncate text-xs text-muted-foreground">
                            {t.sourceType === "comment" ? "From a comment" : "From a post"}
                            {t.shortlistNote ? ` · ${t.shortlistNote}` : ""}
                          </p>
                          {t.status === "active" && replyQueue[t.id] && (
                            <p className="mt-1 text-xs font-medium text-primary">
                              {replyQueue[t.id]!.state === "ready"
                                ? "Reply ready — sending soon"
                                : replyQueue[t.id]!.state === "drafting"
                                  ? "AI is writing a reply…"
                                  : "Waiting for the AI to write a reply"}
                            </p>
                          )}
                          {last && (
                            <p className="mt-1 line-clamp-1 text-xs text-muted-foreground">
                              {last.role === "agent" ? "You: " : `${t.profileName.split(" ")[0]}: `}
                              {last.text}
                            </p>
                          )}
                        </button>
                        <Button
                          variant={armed ? "destructive" : "ghost"}
                          size="icon"
                          className="mt-1 size-8 shrink-0"
                          aria-label={
                            armed
                              ? `Confirm delete chat with ${t.profileName}`
                              : `Delete chat with ${t.profileName}`
                          }
                          title={
                            armed
                              ? "Click again to confirm — this deletes the chat from LeadHunter only"
                              : "Delete this chat from LeadHunter only"
                          }
                          disabled={deleting}
                          onClick={() => deleteRowThread(t.id)}
                        >
                          <Trash2 className="size-4" />
                        </Button>
                      </div>
                    );
                  })
                )}
              </CardContent>
            </Card>
          </div>

          {/* Right: conversation + script */}
          <div className="space-y-6">
            {!selected ? (
              <Card className="shadow-card">
                <CardContent className="p-10">
                  <EmptyState title="Pick a chat, or start a new one">
                    Click a thread on the left to see the full conversation.
                  </EmptyState>
                </CardContent>
              </Card>
            ) : (
              <Card className="shadow-card">
                <CardHeader className="flex flex-row items-start justify-between space-y-0">
                  <div>
                    <CardTitle className="text-base">
                      <a
                        href={selected.profileUrl}
                        target="_blank"
                        rel="noreferrer"
                        className="inline-flex items-center gap-1 hover:text-primary"
                      >
                        {selected.profileName} <ExternalLink className="size-3.5" />
                      </a>
                    </CardTitle>
                    <CardDescription>
                      Shortlisted from a {selected.sourceType}
                      {selected.sourceUrl ? (
                        <>
                          {" · "}
                          <a
                            href={selected.sourceUrl}
                            target="_blank"
                            rel="noreferrer"
                            className="underline hover:text-primary"
                          >
                            open source
                          </a>
                        </>
                      ) : (
                        ""
                      )}
                    </CardDescription>
                  </div>
                  <div className="flex gap-2">
                    {selected.status === "active" && (
                      <Button
                        variant="outline"
                        size="sm"
                        title="The end goal is reached: the lead becomes Completed and the AI stops writing to this person"
                        onClick={() => void completeThread(selected.id, true)}
                      >
                        <Flag /> Mark completed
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
                      {selected.status === "active" ? "Mark done" : "Reopen"}
                    </Button>
                    <Button
                      variant={armedOpen ? "destructive" : "outline"}
                      size="sm"
                      disabled={deleting}
                      title={
                        armedOpen
                          ? "Click again to confirm — this deletes the chat from LeadHunter only; messages already sent on Facebook stay sent"
                          : "Delete this chat from LeadHunter only — messages already sent on Facebook stay sent"
                      }
                      onClick={deleteOpenThread}
                    >
                      <Trash2 />
                      {deleting ? "Deleting…" : armedOpen ? "Confirm delete?" : "Delete"}
                    </Button>
                  </div>
                </CardHeader>
                <CardContent className="space-y-4">
                  <blockquote className="rounded-lg border-l-2 border-primary bg-muted/40 p-3 text-sm italic text-muted-foreground">
                    Shortlisted from: “{selected.sourceText}”
                  </blockquote>

                  {selected.status === "completed" && (
                    <div className="rounded-lg border border-success/40 bg-success/10 p-3 text-sm">
                      <strong>Completed.</strong> The end goal was reached, so this lead is final. The AI will
                      not write to this person any more.
                    </div>
                  )}

                  <div className="space-y-3 rounded-lg border p-3">
                    <div>
                      <p className="text-sm font-semibold text-foreground">Instructions for this chat</p>
                      <p className="text-xs text-muted-foreground">
                        The AI talks only about this and works only toward this end goal. If the person asks
                        about something else, it asks you instead of answering.
                      </p>
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="chat-topic">What to talk about</Label>
                      <Textarea
                        id="chat-topic"
                        rows={2}
                        value={topicText}
                        onChange={(e) => setTopicText(e.target.value)}
                        placeholder="e.g. Only the free YouTube starter guide: how to grow the channel step by step"
                      />
                    </div>
                    <div className="space-y-1.5">
                      <Label htmlFor="chat-goal">End goal</Label>
                      <Textarea
                        id="chat-goal"
                        rows={2}
                        value={goalText}
                        onChange={(e) => setGoalText(e.target.value)}
                        placeholder="e.g. The person joins my WhatsApp group (when they do, the chat is marked Completed)"
                      />
                    </div>
                    <Button size="sm" disabled={!instructionsChanged} onClick={saveInstructions}>
                      Save instructions
                    </Button>
                  </div>

                  <div
                    ref={boxRef}
                    className="h-[420px] space-y-3 overflow-y-auto rounded-lg border bg-background/40 p-3"
                  >
                    {messages.length === 0 ? (
                      <EmptyState title="No messages yet" />
                    ) : (
                      messages.map((m) => (
                        <div
                          key={m.id}
                          className={`flex ${m.role === "agent" ? "justify-end" : "justify-start"}`}
                        >
                          <div
                            className="max-w-[80%] space-y-1 text-left"
                          >
                            <div
                              className={`inline-block rounded-2xl px-3.5 py-2.5 text-sm whitespace-pre-wrap ${m.role === "agent"
                                ? "rounded-br-sm bg-primary text-primary-foreground"
                                : "rounded-bl-sm bg-muted text-foreground"
                                }`}
                            >
                              {m.text}
                            </div>
                            <p className="text-[11px] text-muted-foreground tabular">
                              {sendStatusCaption(m, nowMs)} · {timeOf(m.createdAt)}
                            </p>
                            {m.role === "agent" &&
                              (m.delivery === "in-app" || m.delivery === "failed") && (
                                <div className="pt-1">
                                  <Button
                                    variant="outline"
                                    size="sm"
                                    onClick={() => retryMessage(m)}
                                    disabled={sending}
                                  >
                                    <Send /> {sending ? "Sending…" : "Send to Messenger now"}
                                  </Button>
                                </div>
                              )}
                          </div>
                        </div>
                      ))
                    )}
                  </div>

                  {selected.status === "active" && (
                    <div className="space-y-3 border-t pt-4">
                      <div className="space-y-1.5">
                        <Label htmlFor="own-message">Type a message as yourself</Label>
                        <Textarea
                          id="own-message"
                          className="h-20 resize-none"
                          value={ownText}
                          onChange={(e) => setOwnText(e.target.value)}
                          placeholder="Write your own message — it goes on your side, like the first message…"
                          rows={2}
                        />
                      </div>
                      <div className="flex flex-wrap gap-2">
                        <Button onClick={sendOwn} disabled={!ownText.trim() || sending}>
                          <Send /> {sending ? "Sending…" : "Send as yourself"}
                        </Button>
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Goes to Messenger right away when the agent is running; otherwise it
                        stays as a draft here with a retry.
                      </p>
                    </div>
                  )}

                  {selected.status === "active" && (
                    <div className="space-y-3 border-t pt-4">
                      <div className="space-y-1.5">
                        <Label htmlFor="candidate-reply">
                          Paste the candidate&apos;s reply from Messenger
                        </Label>
                        <Textarea
                          id="candidate-reply"
                          value={replyText}
                          onChange={(e) => setReplyText(e.target.value)}
                          placeholder="Paste what they actually replied…"
                          rows={2}
                        />
                      </div>
                      <div className="flex flex-wrap gap-2">
                        <Button onClick={addReply} disabled={!replyText.trim()}>
                          <Send /> Add reply
                        </Button>
                        <Button variant="outline" onClick={generateReply}>
                          <Sparkles /> Generate agent reply
                        </Button>
                      </div>
                      <p className="text-xs text-muted-foreground">
                        Local draft helper — when the agent is watching, live replies are
                        written automatically by the local AI. Use this only to draft a reply by hand.
                      </p>
                    </div>
                  )}
                </CardContent>
              </Card>
            )}

            <Card className="shadow-card">
              <CardHeader>
                <CardTitle className="text-base">Chat script</CardTitle>
                <CardDescription>
                  The agent follows this in every chat. Your real script has not been added yet —
                  edit this default before real outreach. Use {"{name}"}, {"{sourceKind}"} and{" "}
                  {"{sourceText}"} in the first message.
                </CardDescription>
              </CardHeader>
              <CardContent className="space-y-4">
                <div className="space-y-1.5">
                  <Label htmlFor="script-first">First message template</Label>
                  <Textarea
                    id="script-first"
                    value={draft.firstMessageTemplate}
                    onChange={(e) => setDraft({ ...draft, firstMessageTemplate: e.target.value })}
                    rows={3}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="script-intro">Self-introduction</Label>
                  <Textarea
                    id="script-intro"
                    value={draft.introduction}
                    onChange={(e) => setDraft({ ...draft, introduction: e.target.value })}
                    rows={2}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="script-tone">Tone</Label>
                  <Textarea
                    id="script-tone"
                    value={draft.tone}
                    onChange={(e) => setDraft({ ...draft, tone: e.target.value })}
                    rows={2}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="script-rules">Rules</Label>
                  <Textarea
                    id="script-rules"
                    value={draft.rules}
                    onChange={(e) => setDraft({ ...draft, rules: e.target.value })}
                    rows={4}
                  />
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="script-goal">Goal</Label>
                  <Textarea
                    id="script-goal"
                    value={draft.goal}
                    onChange={(e) => setDraft({ ...draft, goal: e.target.value })}
                    rows={2}
                  />
                </div>
                <div className="flex gap-2">
                  <Button onClick={saveScript}>Save script</Button>
                  <Button
                    variant="outline"
                    onClick={() =>
                      setDraft({
                        ...draft,
                        firstMessageTemplate: state.chatScript.firstMessageTemplate,
                        introduction: state.chatScript.introduction,
                        tone: state.chatScript.tone,
                        rules: state.chatScript.rules,
                        goal: state.chatScript.goal,
                      })
                    }
                  >
                    Discard changes
                  </Button>
                </div>
              </CardContent>
            </Card>
          </div>
        </div>
      )}
    </>
  );
}
