import { Link } from "@tanstack/react-router";
import { ExternalLink, Plus } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { SourceAnalysisSheet } from "@/components/source-analysis-sheet";
import { SourceStatusBadge } from "@/components/badges";
import { EmptyState } from "@/components/page-header";
import { CentralTopProgressStrip } from "@/components/central-progress-strip";
import { JobBanner, useCentralProgress, useLiveJob } from "@/components/sourcing-shared";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Textarea } from "@/components/ui/textarea";
import { Label } from "@/components/ui/label";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { uncheckedCounts } from "@/lib/analysis-client";
import { fmtDate, fmtNumber, shortUrl } from "@/lib/format";
import {
  addManualSource,
  checkSourceStatus,
  setSourceStatus,
  listAgentSources,
  joinSource,
  removeSource,
  startCollect,
  startScrape,
  startSyncSource,
  startMembersScan,
  listSourceMembers,
  getMembersSettings,
  setMembersCap,
  type AgentJob,
  type AgentSource,
  type MemberPerson,
  type RejectedSource,
} from "@/lib/sourcing-client";
import { useT } from "@/lib/i18n";
import { outreachSettings } from "@/lib/leadhunter-service";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

export function SourcesPanel() {
  const { state } = useStore();
  const t = useT();
  const accountId = state.activeAccountId;
  const agentUrl = state.settings.agentUrl;
  const { job, doneTick, online, refresh, finished, clearFinished } = useLiveJob();
  const central = useCentralProgress();
  const nameFor = (accountId: string) => {
    const a = state.accounts.find((x) => x.id === accountId);
    return a ? `${a.name}${a.facebookName ? ` · ${a.facebookName}` : ""}` : accountId;
  };
  const [sources, setSources] = useState<AgentSource[]>([]);
  const [loaded, setLoaded] = useState(false);
  const [addOpen, setAddOpen] = useState(false);
  const [scrapeFor, setScrapeFor] = useState<AgentSource | null>(null);
  const [scanFor, setScanFor] = useState<AgentSource | null>(null);
  const [peopleFor, setPeopleFor] = useState<AgentSource | null>(null);
  const [panelFor, setPanelFor] = useState<AgentSource | null>(null);
  const [unchecked, setUnchecked] = useState<Record<string, { people: number; unchecked: number }>>({});

  const load = useCallback(async () => {
    if (!accountId) return;
    const r = await listAgentSources(agentUrl, accountId);
    if (r.ok) setSources(r.value.sources);
    setLoaded(true);
  }, [agentUrl, accountId]);

  // "N people haven't gone through AI yet" per source (refreshed when sources reload).
  useEffect(() => {
    if (!accountId || sources.length === 0) return;
    let off = false;
    void uncheckedCounts(agentUrl, accountId).then((r) => {
      if (!off && r.ok) setUnchecked(r.value.sources);
    });
    return () => {
      off = true;
    };
  }, [agentUrl, accountId, sources.length, doneTick]);

  // Reload when the account changes, when a job ends, and every few
  // seconds while a job runs (live "Scraped" counts).
  useEffect(() => {
    void load();
  }, [load, doneTick]);
  useEffect(() => {
    if (!job) return;
    const t = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(t);
  }, [job, load]);

  const running = !!job;

  const renderCheck = (s: AgentSource) => {
    if (s.postCount === 0 && !s.peopleCount) return <span className="text-muted-foreground">—</span>;
    const u = unchecked[s.id];
    if (!u) return <span className="text-xs text-muted-foreground">…</span>;
    return (
      <button type="button" onClick={() => setPanelFor(s)} title={tr("View AI Analysis record")}>
        <Badge variant={u.unchecked > 0 ? "warning" : "success"}>
          {u.unchecked > 0 ? `${u.unchecked} people unchecked` : "No new data"}
        </Badge>
      </button>
    );
  };

  return (
    <Card className="shadow-card">
      <CardHeader className="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between sm:space-y-0">
        <div>
          <CardTitle className="text-base">{tr("Sources")}</CardTitle>
          <CardDescription>
            {tr("Groups and pages the agent found or you added. Click a scraped count to see its posts.")}
          </CardDescription>
        </div>
        <div className="flex flex-col items-end gap-2 sm:flex-row sm:items-start">
          <Button onClick={() => setAddOpen(true)} disabled={!accountId || running}>
            <Plus /> {t("Add Source")}
          </Button>
        </div>
      </CardHeader>
      <CardContent className="px-0">
        {!accountId && (
          <div className="mx-6 mb-4 rounded-md border px-3 py-2 text-sm text-muted-foreground">
            {tr("No account yet —")} <Link to="/accounts" className="font-medium text-primary hover:underline">{tr("create an account")}</Link> {tr("first.")}
          </div>
        )}
        {!online && !job && (
          <div className="mx-6 mb-4 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
            {tr("The agent is not running — start run-agent.bat.")}
          </div>
        )}
        {central ? (
          <div className="mx-6 mb-4">
            <CentralTopProgressStrip central={central} nameFor={nameFor} />
          </div>
        ) : (
          <JobBanner job={job} />
        )}
        {!job && finished && (
          <RejectedList
            job={finished}
            onAdded={() => void load()}
            onClose={clearFinished}
          />
        )}
        {loaded && sources.length === 0 ? (
          <div className="px-6">
            <EmptyState title={tr("No sources yet")}>
              {tr("Click “Add Source”: enter a topic, how many you want, and pick a group/page — the agent will find them itself.")}
            </EmptyState>
          </div>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead className="pl-6">{tr("Name")}</TableHead>
                <TableHead className="hidden xl:table-cell">{tr("Type")}</TableHead>
                <TableHead className="hidden text-right lg:table-cell">{tr("Members")}</TableHead>
                <TableHead>{tr("Status")}</TableHead>
                <TableHead className="hidden 2xl:table-cell">{tr("Last scraped")}</TableHead>
                <TableHead className="text-right">{tr("Scraped")}</TableHead>
                <TableHead className="text-right">{tr("People")}</TableHead>
                <TableHead className="hidden xl:table-cell">{tr("AI check")}</TableHead>
                <TableHead className="sticky right-0 bg-card pr-6 shadow-[-8px_0_8px_-8px_rgba(0,0,0,0.25)]">{tr("Actions")}</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {sources.map((s) => (
                <TableRow key={s.id}>
                  <TableCell className="max-w-[16rem] pl-6">
                    <button type="button" onClick={() => setPanelFor(s)} className="block max-w-full truncate text-left font-semibold text-foreground hover:text-primary" title={tr("View AI Analysis record")}>
                      {s.name || "(no name)"}
                    </button>
                    {s.url && (
                      <a href={s.url} target="_blank" rel="noreferrer" className="inline-flex max-w-full items-center gap-1 truncate font-mono text-xs text-muted-foreground hover:text-primary">
                        {shortUrl(s.url)} <ExternalLink className="size-3" />
                      </a>
                    )}
                  </TableCell>
                  <TableCell className="hidden xl:table-cell">
                    <Badge variant="outline" className="capitalize">{s.type}</Badge>
                  </TableCell>
                  <TableCell className="hidden text-right tabular lg:table-cell">{s.memberCount ? fmtNumber(s.memberCount) : "—"}</TableCell>
                  <TableCell>
                    <SourceStatusBadge status={s.status} />
                    <StatusPicker source={s} onChanged={() => void load()} />
                  </TableCell>
                  <TableCell className="hidden whitespace-nowrap text-sm text-muted-foreground 2xl:table-cell">{fmtDate(s.lastScrapedAt)}</TableCell>
                  <TableCell className="text-right tabular">
                    {s.postCount > 0 ? (
                      <Link
                        to="/data-sourcing/$sourceId"
                        params={{ sourceId: s.id }}
                        className="font-medium text-primary hover:underline"
                        title={tr("View scraped posts")}
                      >
                        {s.postCount} {tr("post")}{s.postCount === 1 ? "" : "s"}
                      </Link>
                    ) : (
                      <span className="text-muted-foreground">0</span>
                    )}
                  </TableCell>
                  <TableCell className="text-right tabular">
                    {(s.peopleCount ?? 0) > 0 ? (
                      <button
                        type="button"
                        onClick={() => setPeopleFor(s)}
                        className="font-medium text-primary hover:underline"
                        title={tr("View the people read from this group's member list")}
                      >
                        {s.peopleCount} {tr("people")}
                        {(s.peopleMatches ?? 0) > 0 ? ` · ${s.peopleMatches} ${tr("match")}` : ""}
                      </button>
                    ) : (
                      <span className="text-muted-foreground">0</span>
                    )}
                  </TableCell>
                  <TableCell className="hidden xl:table-cell">
                    {renderCheck(s)}
                  </TableCell>
                  <TableCell className="sticky right-0 bg-card pr-6 shadow-[-8px_0_8px_-8px_rgba(0,0,0,0.25)]">
                    <RowActions
                      source={s}
                      disabled={running}
                      onScrap={() => setScrapeFor(s)}
                      onScanMembers={() => setScanFor(s)}
                      onRemoved={() => void load()}
                      onStarted={() => {
                        refresh();
                        void load();
                      }}
                    />
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </CardContent>
      <SourceAnalysisSheet agentUrl={agentUrl} source={panelFor} onClose={() => setPanelFor(null)} />
      <AddSourceDialog
        open={addOpen}
        onOpenChange={setAddOpen}
        onStarted={() => {
          refresh();
          void load();
        }}
      />
      <MembersScanDialog
        source={scanFor}
        onClose={() => setScanFor(null)}
        onStarted={() => {
          refresh();
          void load();
        }}
      />
      <PeopleDialog source={peopleFor} onClose={() => setPeopleFor(null)} />
      <ScrapeDialog
        source={scrapeFor}
        onClose={() => setScrapeFor(null)}
        onStarted={() => {
          refresh();
          void load();
        }}
      />
    </Card>
  );
}

function RejectedList({
  job,
  onAdded,
  onClose,
}: {
  job: AgentJob;
  onAdded: () => void;
  onClose: () => void;
}) {
  const { state } = useStore();
  const [hidden, setHidden] = useState<Record<string, boolean>>({});
  const items = (job.result?.rejected ?? []).filter((r) => !hidden[r.url]);
  if (items.length === 0) return null;
  const add = async (r: RejectedSource) => {
    const res = await addManualSource(state.settings.agentUrl, {
      accountId: job.accountId || state.activeAccountId,
      name: r.name,
      url: r.url,
      memberCount: r.memberCount,
      status: "not-joined",
    });
    if (!res.ok) {
      toast.error(res.error);
      return;
    }
    toast.success(`“${r.name}” added to the list`);
    setHidden((h) => ({ ...h, [r.url]: true }));
    onAdded();
  };
  return (
    <div className="mx-6 mb-4 rounded-md border">
      <div className="flex items-center justify-between border-b px-3 py-2 text-sm">
        <div>
          <span className="font-medium">{tr("Skipped by the agent (")}{items.length})</span>
          <span className="ml-2 text-muted-foreground">
            {tr("These are only temporary — they disappear on page refresh.")}
          </span>
        </div>
        <Button size="sm" variant="ghost" onClick={onClose}>{tr("Hide")}</Button>
      </div>
      <div className="max-h-72 divide-y overflow-y-auto">
        {items.map((r) => (
          <div key={r.url} className="flex flex-wrap items-center justify-between gap-2 px-3 py-2 text-sm">
            <div className="min-w-0">
              <div className="truncate font-medium">{r.name}</div>
              <a href={r.url} target="_blank" rel="noreferrer" className="font-mono text-xs text-muted-foreground hover:text-primary">
                {shortUrl(r.url)}
              </a>
              <div className="text-xs text-amber-600">{r.why}</div>
            </div>
            <Button size="sm" variant="outline" onClick={() => void add(r)}>{tr("Add to list")}</Button>
          </div>
        ))}
      </div>
    </div>
  );
}

function RowActions({
  source,
  disabled,
  onScrap,
  onScanMembers,
  onRemoved,
  onStarted,
}: {
  source: AgentSource;
  disabled: boolean;
  onScrap: () => void;
  onScanMembers: () => void;
  onRemoved: () => void;
  onStarted: () => void;
}) {
  const { state } = useStore();
  const [syncBusy, setSyncBusy] = useState(false);
  const [joinBusy, setJoinBusy] = useState(false);
  const [answersOpen, setAnswersOpen] = useState(false);
  const [answers, setAnswers] = useState<string[]>([]);
  const isPage = source.type !== "group";
  // Joined / Not joined does not matter for Scrap or Sync All; a Join / Follow button
  // shows only while the source is not joined yet.
  // The Join / Follow button stays while the source is Not joined or the request is only "sent"
  // (a re-press never sends a second request: the agent first reads the real status).
  const canJoin = source.status === "not-joined" || source.status === "questions" || source.status === "requested";
  const [checkBusy, setCheckBusy] = useState(false);
  const checkStatus = async () => {
    setCheckBusy(true);
    const r = await checkSourceStatus(state.settings.agentUrl, source.id, source.accountId || state.activeAccountId);
    setCheckBusy(false);
    if (!r.ok) toast.error(r.error);
    else {
      toast.success(tr("Checking the real status of {name} on Facebook…", { name: source.name }));
      onStarted();
    }
  };
  const syncAll = async () => {
    setSyncBusy(true);
    const r = await startSyncSource(state.settings.agentUrl, { accountId: source.accountId || state.activeAccountId, sourceId: source.id });
    setSyncBusy(false);
    if (!r.ok) toast.error(r.error);
    else {
      toast.success(tr("Syncing all posts of {name}. Inbox work goes first, then this continues.", { name: source.name }));
      onStarted();
    }
  };
  const join = async (withAnswers?: string[]) => {
    setJoinBusy(true);
    const r = await joinSource(state.settings.agentUrl, source.id, {
      accountId: source.accountId || state.activeAccountId,
      joinCap: outreachSettings(state.settings).joinCap,
      ...(withAnswers ? { answers: withAnswers } : {}),
    });
    setJoinBusy(false);
    if (!r.ok) toast.error(r.error);
    else {
      toast.success(isPage ? tr("Following {name}…", { name: source.name }) : tr("Joining {name}…", { name: source.name }));
      setAnswersOpen(false);
      onStarted();
    }
  };
  const [armed, setArmed] = useState(false);
  const [busy, setBusy] = useState(false);
  const [failed, setFailed] = useState(false);
  const timer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (timer.current) window.clearTimeout(timer.current);
    },
    [],
  );
  const onDelete = async () => {
    if (!armed) {
      setArmed(true);
      timer.current = window.setTimeout(() => setArmed(false), 8000);
      return;
    }
    if (timer.current) window.clearTimeout(timer.current);
    setArmed(false);
    setBusy(true);
    const r = await removeSource(state.settings.agentUrl, source.id, failed);
    setBusy(false);
    if (!r.ok) {
      toast.error(`${r.error} — clicking again removes only the record (Force delete).`);
      setFailed(true);
      return;
    }
    toast.success(`${source.name}: ${r.value.detail}`);
    onRemoved();
  };
  return (
    <div className="flex flex-wrap gap-1.5">
      <Button size="sm" onClick={onScrap} title={tr("Scrape more posts from this source")}>
        {tr("Scrap")}
      </Button>
      {source.type === "group" && (
        <Button size="sm" variant="outline" disabled={disabled} onClick={onScanMembers} title={tr("Read the group's members and judge each person (slow and capped per day, to keep the account safe)")}>
          {tr("Scan members")}
        </Button>
      )}
      <Button
        size="sm"
        variant="secondary"
        disabled={syncBusy || source.postCount === 0}
        onClick={() => void syncAll()}
        title={source.postCount === 0 ? tr("Nothing to sync yet — scrape first") : tr("Re-sync every post of this source (comments and replies)")}
      >
        {syncBusy ? tr("Starting…") : tr("Sync All")}
      </Button>
      {canJoin && source.status !== "questions" && (
        <Button size="sm" variant="outline" disabled={joinBusy} onClick={() => void join()}>
          {isPage ? tr("Follow") : tr("Join")}
        </Button>
      )}
      <Button
        size="sm"
        variant="outline"
        disabled={checkBusy}
        onClick={() => void checkStatus()}
        title={tr("The agent opens the group / page and reads its real status")}
      >
        {checkBusy ? tr("Checking…") : tr("Check status")}
      </Button>
      {source.status === "questions" && (
        <Button
          size="sm"
          variant="outline"
          onClick={() => {
            setAnswers((source.joinQuestions ?? []).map(() => ""));
            setAnswersOpen(true);
          }}
        >
          {tr("Answer questions")}
        </Button>
      )}
      <Button
        variant={armed ? "destructive" : "outline"}
        size="sm"
        disabled={disabled || busy}
        title={tr("Leaves/unfollows on Facebook and removes the record")}
        onClick={onDelete}
      >
        {busy ? tr("Deleting…") : armed ? (failed ? tr("Force delete?") : tr("Confirm delete?")) : tr("Delete")}
      </Button>
      <Dialog open={answersOpen} onOpenChange={setAnswersOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{tr("Join questions")}</DialogTitle>
            <DialogDescription>
              {tr("This group asks questions before it accepts new members. Type YOUR answers — the agent never answers for you.")}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-3">
            {(source.joinQuestions ?? []).map((q, i) => (
              <div key={q} className="space-y-1">
                <Label>{q}</Label>
                <Input
                  value={answers[i] ?? ""}
                  onChange={(e) => setAnswers((a) => a.map((x, j) => (j === i ? e.target.value : x)))}
                />
              </div>
            ))}
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setAnswersOpen(false)}>{tr("Cancel")}</Button>
            <Button disabled={joinBusy || answers.some((a) => !a.trim())} onClick={() => void join(answers)}>
              {tr("Send join request")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
    </div>
  );
}

/** Set the status by hand when the agent cannot read it (it never overrides what you set until it reads the page again). */
function StatusPicker({ source, onChanged }: { source: AgentSource; onChanged: () => void }) {
  const { state } = useStore();
  const isPage = source.type !== "group";
  const value = source.status === "questions" ? "not-joined" : source.status;
  const change = async (next: "not-joined" | "requested" | "joined" | "following") => {
    const r = await setSourceStatus(state.settings.agentUrl, source.id, next);
    if (!r.ok) toast.error(r.error);
    else onChanged();
  };
  return (
    <select
      aria-label={tr("Set status by hand")}
      title={tr("Set status by hand")}
      className="mt-1 block h-6 max-w-[9rem] rounded border bg-background px-1 text-[11px] text-muted-foreground"
      value={value}
      onChange={(e) => void change(e.target.value as "not-joined" | "requested" | "joined" | "following")}
    >
      <option value="not-joined">{tr("Not joined")}</option>
      <option value="requested">{tr("Request sent")}</option>
      <option value={isPage ? "following" : "joined"}>{isPage ? tr("Following") : tr("Joined")}</option>
    </select>
  );
}

function ScrapeDialog({
  source,
  onClose,
  onStarted,
}: {
  source: AgentSource | null;
  onClose: () => void;
  onStarted: () => void;
}) {
  const { state } = useStore();
  const [limit, setLimit] = useState("20");
  const [busy, setBusy] = useState(false);
  const go = async () => {
    if (!source) return;
    const n = Math.max(1, Math.min(200, Math.floor(Number(limit)) || 20));
    setBusy(true);
    toast.info(`Scraping starting: ${source.name}`);
    const r = await startScrape(state.settings.agentUrl, {
      accountId: source.accountId || state.activeAccountId,
      source,
      limit: n,
    });
    setBusy(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    toast.success(`Scraping started: ${source.name}`);
    onClose();
    onStarted();
  };
  return (
    <Dialog open={!!source} onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{tr("Scrap posts")}</DialogTitle>
          <DialogDescription>
            {source?.name} {tr("— how many new posts should be scraped? Posts already saved won't come again.")}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-1.5">
          <Label htmlFor="scrap-n">{tr("New posts (max)")}</Label>
          <Input id="scrap-n" type="number" min={1} max={200} value={limit} onChange={(e) => setLimit(e.target.value)} />
        </div>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{tr("Cancel")}</Button>
          <Button onClick={go} disabled={busy}>{busy ? tr("Starting…") : tr("Start scraping")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

function MembersScanDialog({
  source,
  onClose,
  onStarted,
}: {
  source: AgentSource | null;
  onClose: () => void;
  onStarted: () => void;
}) {
  const { state } = useStore();
  const agentUrl = state.settings.agentUrl;
  const [query, setQuery] = useState("");
  const [limit, setLimit] = useState("15");
  const [cap, setCap] = useState("30");
  const [today, setToday] = useState(0);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    if (!source) return;
    setQuery(source.membersQuery ?? "");
    void getMembersSettings(agentUrl, source.accountId || state.activeAccountId).then((r) => {
      if (r.ok) {
        setCap(String(r.value.dailyCap));
        setToday(r.value.scannedToday);
      }
    });
  }, [source, agentUrl, state.activeAccountId]);

  const go = async () => {
    if (!source) return;
    if (!query.trim()) {
      toast.error(tr("Write who you are looking for first."));
      return;
    }
    const capN = Math.max(1, Math.min(200, Math.floor(Number(cap)) || 30));
    const n = Math.max(1, Math.min(capN, Math.floor(Number(limit)) || 15));
    setBusy(true);
    await setMembersCap(agentUrl, capN);
    const r = await startMembersScan(agentUrl, { accountId: source.accountId || state.activeAccountId, sourceId: source.id, query: query.trim(), limit: n });
    setBusy(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    toast.success(tr("Reading members started"));
    onClose();
    onStarted();
  };

  return (
    <Dialog open={!!source} onOpenChange={(o) => !o && onClose()}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{tr("Scan members")}</DialogTitle>
          <DialogDescription>
            {source?.name} {tr("— the agent opens members of this group one by one, reads their public profile and the AI judges each person against your query.")}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-1.5">
          <Label htmlFor="scan-q">{tr("Who are you looking for?")}</Label>
          <Textarea id="scan-q" rows={3} value={query} onChange={(e) => setQuery(e.target.value)} placeholder={tr("e.g. People who want to grow or monetize a YouTube channel")} />
        </div>
        <div className="grid gap-3 sm:grid-cols-2">
          <div className="space-y-1.5">
            <Label htmlFor="scan-n">{tr("People to read now")}</Label>
            <Input id="scan-n" type="number" min={1} max={200} value={limit} onChange={(e) => setLimit(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="scan-cap">{tr("Daily limit per account")}</Label>
            <Input id="scan-cap" type="number" min={1} max={200} value={cap} onChange={(e) => setCap(e.target.value)} />
            <p className="text-xs text-muted-foreground">{today} {tr("read today")}</p>
          </div>
        </div>
        <p className="rounded-md bg-warning-soft px-3 py-2 text-xs text-foreground">
          {tr("Opening many profiles is what Facebook watches most. The agent waits 20-60 seconds between profiles, never goes over the daily limit, and stops at the first login or security check. Keep the limit low, especially on a new account.")}
        </p>
        <DialogFooter>
          <Button variant="outline" onClick={onClose}>{tr("Cancel")}</Button>
          <Button onClick={go} disabled={busy}>{tr("Start reading members")}</Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}

const VERDICT_LABEL: Record<string, string> = { match: "Match", maybe: "Maybe", no: "No", none: "Nothing public" };
const PEOPLE_PAGE = 50;

function PeopleDialog({ source, onClose }: { source: AgentSource | null; onClose: () => void }) {
  const { state } = useStore();
  const agentUrl = state.settings.agentUrl;
  const [verdict, setVerdict] = useState("");
  const [people, setPeople] = useState<MemberPerson[]>([]);
  const [counts, setCounts] = useState({ total: 0, match: 0, maybe: 0 });
  const [more, setMore] = useState(false);
  const [loading, setLoading] = useState(false);

  const load = useCallback(
    async (offset: number, replace: boolean) => {
      if (!source) return;
      setLoading(true);
      const r = await listSourceMembers(agentUrl, source.id, verdict, offset, PEOPLE_PAGE);
      setLoading(false);
      if (!r.ok) return void toast.error(r.error);
      setCounts(r.value.counts);
      setMore(r.value.people.length === PEOPLE_PAGE);
      setPeople((cur) => (replace ? r.value.people : [...cur, ...r.value.people]));
    },
    [agentUrl, source, verdict],
  );
  useEffect(() => {
    setPeople([]);
    if (source) void load(0, true);
  }, [source, verdict, load]);

  return (
    <Dialog open={!!source} onOpenChange={(o) => !o && onClose()}>
      <DialogContent className="max-h-[85vh] max-w-3xl overflow-y-auto">
        <DialogHeader>
          <DialogTitle>{tr("People")} — {source?.name}</DialogTitle>
          <DialogDescription>
            {counts.total} {tr("people read")} · {counts.match} {tr("match")} · {counts.maybe} {tr("maybe")}. {tr("They are included in AI Analysis of this group.")}
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-wrap gap-1.5">
          {([["", "All"], ["match", "Match"], ["maybe", "Maybe"], ["no", "No"], ["none", "Nothing public"]] as const).map(([v, label]) => (
            <Button key={v} size="sm" variant={verdict === v ? "default" : "outline"} onClick={() => setVerdict(v)}>
              {tr(label)}
            </Button>
          ))}
        </div>
        <div className="space-y-2">
          {people.length === 0 && !loading && <p className="text-sm text-muted-foreground">{tr("No people here yet.")}</p>}
          {people.map((m) => (
            <div key={m.id} className="rounded-md border p-3 text-sm">
              <div className="flex flex-wrap items-center gap-2">
                <a href={m.url} target="_blank" rel="noreferrer" className="font-semibold text-primary hover:underline">
                  {m.name || shortUrl(m.url)} <ExternalLink className="inline size-3" />
                </a>
                <Badge variant={m.verdict === "match" ? "success" : m.verdict === "maybe" ? "warning" : "outline"}>
                  {tr(VERDICT_LABEL[m.verdict] ?? "No")}
                </Badge>
              </div>
              {m.reason && <p className="mt-1 text-xs text-muted-foreground">{m.reason}</p>}
              {m.text && <p className="mt-1 line-clamp-3 whitespace-pre-line text-xs">{m.text}</p>}
            </div>
          ))}
        </div>
        {more && (
          <Button variant="outline" disabled={loading} onClick={() => void load(people.length, false)}>
            {loading ? tr("Loading…") : tr("Load more")}
          </Button>
        )}
      </DialogContent>
    </Dialog>
  );
}

type Mode = "agent" | "manual";

export interface AddSourceAgentPayload {
  keyword: string;
  country: string;
  recheck: boolean;
  type: "group" | "page" | "profile" | "both" | "all";
  maxNew: number;
  join: boolean;
  minComments: number;
  minMembers: number;
  acceptQuiet: boolean;
  membersQuery: string;
}

export function AddSourceDialog({
  open,
  onOpenChange,
  onStarted,
  allAccountIds,
  onStartAll,
}: {
  open: boolean;
  onOpenChange: (o: boolean) => void;
  onStarted: () => void;
  /** Working as all: the SAME modal, but agent sourcing starts on
   * every listed account at the same time. */
  allAccountIds?: string[];
  onStartAll?: (payload: AddSourceAgentPayload) => Promise<boolean>;
}) {
  const { state } = useStore();
  const accountId = state.activeAccountId;
  const agentUrl = state.settings.agentUrl;
  const [mode, setMode] = useState<Mode>("agent");
  const [topic, setTopic] = useState("");
  const [country, setCountry] = useState("");
  const [recheck, setRecheck] = useState(false);
  const [acceptQuiet, setAcceptQuiet] = useState(false);
  const [membersQuery, setMembersQuery] = useState("");
  const [qty, setQty] = useState("5");
  const [kind, setKind] = useState<"group" | "page" | "profile" | "both" | "all">("group");
  const [join, setJoin] = useState(true);
  const [name, setName] = useState("");
  const [url, setUrl] = useState("");
  const [members, setMembers] = useState("");
  const [busy, setBusy] = useState(false);

  const submitAgent = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!topic.trim()) {
      toast.error(tr("Enter a topic / category (e.g. stock market Pakistan)."));
      return;
    }
    const n = Math.floor(Number(qty));
    if (!Number.isFinite(n) || n < 1 || n > 50) {
      toast.error(tr("Quantity must be between 1 and 50."));
      return;
    }
    if (acceptQuiet && !membersQuery.trim()) {
      toast.error(tr("Write who you are looking for — the AI needs it to judge the members of quiet groups."));
      return;
    }
    const payload: AddSourceAgentPayload = {
      keyword: topic.trim(),
      country: country.trim(),
      recheck,
      type: kind,
      maxNew: n,
      join,
      minComments: state.settings.sourcing.minComments,
      minMembers: state.settings.sourcing.minMembers,
      acceptQuiet,
      membersQuery: membersQuery.trim(),
    };
    setBusy(true);
    if (allAccountIds && onStartAll) {
      const started = await onStartAll(payload);
      setBusy(false);
      if (!started) return;
      onOpenChange(false);
      onStarted();
      return;
    }
    const r = await startCollect(agentUrl, { accountId, ...payload });
    setBusy(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    toast.success(tr("The agent started the search"));
    onOpenChange(false);
    onStarted();
  };

  const submitManual = async (e: React.FormEvent) => {
    e.preventDefault();
    const count = Number(members);
    if (!name.trim() || !url.trim() || members.trim() === "" || !Number.isInteger(count) || count < 0) {
      toast.error(tr("Name, link, and members (a whole number) are required."));
      return;
    }
    setBusy(true);
    const targets = allAccountIds?.length ? allAccountIds : [accountId];
    let added = 0;
    let lastError = "";
    for (const target of targets) {
      const r = await addManualSource(agentUrl, {
        accountId: target, name: name.trim(), url: url.trim(), memberCount: count,
      });
      if (r.ok) added += 1;
      else lastError = r.error;
    }
    setBusy(false);
    if (added === 0) {
      toast.error(lastError);
      return;
    }
    toast.success(`“${name.trim()}” added`);
    setName("");
    setUrl("");
    setMembers("");
    onOpenChange(false);
    onStarted();
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>{tr("Add source")}</DialogTitle>
          <DialogDescription>
            {tr("Let the agent find them, or add your own group/page/profile.")}
          </DialogDescription>
        </DialogHeader>
        <Tabs value={mode} onValueChange={(v) => setMode(v as Mode)}>
          <TabsList>
            <TabsTrigger value="agent">{tr("Find with the agent")}</TabsTrigger>
            <TabsTrigger value="manual">{tr("Add it yourself")}</TabsTrigger>
          </TabsList>
        </Tabs>
        {mode === "agent" ? (
          <form onSubmit={submitAgent} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="src-topic">{tr("Category / topic")}</Label>
              <Input id="src-topic" value={topic} onChange={(e) => setTopic(e.target.value)} placeholder={tr("e.g. stock market Pakistan")} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="src-country">{tr("Country (optional)")}</Label>
              <Input id="src-country" value={country} onChange={(e) => setCountry(e.target.value)} placeholder={tr("e.g. Pakistan — leave empty for a general search")} />
              <p className="text-xs text-muted-foreground">
                {tr("With a country, only groups/pages that show proof of it (location, phone, name or description) are added.")}
              </p>
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="src-qty">{tr("How many (1–50)")}</Label>
              <Input id="src-qty" type="number" min={1} max={50} value={qty} onChange={(e) => setQty(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label>{tr("What to look for")}</Label>
              <div className="flex flex-wrap gap-4 text-sm">
                {(["group", "page", "profile", "both", "all"] as const).map((k) => (
                  <label key={k} className="flex items-center gap-1.5">
                    <input type="radio" name="src-kind" checked={kind === k} onChange={() => setKind(k)} />
                    {k === "group" ? "Groups" : k === "page" ? "Pages" : k === "profile" ? "Profiles" : k === "both" ? "Groups + Pages" : "All"}
                  </label>
                ))}
              </div>
            </div>
            <div className="space-y-1.5">
              <Label>{tr("When found")}</Label>
              <div className="space-y-1 text-sm">
                <label className="flex items-center gap-1.5">
                  <input type="radio" name="src-join" checked={join} onChange={() => setJoin(true)} />
                  {tr("Join groups / follow pages and profiles (and save in records)")}
                </label>
                <label className="flex items-center gap-1.5">
                  <input type="radio" name="src-join" checked={!join} onChange={() => setJoin(false)} />
                  {tr("Only save in records (no join/follow)")}
                </label>
              </div>
            </div>
            <label className="flex items-center gap-1.5 text-sm">
              <input type="checkbox" checked={recheck} onChange={(e) => setRecheck(e.target.checked)} />
              {tr("Re-check groups rejected in the last 14 days")}
            </label>
            <div className="space-y-2 rounded-md border p-3">
              <label className="flex items-start gap-1.5 text-sm">
                <input type="checkbox" className="mt-1" checked={acceptQuiet} onChange={(e) => setAcceptQuiet(e.target.checked)} />
                <span>
                  {tr("Also keep quiet groups (few posts or comments)")}
                  <span className="block text-xs text-muted-foreground">
                    {tr("They are added to the list, and you can read their members one by one with “Scan members”.")}
                  </span>
                </span>
              </label>
              <div className="space-y-1.5">
                <Label htmlFor="src-mq">{tr("Who are you looking for? (used to judge members)")}</Label>
                <Textarea id="src-mq" rows={2} value={membersQuery} onChange={(e) => setMembersQuery(e.target.value)} placeholder={tr("e.g. People who want to grow or monetize a YouTube channel")} />
              </div>
            </div>
            <p className="text-xs text-muted-foreground">
              {tr("The agent judges each group/page from several of its posts, checking whether comments/replies are really coming in (not just the first post). Min comments")} {state.settings.sourcing.minComments}{tr(", min members")} {state.settings.sourcing.minMembers} {tr("(from Configurations).")}
            </p>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>{tr("Cancel")}</Button>
              <Button type="submit" disabled={(!accountId && !allAccountIds?.length) || busy}>{tr("Start search")}</Button>
            </DialogFooter>
          </form>
        ) : (
          <form onSubmit={submitManual} className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="m-name">{tr("Name")}</Label>
              <Input id="m-name" value={name} onChange={(e) => setName(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="m-url">{tr("Link")}</Label>
              <Input id="m-url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder={tr("https://www.facebook.com/groups/…")} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="m-members">{tr("Members")}</Label>
              <Input id="m-members" type="number" min={0} value={members} onChange={(e) => setMembers(e.target.value)} />
            </div>
            <DialogFooter>
              <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>{tr("Cancel")}</Button>
              <Button type="submit" disabled={(!accountId && !allAccountIds?.length) || busy}>{tr("Add source")}</Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}