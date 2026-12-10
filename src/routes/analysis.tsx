import { Link, Outlet, createFileRoute, useChildMatches, useNavigate } from "@tanstack/react-router";
import { ChevronLeft, ChevronRight, Info, Loader2, Plus } from "lucide-react";
import { useCallback, useEffect, useState } from "react";
import { toast } from "sonner";

import { AiChat } from "@/components/ai-chat";
import { groupRuns, RunStatusBadge } from "@/components/analysis-bits";
import { SourceAnalysisSheet } from "@/components/source-analysis-sheet";
import { EmptyState, PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import {
  getTraining,
  isRunLive,
  listAnalyses,
  uncheckedCounts,
  startAnalysis,
  type AnalysisSummary,
  type Training,
} from "@/lib/analysis-client";
import { isAgentDownError } from "@/lib/agent-error";
import { fmtDate } from "@/lib/format";
import { accountName } from "@/lib/leadhunter-service";
import { listAgentSources, type AgentSource } from "@/lib/sourcing-client";
import { centralStart } from "@/lib/chat-client";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

const PAGE_SIZE = 10;

export const Route = createFileRoute("/analysis")({
  head: () => ({
    meta: [
      { title: "AI Analysis — LeadHunter" },
      { name: "description", content: "Describe the people you want and let AI find them in your collected posts, comments and replies." },
      { property: "og:title", content: "AI Analysis — LeadHunter" },
      { property: "og:description", content: "Describe the people you want and let AI find them in your collected posts, comments and replies." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: AnalysisLayout,
});


function AnalysisLayout() {
  const childMatches = useChildMatches();
  // One query opens on its own page and replaces this one.
  if (childMatches.length > 0) return <Outlet />;
  return <AnalysisHome />;
}

function AnalysisHome() {
  const { state } = useStore();
  const navigate = useNavigate();
  const accountId = state.activeAccountId;
  const agentUrl = state.settings.agentUrl;
  const account = state.accounts.find((a) => a.id === accountId);
  const workingAsAll = !!state.workingAsAll;
  // Working as all: this page covers EVERY active account in one combined
  // list - never just the last selected account, and with no per-account
  // section headings. Ownership is still kept internally per item.
  const scopeAccounts = workingAsAll
    ? state.accounts.filter((a) => a.status === "active")
    : state.accounts.filter((a) => a.id === accountId);
  const scopeIds = scopeAccounts.map((a) => a.id);
  const scopeKey = scopeIds.join(",");
  const accountBlocked = workingAsAll ? scopeAccounts.length === 0 : account?.status !== "active";
  const provider = state.settings.provider;
  const model = state.settings.model;
  const geminiKey = state.settings.geminiApiKey;
  const ollamaUrl = state.settings.ollamaUrl;
  const modelOk = !!model.trim() && (provider !== "gemini" || !!geminiKey.trim());

  const [sourcesByAccount, setSourcesByAccount] = useState<Record<string, AgentSource[]>>({});
  const [selectedByAccount, setSelectedByAccount] = useState<Record<string, string[]>>({});
  const [criteria, setCriteria] = useState("");
  const [quantity, setQuantity] = useState(state.settings.leadRules.defaultLeadsCount || 20);
  // Optional: stop (and complete) once this many matches exist - set before the run starts.
  const [stopAtText, setStopAtText] = useState("");
  const [recheck, setRecheck] = useState(false);
  const [offline, setOffline] = useState(false);
  const [loaded, setLoaded] = useState(false);
  const [runsByAccount, setRunsByAccount] = useState<Record<string, AnalysisSummary[]>>({});
  const [starting, setStarting] = useState(false);
  const [checkingTraining, setCheckingTraining] = useState(false);
  const [foundTraining, setFoundTraining] = useState<Training | null>(null);
  const [showTrainingPanel, setShowTrainingPanel] = useState(false);
  const [trainingMode, setTrainingMode] = useState(false);
  const [trainingCriteria, setTrainingCriteria] = useState("");
  const [page, setPage] = useState(0);
  const [countsByAccount, setCountsByAccount] = useState<Record<string, Record<string, { people: number; unchecked: number }>>>({});
  const [panelFor, setPanelFor] = useState<{ id: string; name: string } | null>(null);

  const leadUrls = state.leads.map((l) => l.profileUrl);
  const sources = scopeIds.flatMap((id) => sourcesByAccount[id] ?? []);
  const selected = selectedByAccount[accountId] ?? [];
  const selectedTotal = scopeIds.reduce((n, id) => n + (selectedByAccount[id]?.length ?? 0), 0);
  const runs = scopeIds.flatMap((id) => runsByAccount[id] ?? []);
  const liveRun = runs.find((r) => isRunLive(r)) ?? null;
  const sourceNameFor = (ownerId: string) => (id: string) =>
    (sourcesByAccount[ownerId] ?? []).find((s) => s.id === id)?.name ?? "(deleted source)";

  const loadRuns = useCallback(async () => {
    const ids = scopeKey ? scopeKey.split(",") : [];
    const results = await Promise.all(ids.map(async (id) => [id, await listAnalyses(agentUrl, id)] as const));
    const ok = results.filter(([, r]) => r.ok);
    if (ok.length > 0) {
      setRunsByAccount(Object.fromEntries(ok.map(([id, r]) => [id, r.ok ? r.value.runs : []])));
      setOffline(false);
    } else if (results[0]) setOffline(isAgentDownError(results[0][1].ok ? "" : results[0][1].error));
  }, [agentUrl, scopeKey]);

  useEffect(() => {
    let off = false;
    setSelectedByAccount({});
    setLoaded(false);
    void (async () => {
      const ids = scopeKey ? scopeKey.split(",") : [];
      const [rows] = await Promise.all([
        Promise.all(ids.map(async (id) => [id, await listAgentSources(agentUrl, id)] as const)),
        loadRuns(),
      ]);
      if (off) return;
      setOffline(rows.length > 0 && rows.every(([, r]) => !r.ok && isAgentDownError(r.error)));
      const byAccount: Record<string, AgentSource[]> = {};
      const selectedMap: Record<string, string[]> = {};
      for (const [id, r] of rows) {
        if (!r.ok) continue;
        const withPosts = r.value.sources.filter((x) => x.postCount > 0 || (x.peopleCount ?? 0) > 0);
        byAccount[id] = withPosts;
        selectedMap[id] = withPosts.map((x) => x.id);
      }
      setSourcesByAccount(byAccount);
      setSelectedByAccount(selectedMap);
      setLoaded(true);
    })();
    return () => {
      off = true;
    };
  }, [agentUrl, scopeKey, loadRuns]);

  useEffect(() => {
    let off = false;
    const ids = scopeKey ? scopeKey.split(",") : [];
    void Promise.all(ids.map(async (id) => [id, await uncheckedCounts(agentUrl, id)] as const)).then((rows) => {
      if (off) return;
      setCountsByAccount(Object.fromEntries(rows.filter(([, u]) => u.ok).map(([id, u]) => [id, u.ok ? u.value.sources : {}])));
    });
    return () => {
      off = true;
    };
  }, [agentUrl, scopeKey, runs.length, liveRun?.id]);

  useEffect(() => {
    const t = window.setInterval(() => void loadRuns(), liveRun ? 2500 : 8000);
    return () => window.clearInterval(t);
  }, [loadRuns, liveRun]);

  const settings = { provider, model: model.trim(), geminiKey, ollamaUrl, excludeUrls: leadUrls, verifyModel: state.settings.verifyModel ?? "" };

  const doStart = async (training?: Training, rescan = false) => {
    if (liveRun || starting) return;
    setStarting(true);
    if (workingAsAll) {
      // One common query on every account's own selected data, all at once.
      const r = await centralStart(agentUrl, "hunting", {
        ...settings,
        accountIds: scopeIds,
        criteria: criteria.trim(),
        quantity: Math.max(1, Math.floor(quantity) || 20),
        ...(Math.floor(Number(stopAtText)) >= 1 ? { stopAt: Math.floor(Number(stopAtText)) } : {}),
        rescan: rescan || recheck,
        sourceIdsByAccount: Object.fromEntries(scopeIds.map((id) => [id, selectedByAccount[id] ?? []])),
        mode: "once", natural: false, continuous: false, rounds: 1,
        intervalSeconds: 3600, paceSeconds: 2, staggerSeconds: 2, dailyCap: 0,
      });
      setStarting(false);
      if (!r.ok) { toast.error(r.error); return; }
      void navigate({ to: "/all-accounts" });
      return;
    }
    const r = await startAnalysis(agentUrl, {
      ...settings,
      accountId,
      sourceIds: selected,
      criteria: criteria.trim(),
      quantity: Math.max(1, Math.floor(quantity) || 20),
      ...(Math.floor(Number(stopAtText)) >= 1 ? { stopAt: Math.floor(Number(stopAtText)) } : {}),
      rescan: rescan || recheck,
      ...(training ? { training } : {}),
    });
    setStarting(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    void navigate({ to: "/analysis/$runId", params: { runId: r.value.id } });
  };

  /** Start click: check for saved training first, then train, then start. */
  const handleStartClick = async () => {
    if (liveRun || starting || checkingTraining || trainingMode) return;
    if (workingAsAll) { void doStart(undefined, false); return; }
    const crit = criteria.trim();
    setTrainingCriteria(crit);
    setCheckingTraining(true);
    const r = await getTraining(agentUrl, accountId, crit);
    setCheckingTraining(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    if (r.value.found) {
      setFoundTraining({ rules: r.value.rules ?? [], categories: r.value.categories ?? [] });
      setShowTrainingPanel(true);
    } else {
      setFoundTraining(null);
      setShowTrainingPanel(false);
      setTrainingMode(true);
    }
  };

  const start = handleStartClick;

  const canStart =
    !liveRun && !starting && !checkingTraining && !trainingMode && !accountBlocked && !offline && modelOk && selectedTotal > 0 && criteria.trim().length >= 5;

  const guide = (() => {
    if (offline) return { tone: "bad", text: "The agent is not running. Start run-agent.bat, then refresh the page." };
    if (loaded && sources.length === 0)
      return { tone: "info", text: "First scrape posts from a group/page on the Data Sourcing page. Then come back here." };
    if (liveRun) return { tone: "info", text: "An analysis is running. Click it in the list below to see its progress." };
    if (!modelOk) return { tone: "bad", text: "No AI model is set. Pick a model in Configurations, Test it, and Save." };
    if (selectedTotal === 0) return { tone: "info", text: "Step 1: on the left, pick the groups/pages whose data you want to check." };
    if (criteria.trim().length < 5) return { tone: "info", text: "Step 2: on the right, write who you are looking for (in your own words)." };
    return { tone: "ok", text: "Everything is ready. Click Start below. A new query checks people again for this account; tick Recheck below to re-evaluate people already checked for this same query." };
  })();
  const guideClass =
    guide.tone === "bad"
      ? "border-destructive/40 bg-destructive/5 text-destructive"
      : guide.tone === "warn"
        ? "border-amber-500/40 bg-amber-500/10 text-foreground"
        : guide.tone === "ok"
          ? "border-primary/30 bg-accent/60 text-accent-foreground"
          : "bg-muted/50 text-foreground";

  const groups = scopeAccounts.flatMap((a) =>
    groupRuns(runsByAccount[a.id] ?? []).map((g) => ({ ...g, accountId: a.id })),
  );
  const gPages = Math.max(1, Math.ceil(groups.length / PAGE_SIZE));
  const gPage = Math.min(page, gPages - 1);
  const toggle = (ownerId: string, id: string) =>
    setSelectedByAccount((prev) => {
      const cur = prev[ownerId] ?? [];
      return { ...prev, [ownerId]: cur.includes(id) ? cur.filter((x) => x !== id) : [...cur, id] };
    });
  return (
    <>
      <PageHeader
        title={tr("AI Analysis")}
        description={tr("Pick data, write who you're looking for, and the AI will read every post, comment, and reply to find them.")}
      />

      <div className={`mb-6 flex items-start gap-2 rounded-lg border p-3 text-sm ${guideClass}`}>
        <Info className="mt-0.5 size-4 shrink-0" />
        <p>{guide.text}</p>
      </div>

      <div className="grid gap-6 lg:grid-cols-3">
        <Card className="shadow-card lg:col-span-2">
          <CardHeader className="flex flex-row items-start justify-between space-y-0">
            <div>
              <CardTitle className="text-base">{tr("1. Which data?")}</CardTitle>
              <CardDescription>
                {sources.length} {tr("group/page with collected data ·")} {workingAsAll ? tr("Working as all") : accountName(state, accountId)}
              </CardDescription>
            </div>
            {sources.length > 0 && (
              <Button variant="ghost" size="sm" onClick={() => setSelectedByAccount(selectedTotal === sources.length ? {} : Object.fromEntries(scopeIds.map((id) => [id, (sourcesByAccount[id] ?? []).map((x) => x.id)])))} disabled={trainingMode}>
                {selectedTotal === sources.length ? "Deselect all" : "Select all"}
              </Button>
            )}
          </CardHeader>
          <CardContent className="space-y-2">
            {sources.length === 0 && loaded ? (
              <EmptyState title={tr("No scraped posts yet")}>
                <Link to="/data-sourcing" className="font-semibold text-primary">{tr("Data Sourcing")}</Link> {tr("page — scrape posts there.")}
              </EmptyState>
            ) : (
              scopeAccounts.flatMap((owner) =>
                (sourcesByAccount[owner.id] ?? []).map((s) => {
                    const on = (selectedByAccount[owner.id] ?? []).includes(s.id);
                    const counts = countsByAccount[owner.id] ?? {};
                    return (
                      <label key={`${owner.id}:${s.id}`} className={`flex cursor-pointer items-center gap-3 rounded-lg border p-3 transition-colors ${on ? "border-primary bg-accent/60" : "hover:bg-muted/50"}`}>
                        <Checkbox checked={on} onCheckedChange={() => toggle(owner.id, s.id)} disabled={trainingMode} />
                        <div className="min-w-0 flex-1">
                          <p className="truncate text-sm font-semibold text-foreground">{s.name}</p>
                          <p className="text-xs text-muted-foreground tabular">{s.postCount} {tr("posts scraped")}{(s.peopleCount ?? 0) > 0 ? ` · ${s.peopleCount} ${tr("people read")}` : ""}</p>
                          {counts[s.id] && (
                            <div className="mt-1.5 flex flex-wrap gap-1.5">
                              <Badge variant="outline" className="tabular">{counts[s.id]?.people ?? 0} {tr("unique people")}</Badge>
                              <Badge variant="success" className="tabular">{(counts[s.id]?.people ?? 0) - (counts[s.id]?.unchecked ?? 0)} {tr("checked")}</Badge>
                              <Badge variant="warning" className="tabular">{counts[s.id]?.unchecked ?? 0} {tr("new (no analysis yet)")}</Badge>
                            </div>
                          )}
                        </div>
                        <Button type="button" size="sm" variant="outline" onClick={(e) => { e.preventDefault(); e.stopPropagation(); setPanelFor({ id: s.id, name: s.name }); }}>
                          {tr("Detail")}
                        </Button>
                      </label>
                    );
                }),
              )
            )}
          </CardContent>
        </Card>

        <Card className="h-fit shadow-card">
          <CardHeader>
            <CardTitle className="text-base">{tr("2. What are you looking for?")}</CardTitle>
            <CardDescription>{tr("In your own words, e.g. “People looking for software to create YouTube videos”.")}</CardDescription>
          </CardHeader>
          <CardContent className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="criteria">{tr("Who are you looking for?")}</Label>
              <Textarea id="criteria" rows={5} value={criteria} disabled={trainingMode} onChange={(e) => { setCriteria(e.target.value); setShowTrainingPanel(false); setFoundTraining(null); }} placeholder={tr("e.g. People who need a software or tool to create YouTube videos faster and may pay for it.")} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="qty">{tr("How many people?")}</Label>
              <Input id="qty" type="number" min={1} max={500} value={quantity} onChange={(e) => setQuantity(Number(e.target.value))} className="tabular" />
              <p className="text-xs text-muted-foreground">{tr("All data is checked; the best of these go to Leads.")}</p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="stop-at">{tr("Stop after how many matches? (optional)")}</Label>
              <Input id="stop-at" type="number" min={1} value={stopAtText} onChange={(e) => setStopAtText(e.target.value)} placeholder={tr("empty = all data")} className="tabular" />
              <p className="text-xs text-muted-foreground">{tr("Once this many matches are found, the analysis stops and completes on its own.")}</p>
            </div>
            <label className="flex cursor-pointer items-start gap-3 rounded-lg border bg-muted/40 p-3 text-sm">
              <Checkbox checked={recheck} onCheckedChange={(v) => setRecheck(v === true)} disabled={trainingMode} />
              <span>
                <span className="block font-semibold text-foreground">{tr("Recheck people already checked for this query")}</span>
                <span className="mt-0.5 block text-xs text-muted-foreground">
                  {tr("Use this when a run says everyone was already checked and 0 were checked by AI.")}
                </span>
              </span>
            </label>
            <div className="rounded-lg border bg-muted/40 p-3 text-sm">
              <p className="text-xs text-muted-foreground">{tr("AI model (from Configurations)")}</p>
              <p className="mt-0.5 font-semibold text-foreground">
                {provider === "ollama" ? "Ollama" : "Gemini"} · <span className="font-mono">{model || "—"}</span>
              </p>
              <Link to="/configurations" className="mt-1 inline-block text-xs font-semibold text-primary">
                {tr("To change or test the model, open Configurations →")}
              </Link>
              {provider === "gemini" && !geminiKey.trim() && <p className="mt-1 text-xs text-destructive">{tr("The Gemini key is not saved in Configurations.")}</p>}
            </div>
            {showTrainingPanel && foundTraining && (
              <div className="space-y-2 rounded-lg border border-primary/30 bg-accent/60 p-3 text-sm">
                <p className="font-semibold text-foreground">
                  {tr("Training found for this query —")} {foundTraining.rules.length} {tr("rule")}{foundTraining.rules.length === 1 ? "" : "s"}
                  {tr(", categories:")} {foundTraining.categories.length > 0 ? foundTraining.categories.join(", ") : "none"}
                </p>
                <div className="flex flex-wrap gap-2">
                  <Button size="sm" onClick={() => void doStart(foundTraining, false)} disabled={starting}>
                    {tr("Use training")}
                  </Button>
                  <Button
                    size="sm"
                    variant="outline"
                    onClick={() => {
                      setShowTrainingPanel(false);
                      setTrainingCriteria(criteria.trim());
                      setTrainingMode(true);
                    }}
                  >
                    {tr("Retrain")}
                  </Button>
                  <Button size="sm" variant="ghost" onClick={() => void doStart(undefined, false)} disabled={starting}>
                    {tr("Run without training")}
                  </Button>
                </div>
              </div>
            )}
            <Button className="w-full" size="lg" onClick={() => void start()} disabled={!canStart}>
              {starting || checkingTraining ? <Loader2 className="animate-spin" /> : <Plus />}
              {checkingTraining ? "Checking training…" : workingAsAll ? tr("Start a new analysis for all accounts") : "Start a new analysis"}
            </Button>
            {trainingMode && <p className="text-xs text-muted-foreground">{tr("Answer the questions in the chat below — the analysis starts once you save the training (or skip it).")}</p>}
            {liveRun && <p className="text-xs text-muted-foreground">{tr("Only one analysis can run at a time. Stop the running one first.")}</p>}
            {accountBlocked && (
              <p className="rounded-lg border border-primary/25 bg-accent/60 p-3 text-xs text-accent-foreground">
                {tr("This account is")} {account?.status ?? "not active"}{tr(". Activate it on the Accounts page.")}
              </p>
            )}
          </CardContent>
        </Card>
      </div>

      <div className="mt-10">
        <h2 className="text-lg font-bold text-foreground">{tr("My analyses (")}{workingAsAll ? Math.min(groups.length, 1) : groups.length})</h2>
        <p className="mb-3 text-sm text-muted-foreground">{workingAsAll ? tr("One combined record for all accounts. Click it to open every match together.") : tr("One card per query. Click it to open its full record.")}</p>
        {loaded && groups.length === 0 ? (
          <EmptyState title={tr("No analyses yet")}>{tr("Start your first query above.")}</EmptyState>
        ) : workingAsAll ? (
          <div className="space-y-3">
            {(() => {
              const totalMatches = groups.reduce((n, g) => n + g.best, 0);
              const totalRejected = groups.reduce((n, g) => n + (g.runs[0]?.rejectedCount ?? 0), 0);
              const newest = groups.flatMap((g) => g.runs).sort((a, b) => b.createdAt.localeCompare(a.createdAt))[0];
              const liveGroup = groups.find((g) => g.live);
              const criteria = [...new Set(groups.map((g) => g.criteria))].join(" · ");
              return (
                <Link to="/analysis/$runId" params={{ runId: "combined" }} search={{ account: "all" }} className="block">
                  <Card className="shadow-card transition-colors hover:bg-muted/40">
                    <CardContent className="flex flex-wrap items-center gap-3 p-4">
                      <div className="min-w-0 flex-1">
                        <p className="line-clamp-2 text-sm font-semibold text-foreground">{criteria}</p>
                        <p className="mt-0.5 text-xs text-muted-foreground">
                          {groups.length} {tr("analyses combined")} · {scopeAccounts.length} {tr("accounts")}{newest ? ` · ${fmtDate(newest.createdAt)}` : ""}
                        </p>
                      </div>
                      <Badge variant="outline" className="tabular">
                        {totalMatches} {tr("matches")} · {totalRejected} {tr("rejected by the checks")}
                      </Badge>
                      {(liveGroup?.runs[0] ?? newest) && <RunStatusBadge run={(liveGroup?.runs[0] ?? newest)!} />}
                      <ChevronRight className="size-4 text-muted-foreground" />
                    </CardContent>
                  </Card>
                </Link>
              );
            })()}
          </div>
        ) : (
          <div className="space-y-3">
            {groups.slice(gPage * PAGE_SIZE, gPage * PAGE_SIZE + PAGE_SIZE).map((g) => {
                    const newest = g.runs[0];
                    return (
                      <Link key={`${g.accountId}:${g.key}`} to="/analysis/$runId" params={{ runId: g.id }} search={{ account: g.accountId }} className="block">
                        <Card className="shadow-card transition-colors hover:bg-muted/40">
                          <CardContent className="flex flex-wrap items-center gap-3 p-4">
                            <div className="min-w-0 flex-1">
                              <p className="line-clamp-2 text-sm font-semibold text-foreground">{g.criteria}</p>
                              <p className="mt-0.5 text-xs text-muted-foreground">
                                {g.sourceIds.map(sourceNameFor(g.accountId)).join(", ")} · {newest ? fmtDate(newest.createdAt) : ""}
                              </p>
                              {g.live && newest && <p className="mt-1 text-xs text-muted-foreground">{newest.progress.message}</p>}
                            </div>
                            <Badge variant="outline" className="tabular">
                              {g.best} {tr("matches")}
                              {newest ? ` · ${newest.rejectedCount ?? 0} ${tr("rejected by the checks")}` : ""}
                            </Badge>
                            {newest && <RunStatusBadge run={newest} />}
                            <ChevronRight className="size-4 text-muted-foreground" />
                          </CardContent>
                        </Card>
                      </Link>
                    );
            })}
          </div>
        )}
        {!workingAsAll && groups.length > PAGE_SIZE && (
          <div className="mt-4 flex items-center justify-between text-sm text-muted-foreground">
            <span>{tr("Page")} {gPage + 1} / {gPages}</span>
            <div className="flex gap-2">
              <Button size="sm" variant="outline" onClick={() => setPage(gPage - 1)} disabled={gPage === 0}>
                <ChevronLeft /> {tr("Previous")}
              </Button>
              <Button size="sm" variant="outline" onClick={() => setPage(gPage + 1)} disabled={gPage >= gPages - 1}>
                {tr("Next")} <ChevronRight />
              </Button>
            </div>
          </div>
        )}
      </div>

      <SourceAnalysisSheet agentUrl={agentUrl} source={panelFor} onClose={() => setPanelFor(null)} />
      {trainingMode && (
        <AiChat
          key={`train-${accountId}`}
          trainingMode={{
            criteria: trainingCriteria,
            sourceIds: selected,
            onTrainingSaved: (t) => {
              setTrainingMode(false);
              void doStart(t, true);
            },
            onSkip: () => {
              setTrainingMode(false);
              void doStart(undefined, false);
            },
          }}
        />
      )}
    </>
  );
}