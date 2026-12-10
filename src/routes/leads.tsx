import { createFileRoute } from "@tanstack/react-router";
import { ChatStoppedBanner } from "@/components/chat-stopped-banner";
import { ExternalLink, MessageSquarePlus, Search, Trash2 } from "lucide-react";
import { useEffect, useMemo, useState } from "react";
import { toast } from "sonner";

import { PriorityBadge } from "@/components/badges";
import { FbLink } from "@/components/fb-link";
import { ReachDialog } from "@/components/reach-dialog";
import { SheetPanel } from "@/components/sheet-panel";
import { LeadDetailSheet } from "@/components/lead-detail-sheet";
import { Badge } from "@/components/ui/badge";
import { EmptyState, PageHeader } from "@/components/page-header";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { useT } from "@/lib/i18n";
import { attentionLeads, inboxLeads, isOpenLead, leadHasChat, needsAttention, planMoveToInbox } from "@/lib/leadhunter-service";
import { useActiveAccountData, useStore } from "@/lib/store";
import type { LeadPriority } from "@/lib/types";

export const Route = createFileRoute("/leads")({
  head: () => ({
    meta: [
      { title: "Leads — LeadHunter" },
      { name: "description", content: "Review the people you added from AI analysis and start chats with them." },
      { property: "og:title", content: "Leads — LeadHunter" },
      { property: "og:description", content: "Review the people you added from AI analysis and start chats with them." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: LeadsPage,
});

function LeadsPage() {
  const { state, moveLeadsToInbox, removeLead, updateChatDefaults, dismissAudit, regenerateLeadFirstMessage, auditProgress } = useStore();
  const t = useT();
  const [defTopic, setDefTopic] = useState(state.chatDefaults?.topic ?? "");
  const [defGoal, setDefGoal] = useState(state.chatDefaults?.endGoal ?? "");
  useEffect(() => {
    setDefTopic(state.chatDefaults?.topic ?? "");
    setDefGoal(state.chatDefaults?.endGoal ?? "");
  }, [state.chatDefaults?.topic, state.chatDefaults?.endGoal]);
  const defaultsChanged =
    defTopic.trim() !== (state.chatDefaults?.topic ?? "") || defGoal.trim() !== (state.chatDefaults?.endGoal ?? "");
  const { leads: activeLeads, accountId } = useActiveAccountData();
  // Working as all: the Leads list covers every account (each row is
  // labelled with its account), not only the active one.
  const workingAsAll = !!state.workingAsAll;
  const leads = workingAsAll ? state.leads : activeLeads;
  const accountLabel = (id: string) => {
    const a = state.accounts.find((x) => x.id === id);
    return a ? `${a.name} · ${a.facebookName || a.name}` : id;
  };
  const [reach, setReach] = useState<string[] | null>(null);
  const plan = useMemo(() => planMoveToInbox(state, workingAsAll ? null : accountId), [state, accountId, workingAsAll]);
  const [priority, setPriority] = useState<"all" | LeadPriority>("all");
  const [tab, setTab] = useState<"open" | "inbox" | "attention">("open");
  const [q, setQ] = useState("");
  const [openId, setOpenId] = useState<string | null>(null);

  // Leads whose chat already started are hidden from the main list (all
  // their data is kept) and live under "In Inbox".
  const openLeads = useMemo(() => leads.filter((l) => isOpenLead(state, l)), [leads, state]);
  const inInbox = useMemo(
    () =>
      workingAsAll
        ? state.leads.filter((l) => !needsAttention(l) && leadHasChat(state, l))
        : inboxLeads(state, accountId),
    [state, accountId, workingAsAll],
  );
  const attention = useMemo(
    () =>
      workingAsAll
        ? state.leads.filter((l) => needsAttention(l))
        : attentionLeads(state, accountId),
    [state, accountId, workingAsAll],
  );
  const pool = tab === "open" ? openLeads : tab === "inbox" ? inInbox : attention;
  const rows = useMemo(() => {
    const term = q.trim().toLowerCase();
    return pool.filter(
      (l) =>
        (priority === "all" || l.priority === priority) &&
        (!term || `${l.name} ${l.reason} ${l.quotedComment}`.toLowerCase().includes(term)),
    );
  }, [pool, priority, q]);

  // Select All: move every open lead to the Inbox as "Not started" (nothing is sent),
  // then ask which way to reach them.
  const initiate = () => {
    const r = moveLeadsToInbox();
    if (r.error) {
      toast.error(r.error);
      return;
    }
    if (r.moved === 0) {
      // Never fail silently: say why nothing moved.
      toast.error(
        r.badLink > 0
          ? t("Skipped: {list}.", { list: t("{n} without a usable profile link", { n: r.badLink }) })
          : t("No chats started yet"),
      );
      return;
    }
    toast.success(t("{n} lead(s) moved to the Inbox as Not started. Nothing was sent.", { n: r.moved }));
    if (r.badLink) toast(t("Skipped: {list}.", { list: t("{n} without a usable profile link", { n: r.badLink }) }));
    setReach(r.threadIds);
  };

  const postLabel = (postId: string) => {
    const post = state.posts.find((p) => p.id === postId);
    if (!post) return { title: "—", url: null as string | null };
    const source = state.sources.find((s) => s.id === post.sourceId);
    return { title: `${post.author.name}${source ? ` · ${source.name}` : ""}`, url: post.postUrl };
  };

  return (
    <>
      <ChatStoppedBanner />
      {auditProgress && (
        <p className="mb-3 rounded-md border bg-muted/40 px-3 py-2 text-sm" role="status">
          {t("Checking your leads again with the local AI: {done} / {total}", { done: auditProgress.done, total: auditProgress.total })}
        </p>
      )}
      <PageHeader
        title={t("Leads")}
        description={t(
          "People you added from AI Analysis. Once a chat starts, the person moves to the Inbox. Each person appears only once across all accounts.",
        )}
        actions={
          <Button onClick={() => initiate()} disabled={openLeads.length === 0 && plan.eligible.length === 0}>
            <MessageSquarePlus /> {t("Select All To Initiate Chat")}
            {plan.eligible.length > 0 ? ` (${plan.eligible.length})` : ""}
          </Button>
        }
      />

      <Card className="mb-4 shadow-card">
        <CardHeader className="pb-3">
          <CardTitle className="text-base">{t("Chat settings")}</CardTitle>
          <CardDescription>
            {t(
              "Optional. Write your full chatting script here (introduction, tone, steps, rules). The AI follows it in the first message and in every reply of every NEW chat. A lead's own instructions (in its detail) win over this. Chats already in the Inbox are not changed. Safety rules (no money or passwords, no guaranteed returns, never pretending to be human, stop when the person says no) always apply and cannot be changed here.",
            )}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-3">
          <div className="grid gap-3 lg:grid-cols-[2fr_1fr]">
            <div className="space-y-1.5">
              <Label htmlFor="default-topic">{t("What to talk about")}</Label>
              <Textarea
                id="default-topic"
                rows={9}
                maxLength={1500}
                value={defTopic}
                onChange={(e) => setDefTopic(e.target.value)}
                placeholder={t(
                  "e.g.\nIntro: I'm Sam, I help creators grow on YouTube.\nTone: warm, short messages, no emojis.\nStep 1: ask what kind of videos they make.\nStep 2: share the free starter guide.\nStep 3: invite them to my WhatsApp group.\nRule: never talk about prices.",
                )}
              />
              <p className="text-right text-xs text-muted-foreground">{defTopic.length}/1500</p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="default-goal">{t("End goal")}</Label>
              <Textarea
                id="default-goal"
                rows={5}
                value={defGoal}
                onChange={(e) => setDefGoal(e.target.value)}
                placeholder={t("e.g. The person joins my WhatsApp group")}
              />
            </div>
          </div>
          <Button
            size="sm"
            disabled={!defaultsChanged}
            onClick={() => {
              updateChatDefaults({ topic: defTopic, endGoal: defGoal });
              toast.success(t("Chat settings saved — they apply to new chats from now on"));
            }}
          >
            {t("Save chat settings")}
          </Button>
        </CardContent>
      </Card>

      <SheetPanel />

      <Card className="shadow-card">
        <CardContent className="p-0">
          <div className="flex flex-col gap-2 border-b p-4 md:flex-row md:items-center">
            <Tabs value={tab} onValueChange={(v) => setTab(v as typeof tab)}>
              <TabsList>
                <TabsTrigger value="open">
                  {t("Leads")} ({openLeads.length})
                </TabsTrigger>
                <TabsTrigger value="inbox">
                  {t("In Inbox")} ({inInbox.length})
                </TabsTrigger>
                <TabsTrigger value="attention">
                  {t("Needs attention")} ({attention.length})
                </TabsTrigger>
              </TabsList>
            </Tabs>
            <div className="relative flex-1">
              <Search className="absolute left-2.5 top-1/2 size-4 -translate-y-1/2 text-muted-foreground" />
              <Input
                value={q}
                onChange={(e) => setQ(e.target.value)}
                placeholder={t("Search name, reason or comment…")}
                className="pl-8"
                aria-label={t("Search leads")}
              />
            </div>
            <Select value={priority} onValueChange={(v) => setPriority(v as typeof priority)}>
              <SelectTrigger className="md:w-[190px]" aria-label={t("Filter by priority")}>
                <SelectValue />
              </SelectTrigger>
              <SelectContent>
                <SelectItem value="all">{t("All priorities")}</SelectItem>
                <SelectItem value="rich-beginner">Rich Beginner</SelectItem>
                <SelectItem value="rich-experienced">Rich Experienced</SelectItem>
                <SelectItem value="other">{t("Other")}</SelectItem>
              </SelectContent>
            </Select>
          </div>

          {rows.length === 0 ? (
            <div className="p-6">
              <EmptyState
                title={
                  pool.length
                    ? t("No leads match these filters")
                    : tab === "inbox"
                      ? t("No chats started yet")
                      : t("No leads yet for this account")
                }
              >
                {pool.length
                  ? t("Try clearing the search or filters.")
                  : tab === "inbox"
                    ? t("Leads you start a chat with move here and into the Inbox.")
                    : t("Run an AI Analysis on collected posts to find leads.")}
              </EmptyState>
            </div>
          ) : (
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-6">{t("Name")}</TableHead>
                  <TableHead>{t("Priority")}</TableHead>
                  <TableHead>{t("Reason")}</TableHead>
                  <TableHead>{t("Source post")}</TableHead>
                  <TableHead>{t("Chat")}</TableHead>
                  <TableHead className="pr-6 text-right">{t("Actions")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {rows.map((l) => {
                  const post = l.sourcePostUrl
                    ? { title: l.sourcePostTitle || t("Post"), url: l.sourcePostUrl }
                    : postLabel(l.sourcePostId);
                  const inbox = tab === "inbox";
                  return (
                    <TableRow key={l.id} className="cursor-pointer" onClick={() => setOpenId(l.id)}>
                      <TableCell className="pl-6">
                        <a
                          href={l.profileUrl}
                          target="_blank"
                          rel="noreferrer"
                          onClick={(e) => e.stopPropagation()}
                          className="inline-flex items-center gap-1 font-semibold text-foreground hover:text-primary"
                        >
                          {l.name} <ExternalLink className="size-3" />
                        </a>
                        {workingAsAll && (
                          <p className="mt-0.5 text-xs text-muted-foreground">
                            {accountLabel(l.accountId)}
                          </p>
                        )}
                      </TableCell>
                      <TableCell>
                        <PriorityBadge priority={l.priority} />
                      </TableCell>
                      <TableCell className="max-w-xs">
                        <p className="line-clamp-2 text-sm text-muted-foreground">{l.reason}</p>
                        {tab === "attention" && (
                          <p className="mt-1 text-xs text-destructive">
                            {l.audit ? `${t("Wrong lead (auto-audit)")} — ${l.audit.reason}` : (l.noMessageReason ?? "")}
                          </p>
                        )}
                      </TableCell>
                      <TableCell className="max-w-[200px] text-sm">
                        {post.url ? (
                          <a
                            href={post.url}
                            target="_blank"
                            rel="noreferrer"
                            onClick={(e) => e.stopPropagation()}
                            className="line-clamp-2 hover:text-primary"
                          >
                            {post.title}
                          </a>
                        ) : (
                          post.title
                        )}
                        <FbLink url={l.commentUrl} fallbackUrl={post.url} label={t("Open the comment")} />
                      </TableCell>
                      <TableCell>
                        {l.audit ? (
                          <Badge variant="danger">{t("Wrong lead")}</Badge>
                        ) : l.firstMessageState === "none" ? (
                          <Badge variant="warning">{t("No first message")}</Badge>
                        ) : inbox ? (
                          <Badge variant="info">{t("In Inbox")}</Badge>
                        ) : l.firstMessageState === "pending" ? (
                          <span className="text-xs text-muted-foreground">{t("Writing message…")}</span>
                        ) : (
                          <span className="text-xs text-muted-foreground">{t("Not started")}</span>
                        )}
                      </TableCell>
                      <TableCell className="pr-6" onClick={(e) => e.stopPropagation()}>
                        <div className="flex justify-end gap-1.5">
                          {tab === "attention" && (
                            <Button
                              size="sm"
                              variant="outline"
                              onClick={() => {
                                if (l.audit) void dismissAudit(l.profileUrl);
                                else regenerateLeadFirstMessage(l.id);
                              }}
                            >
                              {l.audit ? t("This is a good lead") : t("Try again")}
                            </Button>
                          )}
                          <Button
                            size="sm"
                            variant="ghost"
                            disabled={inbox}
                            title={
                              inbox
                                ? t("A chat already started — manage it in the Inbox")
                                : t("Remove this lead from the list")
                            }
                            onClick={() => {
                              if (removeLead(l.id)) toast.success(t("{name} removed from Leads", { name: l.name }));
                            }}
                            aria-label={`${t("Remove")} ${l.name}`}
                          >
                            <Trash2 /> <span className="hidden xl:inline">{t("Remove")}</span>
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                  );
                })}
              </TableBody>
            </Table>
          )}
        </CardContent>
      </Card>
      <p className="mt-2 text-xs text-muted-foreground">{t("Click a row to see the full reason and quoted comment.")}</p>

      <LeadDetailSheet leadId={openId} onClose={() => setOpenId(null)} />
      <ReachDialog open={reach !== null} threadIds={reach ?? []} onClose={() => setReach(null)} />
    </>
  );
}
