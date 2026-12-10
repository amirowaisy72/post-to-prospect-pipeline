import { FbLink } from "@/components/fb-link";
import { Link, createFileRoute, useNavigate } from "@tanstack/react-router";
import { CheckCircle2, ChevronLeft, ExternalLink, Play, Plus, Sparkles, Square, ThumbsDown, ThumbsUp, Trash2 } from "lucide-react";
import { useCallback, useEffect, useMemo, useState } from "react";
import { toast } from "sonner";

import { canResume, critKeyOf, RunStatusBadge, toLead } from "@/components/analysis-bits";
import { EmptyState, PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Progress } from "@/components/ui/progress";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import {
  deleteAnalysis,
  getAnalysis,
  getFeedback,
  isRunLive,
  listAnalyses,
  resumeAnalysis,
  setFeedback,
  shrinkAnalysis,
  stopAnalysis,
  type AnalysisMatch,
  type AnalysisRun,
  type AnalysisSummary,
} from "@/lib/analysis-client";
import { fmtDate } from "@/lib/format";
import { sameUrl } from "@/lib/leadhunter-service";
import { listAgentSources, type AgentSource } from "@/lib/sourcing-client";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

const RAW_PROFILE_TEXT = /Edit cover photo|People You May Know|Share a thought\.\.\.|Followed by [\d.]+K|\d+ followers|\d+ following|Personal details/i;
// Member-scan matches: the evidence is the scan reason itself. Any saved
// quote/reference is scraped profile-page text, never what they wrote.
const cleanEvidence = (text: string | undefined, reason: string, role?: string) =>
  role === "member" || (text && RAW_PROFILE_TEXT.test(text)) ? reason : text;

export const Route = createFileRoute("/analysis/$runId")({
  // Working as all links here with ?account=<id> so each account's own
  // matches list opens even when another account is the active one.
  validateSearch: (search: Record<string, unknown>): { account?: string | undefined } => ({
    account: typeof search["account"] === "string" ? search["account"] : undefined,
  }),
  head: () => ({
    meta: [
      { title: "Analysis — LeadHunter" },
      { name: "description", content: "One AI analysis query: its runs, progress and the people it found." },
      { property: "og:title", content: "Analysis — LeadHunter" },
    ],
  }),
  component: AnalysisQueryPage,
});

const PAGE_SIZE = 20;

