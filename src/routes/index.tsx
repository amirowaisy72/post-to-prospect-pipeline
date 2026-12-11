import { createFileRoute, Link } from "@tanstack/react-router";
import {
  BrainCircuit,
  CheckCircle2,
  Database,
  FileText,
  Inbox as InboxIcon,
  MessageSquare,
  MessagesSquare,
  Sparkles,
  UserSearch,
  Users,
} from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";

import { AccountStatusBadge } from "@/components/badges";
import { PageHeader } from "@/components/page-header";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { isAgentDownError } from "@/lib/agent-error";
import { dashboardStats, type DashboardStats } from "@/lib/chat-client";
import { fmtAgo } from "@/lib/format";
import { useT } from "@/lib/i18n";
import { buildFunnel } from "@/lib/dashboard-funnel";
import { isOpenLead, isStaleAccount, visibleThreads } from "@/lib/leadhunter-service";
import { useStore } from "@/lib/store";

export const Route = createFileRoute("/")({
  head: () => ({
    meta: [
      { title: "Dashboard — LeadHunter" },
      { name: "description", content: "Live numbers from sourcing to completed chats." },
      { property: "og:title", content: "Dashboard — LeadHunter" },
      { property: "og:description", content: "Live numbers from sourcing to completed chats." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: Dashboard,
});

const EVENT_ICON: Record<string, typeof Users> = {
  sourcing: Database,
  analysis: BrainCircuit,
  reply: MessageSquare,
  completed: CheckCircle2,
  leads: UserSearch,
};

const fmt = (n: number | null | undefined) => (n == null ? "—" : n.toLocaleString());

function Dashboard() {
  const { state, setActiveAccount } = useStore();
  const t = useT();
  const agentUrl = state.settings.agentUrl;
  const [stats, setStats] = useState<DashboardStats | null>(null);
  const [offline, setOffline] = useState(false);

  const load = useCallback(async () => {
    const r = await dashboardStats(agentUrl);
    if (r.ok) {
      setStats(r.value);
      setOffline(false);
    } else {
      setOffline(isAgentDownError(r.error));
    }
  }, [agentUrl]);
  useEffect(() => {
    void load();
    const timer = window.setInterval(() => void load(), 15000);
    return () => window.clearInterval(timer);
  }, [load]);

  // Leads live in the app: people you added (all) and those still waiting for a chat.
  const leadsAdded = state.leads.length;
  const s = stats;

  // Inbox counts come from the same chats the sidebar and the
  // Inbox list show — the app store, not the agent's raw row count
  // (which also held duplicates and link-less ghost rows, so the
  // Dashboard said 7 while the sidebar said 4). Same source means
  // the numbers match exactly, by construction. Stale accounts'
  // chats (Master) are hidden, never deleted.
  const inboxThreads = visibleThreads(
    state,
    state.workingAsAll
      ? state.threads
      : state.threads.filter((t) => t.accountId === state.activeAccountId),
  );
  const inboxCount = inboxThreads.length;
  const activeCount = inboxThreads.filter((t) => t.status !== "done" && t.status !== "completed").length;

  const cards = [
    { label: "Sources", value: s?.sources, icon: Database, to: "/data-sourcing" },
    { label: "Posts", value: s?.posts, icon: FileText, to: "/data-sourcing" },
    { label: "People analysed", value: s?.analysed, icon: BrainCircuit, to: "/analysis" },
    { label: "Matches found", value: s?.matches, icon: Sparkles, to: "/analysis" },
    { label: "Leads", value: leadsAdded, icon: UserSearch, to: "/leads" }, // total added — not only still-open ones, so the card never shows 0 once leads moved to the Inbox
    { label: "In Inbox", value: inboxCount, icon: InboxIcon, to: "/inbox" },
    { label: "Active chats", value: activeCount, icon: MessagesSquare, to: "/inbox" },
    { label: "Replies received", value: s?.repliesReceived, icon: MessageSquare, to: "/inbox" },
    { label: "Completed", value: s?.completed, icon: CheckCircle2, to: "/inbox" },
  ] as const;

  // One definition for cards and funnel (see lib/dashboard-funnel.ts).
  const funnel = buildFunnel({
    sourced: s?.people,
    analysed: s?.analysed,
    matched: s?.matches,
    added: leadsAdded,
    inInbox: inboxCount,
    replied: s?.replied,
    completed: s?.completed,
  });
  const top = Math.max(1, ...funnel.map((f) => f.value ?? 0));

  // Recent activity: meaningful events only, each linking to its page.
  const events = useMemo(() => {
    const own = state.activity
      .filter((a) => a.type === "analysis-finished")
      .map((a) => ({ type: "leads", text: a.message, at: a.at as string | null, to: "/leads" }));
    return [...(s?.recent ?? []), ...own]
      .sort((a, b) => (b.at ?? "").localeCompare(a.at ?? ""))
      .slice(0, 8); // only the latest 8; the rest is on the Activity page
  }, [s, state.activity]);

  const accountRows = state.accounts.filter((a) => !isStaleAccount(state, a.id)).map((a) => {
    const row = s?.perAccount.find((p) => p.accountId === a.id);
    const leads = state.leads.filter((l) => l.accountId === a.id);
    const threads = visibleThreads(state, state.threads.filter((t) => t.accountId === a.id));
    return {
      a,
      sources: row?.sources ?? 0,
      posts: row?.posts ?? 0,
      leads: leads.filter((l) => isOpenLead(state, l)).length,
      inInbox: threads.length,
      active: threads.filter((t) => t.status !== "done" && t.status !== "completed").length,
      replied: row?.replied ?? 0,
      completed: row?.completed ?? 0,
    };
  });

  return (
    <>
      <PageHeader
        title={t("Dashboard")}
        description={t("Live numbers from the local database, from sourcing to completed chats. Other pages show only the account picked at the top.")}
      />

      {offline && (
        <div className="mb-4 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {t("The agent is not running — start run-agent.bat. Numbers marked — need the agent.")}
        </div>
      )}

      <div className="grid grid-cols-2 gap-3 md:grid-cols-3 xl:grid-cols-5">
        {cards.map((k) => (
          <Link key={k.label} to={k.to} className="group">
            <Card className="h-full shadow-card transition-shadow group-hover:shadow-raised">
              <CardContent className="p-4">
                <div className="flex items-center justify-between">
                  <span className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t(k.label)}</span>
                  <k.icon className="size-4 text-muted-foreground" />
                </div>
                <div className="mt-3 text-3xl font-extrabold tabular text-foreground">{fmt(k.value)}</div>
              </CardContent>
            </Card>
          </Link>
        ))}
      </div>

      <div className="mt-6 grid gap-6 lg:grid-cols-5">
        <Card className="shadow-card lg:col-span-3">
          <CardHeader className="pb-2">
            <CardTitle className="text-base">{t("Funnel")}</CardTitle>
            <CardDescription>
              {t("Sourced → analysed → matched → added to Leads → chatting → replied → completed")}
            </CardDescription>
          </CardHeader>
          <CardContent>
            <ol className="space-y-2.5" aria-label={t("Funnel")}>
              {funnel.map((f) => {
                const pct = f.value == null ? 0 : Math.max(2, Math.round((f.value / top) * 100));
                const conv = f.value != null ? f.pct : null;
                return (
                  <li key={f.label} className="grid grid-cols-[130px_1fr_auto] items-center gap-3 text-sm">
                    <span className="font-medium text-foreground">{t(f.label)}</span>
                    <span className="h-2.5 overflow-hidden rounded-full bg-muted" title={t(f.hint)}>
                      <span className="block h-full rounded-full bg-primary" style={{ width: `${pct}%` }} />
                    </span>
                    <span className="min-w-20 text-right tabular">
                      <strong>{fmt(f.value)}</strong>
                      {conv != null && <span className="ml-1.5 text-xs text-muted-foreground">{conv}%</span>}
                    </span>
                  </li>
                );
              })}
            </ol>
          </CardContent>
        </Card>

        <Card className="shadow-card lg:col-span-2">
          <CardHeader className="pb-2">
            <CardTitle className="text-base">{t("Today")}</CardTitle>
            <CardDescription>{t("Since midnight (UTC)")}</CardDescription>
          </CardHeader>
          <CardContent className="grid grid-cols-3 gap-3">
            {[
              { label: "New people", value: s?.today.newPeople },
              { label: "Messages sent", value: s?.today.messagesSent },
              { label: "Replies received", value: s?.today.repliesReceived },
            ].map((x) => (
              <div key={x.label} className="rounded-lg border p-3">
                <div className="text-2xl font-extrabold tabular">{fmt(x.value)}</div>
                <div className="mt-1 text-xs text-muted-foreground">{t(x.label)}</div>
              </div>
            ))}
          </CardContent>
        </Card>
      </div>

      <div className="mt-6 grid gap-6 lg:grid-cols-5">
        <Card className="shadow-card lg:col-span-3">
          <CardHeader className="pb-2">
            <CardTitle className="text-base">{t("Per-account summary")}</CardTitle>
          </CardHeader>
          <CardContent className="px-0 pb-2">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-6">{t("Account")}</TableHead>
                  <TableHead className="text-right">{t("Sources")}</TableHead>
                  <TableHead className="text-right">{t("Posts")}</TableHead>
                  <TableHead className="text-right">{t("Leads")}</TableHead>
                  <TableHead className="text-right">{t("In Inbox")}</TableHead>
                  <TableHead className="text-right">{t("Active")}</TableHead>
                  <TableHead className="text-right">{t("Replied")}</TableHead>
                  <TableHead className="pr-6 text-right">{t("Completed")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {state.accounts.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={8} className="py-6 pl-6 text-sm text-muted-foreground">
                      {t("No accounts yet —")}{" "}
                      <Link to="/accounts" className="font-medium text-primary hover:underline">
                        {t("create your first account")}
                      </Link>
                      {t(", then add sources.")}
                    </TableCell>
                  </TableRow>
                ) : (
                  accountRows.map((r) => (
                    <TableRow key={r.a.id}>
                      <TableCell className="pl-6">
                        <button
                          type="button"
                          onClick={() => setActiveAccount(r.a.id)}
                          className="text-left font-semibold text-foreground hover:text-primary"
                          title={t("Switch to this account")}
                        >
                          {r.a.name}
                        </button>
                        <div className="mt-1 flex items-center gap-2">
                          <AccountStatusBadge status={r.a.status} />
                          {r.a.id === state.activeAccountId && <span className="text-xs text-primary">● {t("Active")}</span>}
                        </div>
                      </TableCell>
                      <TableCell className="text-right tabular">{fmt(s ? r.sources : null)}</TableCell>
                      <TableCell className="text-right tabular">{fmt(s ? r.posts : null)}</TableCell>
                      <TableCell className="text-right tabular">{r.leads}</TableCell>
                      <TableCell className="text-right tabular">{fmt(s ? r.inInbox : null)}</TableCell>
                      <TableCell className="text-right tabular">{fmt(s ? r.active : null)}</TableCell>
                      <TableCell className="text-right tabular">{fmt(s ? r.replied : null)}</TableCell>
                      <TableCell className="pr-6 text-right tabular font-semibold">{fmt(s ? r.completed : null)}</TableCell>
                    </TableRow>
                  ))
                )}
              </TableBody>
            </Table>
          </CardContent>
        </Card>

        <Card className="shadow-card lg:col-span-2">
          <CardHeader className="pb-2">
            <CardTitle className="text-base">{t("Recent activity")}</CardTitle>
            <CardDescription>
              <Link to="/activity" className="font-medium text-primary hover:underline">
                {t("View all")}
              </Link>
            </CardDescription>
          </CardHeader>
          <CardContent>
            {events.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t("Nothing yet — activity appears here as you work.")}</p>
            ) : (
              <ol className="relative space-y-4 border-l pl-5">
                {events.map((e, i) => {
                  const Icon = EVENT_ICON[e.type] ?? Database;
                  return (
                    <li key={`${e.type}-${e.at}-${i}`} className="relative">
                      <span className="absolute -left-[31px] grid size-5 place-items-center rounded-full border bg-card">
                        <Icon className="size-3 text-primary" />
                      </span>
                      <Link to={e.to as "/"} className="text-sm font-medium text-foreground hover:text-primary hover:underline">
                        {e.text}
                      </Link>
                      {e.at && <p className="text-xs text-muted-foreground">{fmtAgo(e.at)}</p>}
                    </li>
                  );
                })}
              </ol>
            )}
          </CardContent>
        </Card>
      </div>
    </>
  );
}