function AnalysisQueryPage() {
  const { runId } = Route.useParams();
  const { account: accountParam } = Route.useSearch();
  const { state, saveLeads } = useStore();
  const navigate = useNavigate();
  const agentUrl = state.settings.agentUrl;
  // Working as all opens ONE combined record aggregating every active
  // account's analyses, matches and results together.
  const combined = runId === "combined";
  const scopeIds = combined
    ? state.accounts.filter((a) => a.status === "active").map((a) => a.id)
    : [];
  const scopeKey = scopeIds.join(",");
  const accountId =
    accountParam && state.accounts.some((a) => a.id === accountParam)
      ? accountParam
      : state.activeAccountId;
  const provider = state.settings.provider;
  const model = state.settings.model;
  const geminiKey = state.settings.geminiApiKey;
  const modelOk = !!model.trim() && (provider !== "gemini" || !!geminiKey.trim());

  const [all, setAll] = useState<AnalysisSummary[] | null>(null);
  const [full, setFull] = useState<Record<string, AnalysisRun>>({});
  const [sources, setSources] = useState<AgentSource[]>([]);
  const [sort, setSort] = useState<"best" | "recent" | "new">("best");
  const [onlyNew, setOnlyNew] = useState(false);
  const [page, setPage] = useState(0);
  const [shrinkTo, setShrinkTo] = useState("");
  const [stopAt, setStopAt] = useState("");
  // The limit you just typed shows at once (the agent's own progress catches up a moment later).
  const [pendingLimit, setPendingLimit] = useState<{ runId: string; n: number } | null>(null);
  const [labels, setLabels] = useState<Record<string, "yes" | "no">>({});
  const [attention, setAttention] = useState(false);
  // Matches are selected by default; only unchecked people are stored.
  const [deselected, setDeselected] = useState<Record<string, boolean>>({});

  useEffect(() => {
    const ids = combined ? (scopeKey ? scopeKey.split(",") : []) : [accountId];
    void Promise.all(ids.map((id) => listAgentSources(agentUrl, id))).then((rows) =>
      setSources(rows.flatMap((r) => (r.ok ? r.value.sources : []))),
    );
  }, [agentUrl, accountId, combined, scopeKey]);

  // every run with the same query wording belongs to this page; the
  // combined record takes every run of every account instead
  const anchor = combined
    ? ([...(all ?? [])].sort((a, b) => b.createdAt.localeCompare(a.createdAt))[0] ?? null)
    : (all?.find((r) => r.id === runId) ?? null);
  const attempts = useMemo(() => {
    if (!all || !anchor) return [] as AnalysisSummary[];
    if (combined) return [...all].sort((a, b) => b.createdAt.localeCompare(a.createdAt));
    const k = critKeyOf(anchor.criteria);
    return all.filter((r) => critKeyOf(r.criteria) === k).sort((a, b) => b.createdAt.localeCompare(a.createdAt));
  }, [all, anchor, combined]);
  const liveAttempt = attempts.find((r) => isRunLive(r)) ?? null;
  const focus = liveAttempt ?? attempts[0] ?? null;
  const live = !!liveAttempt;
  // exactly what you typed, immediately; the agent's value takes over once it matches
  const shownLimit =
    pendingLimit && liveAttempt && pendingLimit.runId === liveAttempt.id
      ? pendingLimit.n
      : (liveAttempt?.progress.stopAt ?? 0);

  const attemptKey = attempts.map((r) => `${r.id}:${r.status}:${r.matchCount}`).join("|");
  const load = useCallback(async () => {
    const ids = combined ? (scopeKey ? scopeKey.split(",") : []) : [accountId];
    const lists = await Promise.all(ids.map((id) => listAnalyses(agentUrl, id)));
    const runs = lists.flatMap((l) => (l.ok ? l.value.runs : []));
    if (runs.length === 0 && lists.every((l) => !l.ok)) return;
    setAll(runs);
    const k = critKeyOf(runs.find((r) => r.id === runId)?.criteria ?? "");
    const mine = combined ? runs : runs.filter((r) => k && critKeyOf(r.criteria) === k);
    const got = await Promise.all(mine.map((r) => getAnalysis(agentUrl, r.id)));
    const next: Record<string, AnalysisRun> = {};
    got.forEach((g) => {
      if (g.ok) next[g.value.run.id] = g.value.run;
    });
    setFull(next);
  }, [agentUrl, accountId, runId, combined, scopeKey]);

  useEffect(() => {
    void load();
    const t = window.setInterval(() => void load(), live ? 2500 : 8000);
    return () => window.clearInterval(t);
  }, [load, live]);

  const criteriaText = combined
    ? [...new Set(attempts.map((r) => r.criteria))].join(" · ")
    : (anchor?.criteria ?? "");
  const feedbackKey = attempts.map((r) => `${r.accountId}:${r.criteria}`).join("|");
  useEffect(() => {
    if (!criteriaText) return;
    const combos = [...new Map(attempts.map((r) => [`${r.accountId}:${r.criteria}`, r])).values()];
    void Promise.all(combos.map((r) => getFeedback(agentUrl, r.accountId, r.criteria))).then((rows) => {
      const next: Record<string, "yes" | "no"> = {};
      rows.forEach((r, i) => {
        if (!r.ok) return;
        for (const [k, v] of Object.entries(r.value.labels)) next[`${combos[i]!.accountId}:${k}`] = v;
      });
      setLabels(next);
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [agentUrl, feedbackKey]);

  const sourceName = (id: string) => sources.find((s) => s.id === id)?.name ?? "(deleted source)";
  const settings = { provider, model: model.trim(), geminiKey, ollamaUrl: state.settings.ollamaUrl, excludeUrls: state.leads.map((l) => l.profileUrl), verifyModel: state.settings.verifyModel ?? "" };
  const focusRun = focus ? full[focus.id] : undefined;

  // One list of matches and one of rejected people for this query: the newest run that judged a
  // person decides. Every number on the page comes from these two lists.
  type OwnedMatch = AnalysisMatch & { ownerAccountId: string; ownerCriteria: string };
  const matchKey = (m: OwnedMatch) => `${m.ownerAccountId}:${m.personKey}`;
  const [ranked, rejected] = useMemo(() => {
    const good = new Map<string, OwnedMatch>();
    const bad = new Map<string, OwnedMatch>();
    for (const r of Object.values(full).sort((a, b) => b.createdAt.localeCompare(a.createdAt))) {
      const own = (m: AnalysisMatch): OwnedMatch => ({ ...m, ownerAccountId: r.accountId, ownerCriteria: r.criteria });
      for (const m of r.matches) { const k = `${r.accountId}:${m.personKey}`; if (!good.has(k) && !bad.has(k)) good.set(k, own(m)); }
      for (const m of r.rejected ?? []) { const k = `${r.accountId}:${m.personKey}`; if (!good.has(k) && !bad.has(k)) bad.set(k, own(m)); }
    }
    const list = [...good.values()];
    if (sort === "new") list.sort((a, b) => (b.foundAt ?? "").localeCompare(a.foundAt ?? "") || b.combined - a.combined);
    else if (sort === "recent") list.sort((a, b) => (b.lastActiveAt ?? "").localeCompare(a.lastActiveAt ?? "") || b.combined - a.combined);
    else list.sort((a, b) => b.combined - a.combined);
    return [list, [...bad.values()]] as const;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [attemptKey, full, sort]);
  const decide = async (m: OwnedMatch, label: "yes" | "no" | "") => {
    const r = await setFeedback(agentUrl, { accountId: m.ownerAccountId, criteria: m.ownerCriteria, personKey: m.personKey, label });
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    setLabels((cur) => {
      const next = { ...cur };
      if (label) next[matchKey(m)] = label;
      else delete next[matchKey(m)];
      return next;
    });
    void load();
    if (label === "no") {
      toast.success(tr("Marked as not a lead. This person will not come back for this query."));
    } else if (label === "yes") toast.success(tr("Saved. The next runs will look for people like this."));
  };
  // Leads are per account: the same person under another account does
  // not make this account's match "In Leads", and must not block adding.
  const inLeads = (m: OwnedMatch) =>
    state.leads.some((l) => l.accountId === m.ownerAccountId && sameUrl(l.profileUrl, m.profileUrl));
  const notInLeads = ranked.filter((m) => !inLeads(m));
  // "New today": matches first found in the last 24 hours
  const isNew = (m: AnalysisMatch) => !!m.foundAt && Date.now() - Date.parse(m.foundAt) < 86_400_000;
  const newCount = ranked.filter(isNew).length;
  const shown = attention ? rejected : onlyNew ? ranked.filter(isNew) : ranked;
  const pages = Math.max(1, Math.ceil(shown.length / PAGE_SIZE));
  const safePage = Math.min(page, pages - 1);
  const pageItems = shown.slice(safePage * PAGE_SIZE, safePage * PAGE_SIZE + PAGE_SIZE);

  const stop = async (id: string) => {
    const r = await stopAnalysis(agentUrl, id);
    if (!r.ok) toast.error(r.error);
    void load();
  };
  const resume = async (id: string) => {
    const n = Math.floor(Number(stopAt));
    const r = await resumeAnalysis(agentUrl, id, n >= 1 ? { ...settings, stopAt: n } : settings);
    setStopAt("");
    if (!r.ok) toast.error(r.error);
    void load();
  };
  const removeAll = async () => {
    if (!window.confirm("Delete this analysis? (People already in Leads will not be deleted)")) return;
    for (const r of attempts) {
      const x = await deleteAnalysis(agentUrl, r.id);
      if (!x.ok) {
        toast.error(x.error);
        return;
      }
    }
    void navigate({ to: "/analysis" });
  };
  const shrink = async () => {
    if (!liveAttempt) return;
    const q = Math.floor(Number(shrinkTo));
    if (!q || q < 1) {
      toast.error(tr("Enter a number of 1 or more"));
      return;
    }
    const r = await shrinkAnalysis(agentUrl, liveAttempt.id, q);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    toast.success(`Once ${q} matches are found, the analysis will stop and complete`);
    setPendingLimit({ runId: liveAttempt.id, n: q });
    setShrinkTo("");
  };
  const addOne = (m: OwnedMatch) => {
    if (inLeads(m)) return;
    saveLeads([toLead(m, m.ownerAccountId, m.ownerCriteria)], focus?.progress.posts ?? 0);
    toast.success(`${m.name} added to Leads`);
  };
  const selectedNotInLeads = notInLeads.filter((m) => !deselected[matchKey(m)]);
  const addSelected = () => {
    if (selectedNotInLeads.length === 0) return;
    saveLeads(selectedNotInLeads.map((m) => toLead(m, m.ownerAccountId, m.ownerCriteria)), focus?.progress.posts ?? 0);
    toast.success(`${selectedNotInLeads.length} people added to Leads`);
  };

  const back = (
    <Button asChild variant="ghost" size="sm" className="mb-3 -ml-2">
      <Link to="/analysis"><ChevronLeft /> {tr("All analyses")}</Link>
    </Button>
  );

  if (all && !anchor)
    return (
      <>
        {back}
        <EmptyState title={tr("This analysis was not found")}>{tr("It may have been deleted.")}</EmptyState>
      </>
    );
  if (!anchor || !focus)
    return (
      <>
        {back}
        <p className="text-sm text-muted-foreground">{tr("Loading…")}</p>
      </>
    );

  const p = combined
    ? attempts.reduce(
        (acc, r) => {
          const q = r.progress;
          for (const k of ["people", "excluded", "reused", "trivial", "unrelated", "screened", "judged", "prefiltered", "failed", "toCheck", "checked", "toScreen", "backlog", "backlogDone", "unverified"] as const)
            acc[k] = (acc[k] ?? 0) + (q[k] ?? 0);
          if (q.partial) acc.partial = true;
          return acc;
        },
        { ...focus.progress, message: "" } as typeof focus.progress,
      )
    : focus.progress;
  if (combined && !p.toCheck) delete p.toCheck;
  const summary = tr("{n} matches, {m} rejected by the checks", { n: ranked.length, m: rejected.length });
  const percent = (() => {
    if (!live && attempts.every((r) => r.status === "done")) return 100;
    const indexed = p.toCheck !== undefined;
    const total = indexed ? (p.toCheck ?? 0) : (p.toScreen ?? 0) + (p.backlog ?? 0);
    const done = indexed ? (p.checked ?? 0) : (p.screened ?? 0) + (p.backlogDone ?? 0);
    return Math.min(99, Math.round((done / Math.max(1, total)) * 100));
  })();
  const srcIds = [...new Set(attempts.flatMap((r) => r.sourceIds))];

  return (
    <>
      {back}
      <PageHeader title={tr("Analysis record")} description={srcIds.map(sourceName).join(", ")}
        actions={
          <>
            <RunStatusBadge run={focus} />
            {live ? (
              <Button size="sm" variant="outline" onClick={() => combined ? attempts.filter((r) => isRunLive(r)).forEach((r) => void stop(r.id)) : void stop(focus.id)} disabled={focus.status === "stop-requested"}>
                <Square /> {tr("Stop")}
              </Button>
            ) : (
              <>
                {!combined && canResume(focus) && (
                  <Button size="sm" onClick={() => void resume(focus.id)} disabled={!modelOk}>
                    <Play /> {tr("Resume")}
                  </Button>
                )}
                {!combined && <Button size="sm" variant="ghost" onClick={() => void removeAll()} aria-label={tr("Delete analysis")}>
                  <Trash2 />
                </Button>}
              </>
            )}
          </>
        } />

      <Card className="overflow-hidden shadow-card">
        {live && (
          <div className="relative h-1 overflow-hidden bg-muted">
            <div className="absolute inset-y-0 w-1/4 animate-scan bg-primary" />
          </div>
        )}
        <CardContent className="space-y-3 p-6">
          <div>
            <p className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{tr("Query")}</p>
            <p className="text-base font-semibold text-foreground">{criteriaText}</p>
          </div>
          <div className="flex items-center justify-between text-sm">
            <span className="text-foreground">
              {live || focus.status === "failed" ? p.message : summary}
              {!live && p.partial ? ` ${tr("Target reached — the rest were not checked.")}` : ""}
            </span>
            <span className="text-muted-foreground tabular">{percent}%</span>
          </div>
          <Progress value={percent} />
          <div className="grid gap-2 text-xs text-muted-foreground tabular sm:grid-cols-3 lg:grid-cols-6">
            <span>{p.people ?? 0} {tr("people total")}</span>
            <span>{p.excluded ?? 0} {tr("already in Leads (skipped)")}</span>
            <span>{p.reused ?? 0} {tr("already checked")}</span>
            <span>{p.trivial ?? 0} {tr("empty comments")}</span>
            {p.toCheck !== undefined ? (
              <span>{p.unrelated ?? 0} {tr("unrelated (skipped)")}</span>
            ) : (
              <span>{p.screened ?? 0} {tr("screened")}</span>
            )}
            <span>{p.judged ?? 0} {tr("checked by AI")}</span>
          </div>
          {p.verifyNote && <p className="text-xs text-warning">{p.verifyNote}</p>}
          {p.verifyModel && (
            <p className="text-xs text-muted-foreground">
              {tr("Second check with")} <span className="font-mono">{p.verifyModel}</span>
              {p.unverified ? ` · ${p.unverified} ${tr("still waiting (Resume checks them)")}` : ""}
            </p>
          )}
          {(p.prefiltered ?? 0) > 0 && <p className="text-xs text-muted-foreground">{p.prefiltered} {tr("skipped by rules (promoters, helpers, short replies)")}</p>}
          {(p.failed ?? 0) > 0 && <p className="text-xs text-muted-foreground">{p.failed} {tr("AI errors")}{p.lastError ? ` · last: ${p.lastError}` : ""}</p>}
          {!combined && focus.status === "failed" && focus.error && <p className="text-sm text-destructive">{focus.error}</p>}
          {!combined && !live && canResume(focus) && (
            <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-muted/40 p-3 text-sm">
              <span>{tr("Before resuming: stop after how many matches? (")}<b className="tabular">{focus.matchCount}</b> {tr("found so far)")}</span>
              <Input type="number" min={1} value={stopAt} onChange={(e) => setStopAt(e.target.value)} placeholder={tr("empty = all data")} className="h-8 w-36 tabular" />
              <span className="text-xs text-muted-foreground">{tr("Once this many matches are found, the analysis will stop and complete on its own.")}</span>
            </div>
          )}
          {!combined && liveAttempt && (
            <div className="flex flex-wrap items-center gap-2 rounded-lg border bg-muted/40 p-3 text-sm">
              <span><b className="tabular">{liveAttempt.matchCount}</b> {tr("matches found so far.")}</span>
              {shownLimit > 0 ? (
                <Badge variant="accent">{tr("Limit: will stop at")} {shownLimit} {tr("matches")}</Badge>
              ) : (
                <span className="text-muted-foreground">{tr("No limit — all data will be checked.")}</span>
              )}
              <span>{tr("New limit:")}</span>
              <Input type="number" min={1} value={shrinkTo} onChange={(e) => setShrinkTo(e.target.value)} placeholder={`e.g. ${liveAttempt.matchCount + 5}`} className="h-8 w-28 tabular" />
              <Button size="sm" variant="outline" onClick={() => void shrink()} disabled={!shrinkTo}>{tr("Set")}</Button>
              <span className="text-xs text-muted-foreground">{tr("Once this many matches are found, the analysis will stop and complete on its own; the remaining people will not be checked.")}</span>
            </div>
          )}
        </CardContent>
      </Card>

      {(combined || focusRun) && ranked.length + rejected.length > 0 && (
        <div className="mt-6 space-y-4">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="mr-2 text-lg font-bold text-foreground">{tr("Results")}</h2>
            <Button size="sm" variant={!attention && !onlyNew ? "default" : "outline"} onClick={() => { setAttention(false); setOnlyNew(false); setPage(0); }}>
              <Sparkles /> {tr("Matches")} ({ranked.length})
            </Button>
            <Button size="sm" variant={onlyNew && !attention ? "default" : "outline"} title={tr("Matches first found in the last 24 hours")}
              onClick={() => { setOnlyNew(true); setAttention(false); setPage(0); }}>
              {tr("New today (")}{newCount})
            </Button>
            <Button size="sm" variant={attention ? "default" : "outline"} onClick={() => { setAttention(true); setPage(0); }}>
              {tr("Rejected by checks")} ({rejected.length})
            </Button>
            <Badge variant="neutral">{ranked.filter(inLeads).length} {tr("in Leads")}</Badge>
            {onlyNew && !attention && <span className="text-xs text-muted-foreground">{tr("Matches first found in the last 24 hours")}</span>}
            <div className="ml-auto flex flex-wrap items-center gap-2">
              <Select value={sort} onValueChange={(v) => { setSort(v as typeof sort); setPage(0); }}>
                <SelectTrigger className="w-[160px]" aria-label={tr("Sort results")}><SelectValue /></SelectTrigger>
                <SelectContent>
                  <SelectItem value="best">{tr("Best match")}</SelectItem>
                  <SelectItem value="recent">{tr("Most recent")}</SelectItem>
                  <SelectItem value="new">{tr("Newest found")}</SelectItem>
                </SelectContent>
              </Select>
              {notInLeads.length > 0 && <Button variant="outline" size="sm" onClick={addSelected} disabled={selectedNotInLeads.length === 0}>{tr("Add selected to Leads")} ({selectedNotInLeads.length})</Button>}
              <Button asChild variant="link" size="sm"><Link to="/leads">{tr("View Leads →")}</Link></Button>
            </div>
          </div>
          {pageItems.length === 0 && <p className="text-sm text-muted-foreground">{tr("Nobody in this list.")}</p>}
          <div className="grid gap-3 md:grid-cols-2">
            {pageItems.map((m) => {
              const added = inLeads(m);
              return (
                <Card key={matchKey(m)} className="shadow-card">
                  <CardContent className="space-y-3 p-4">
                    <div className="flex items-start justify-between gap-2">
                      {!attention && !m.rejectedBy && (
                        <Checkbox
                          aria-label={`Select ${m.name} for Leads`}
                          checked={!deselected[matchKey(m)]}
                          onCheckedChange={(v) => setDeselected((cur) => ({ ...cur, [matchKey(m)]: v !== true }))}
                        />
                      )}
                      <a href={m.profileUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 font-semibold text-foreground hover:text-primary">
                        {m.name} <ExternalLink className="size-3" />
                      </a>
                      <div className="flex shrink-0 gap-1.5">
                        {isNew(m) && <Badge variant="success">{tr("New")}</Badge>}
                        {m.category && <Badge variant="info">{m.category}</Badge>}
                        <Badge variant="outline">{m.role === "poster" ? "Posted" : m.role === "member" ? "Member" : "Commented"}</Badge>
                        <Badge variant="accent" className="tabular">{m.score}%</Badge>
                      </div>
                    </div>
                    {m.rejectedBy && (
                      <p className="rounded-md border border-destructive/40 bg-destructive/5 p-2 text-xs text-foreground" role="status">
                        <strong>
                          {m.rejectedBy === "you" ? tr("Rejected by you") : m.rejectedBy === "audit" ? tr("Rejected by the audit") : tr("Rejected by the second check")}
                        </strong>
                      </p>
                    )}
                    {m.who && (
                      <p className="text-xs text-muted-foreground">{tr("Role:")} {m.who}</p>
                    )}
                    <p className="text-sm text-foreground">{m.reason}</p>
                    <div>
                      <p className="text-xs text-muted-foreground">{tr("{name} wrote:", { name: m.name })}</p>
                      <blockquote className="border-l-2 border-primary pl-3 text-sm italic text-muted-foreground">“{cleanEvidence(m.quote, m.reason, m.role)}”</blockquote>
                    </div>
                    <FbLink url={m.commentUrl || m.reference?.commentUrl} fallbackUrl={m.reference?.postUrl || m.postUrl} label={m.where === "post" ? tr("Open the post") : tr("Open the comment")} />
                    {m.reference && (
                      <details className="rounded-lg border bg-muted/40 p-3 text-sm">
                        <summary className="cursor-pointer font-semibold text-foreground">{tr("Why this person?")}</summary>
                        <div className="mt-2 space-y-2 text-muted-foreground">
                          {m.reference.sourceName && <p>{tr("From")} {m.reference.sourceName}</p>}
                          {m.reference.itemText && (
                            <div>
                              <p className="text-xs font-semibold uppercase tracking-wider">
                                {tr("Matched: written by {name}", { name: m.reference.authorName || m.name })}
                                {m.reference.itemKind ? ` (${m.reference.itemKind})` : ""}
                              </p>
                              <p className="whitespace-pre-wrap text-foreground">{cleanEvidence(m.reference.itemText, m.reason, m.role)}</p>
                            </div>
                          )}
                          {m.reference.parentText && (
                            <div>
                              <p className="text-xs font-semibold uppercase tracking-wider">
                                {tr("In reply to a comment by {name} (context only)", { name: m.reference.parentAuthor || tr("another person") })}
                              </p>
                              <p className="whitespace-pre-wrap">{cleanEvidence(m.reference.parentText, m.reason, m.role)}</p>
                            </div>
                          )}
                          {m.reference.postText && m.reference.itemKind !== "post" && (
                            <div>
                              <p className="text-xs font-semibold uppercase tracking-wider">
                                {tr("Post written by {name} (context only)", { name: m.reference.postAuthor || tr("another person") })}
                              </p>
                              <p className="whitespace-pre-wrap">{cleanEvidence(m.reference.postText, m.reason, m.role)}</p>
                            </div>
                          )}
                          <FbLink url={m.commentUrl || m.reference.commentUrl} fallbackUrl={m.reference.postUrl || m.postUrl} label={tr("Open the matched comment")} />
                          {(m.reference.postUrl || m.postUrl) && (
                            <a href={m.reference.postUrl || m.postUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 hover:text-primary">
                              {m.reference.postTitle || m.postTitle || "Open post"} <ExternalLink className="size-3" />
                            </a>
                          )}
                        </div>
                      </details>
                    )}
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <div className="min-w-0 text-xs text-muted-foreground">
                        <p>{m.lastActiveAt ? `Last active ${fmtDate(m.lastActiveAt)}` : "Last active unknown"} · {m.activityCount} {tr("item")}{m.activityCount === 1 ? "" : "s"}</p>
                        {m.postUrl && (
                          <a href={m.postUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 hover:text-primary">
                            {m.postTitle || "Post"} <ExternalLink className="size-3" />
                          </a>
                        )}
                      </div>
                      <div className="flex shrink-0 items-center gap-1.5">
                        <Button size="sm" variant={labels[matchKey(m)] === "yes" ? "default" : "outline"} aria-label={tr("Good lead")}
                          onClick={() => void decide(m, labels[matchKey(m)] === "yes" && !m.rejectedBy ? "" : "yes")}>
                          <ThumbsUp /> {m.rejectedBy ? tr("This is a good lead") : tr("Good")}
                        </Button>
                        <Button size="sm" variant="outline" aria-label={tr("Not a lead")} onClick={() => void decide(m, "no")}>
                          <ThumbsDown /> {tr("Not a lead")}
                        </Button>
                        {added ? (
                          <Badge variant="success"><CheckCircle2 className="size-3" /> {tr("In Leads")}</Badge>
                        ) : m.rejectedBy ? null : (
                          <Button size="sm" onClick={() => { addOne(m); void decide(m, "yes"); }}><Plus /> {tr("Add to Leads")}</Button>
                        )}
                      </div>
                    </div>
                  </CardContent>
                </Card>
              );
            })}
          </div>
          {shown.length > PAGE_SIZE && (
            <div className="flex items-center justify-between text-sm text-muted-foreground">
              <span>{tr("Page")} {safePage + 1} / {pages}</span>
              <div className="flex gap-2">
                <Button size="sm" variant="outline" onClick={() => setPage(safePage - 1)} disabled={safePage === 0}>{tr("Previous")}</Button>
                <Button size="sm" variant="outline" onClick={() => setPage(safePage + 1)} disabled={safePage >= pages - 1}>{tr("Next")}</Button>
              </div>
            </div>
          )}
        </div>
      )}

      {!live && ranked.length === 0 && rejected.length === 0 && (
        <div className="mt-6">
          <EmptyState title={tr("No matching person found yet")}>{tr("Resume, or write the query a bit broader and run a new analysis.")}</EmptyState>
        </div>
      )}
    </>
  );
}