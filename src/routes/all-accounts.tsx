import { createFileRoute, Link } from "@tanstack/react-router";
import {
  BrainCircuit,
  CalendarCheck,
  Database,
  Loader2,
  Pause,
  Play,
  RotateCcw,
  Server,
  Square,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { EmptyState, PageHeader } from "@/components/page-header";
import {
  CentralTopProgressStrip,
  centralStatusLabel,
} from "@/components/central-progress-strip";
import { AddSourceDialog, type AddSourceAgentPayload } from "@/components/sourcing-panel";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter,
  DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Checkbox } from "@/components/ui/checkbox";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type {
  AgentsView,
  CentralDisplayStatus,
  CentralKind,
  CentralRun,
  CentralView,
  DailyItemStatus,
  FriendAuto,
  OrchestrationAccount,
  OrchestrationView,
  StableModeView,
  TelegramConfig,
} from "@/lib/chat-client";
import {
  agentsGet,
  centralAccountDisplayStatus,
  centralCounts,
  centralGet,
  centralIsActive,
  centralPause,
  centralPauseAll,
  centralRestart,
  centralResume,
  centralResumeAll,
  centralRunDisplayStatus,
  centralStart,
  centralStop,
  centralStopAll,
  friendSettings,
  orchestrationGet,
  telegramConfig,
} from "@/lib/chat-client";
import { uncheckedCounts } from "@/lib/analysis-client";
import { isAgentDownError } from "@/lib/agent-error";
import { getMembersSettings, listAgentSources, setMembersCap, type AgentSource } from "@/lib/sourcing-client";
import { fmtDate } from "@/lib/format";
import { translate as tr } from "@/lib/i18n";
import { useStore } from "@/lib/store";

export const Route = createFileRoute("/all-accounts")({
  component: AllAccounts,
});

type CentralAction = "pause" | "resume" | "stop" | "restart";

function statusVariant(status: CentralDisplayStatus | "not-started") {
  switch (status) {
    case "running":
    case "started":
    case "done":
      return "success" as const;
    case "failed":
      return "destructive" as const;
    case "waiting":
    case "waiting-bitbrowser":
    case "waiting-admin":
    case "retrying":
    case "retrying-bitbrowser":
    case "paused":
    case "stopping":
    case "starting":
      return "warning" as const;
    default:
      return "neutral" as const;
  }
}

/** Clear, kind-specific control labels ("Pause sourcing", not just
 * "Pause"), so it is always obvious what a button will do. */
function controlLabel(kind: CentralKind, action: CentralAction): string {
  if (kind === "sourcing") {
    if (action === "pause") return tr("Pause sourcing");
    if (action === "resume") return tr("Resume sourcing");
    if (action === "stop") return tr("Stop sourcing");
    return tr("Restart sourcing");
  }
  if (kind === "scraping") {
    if (action === "pause") return tr("Pause scraping");
    if (action === "resume") return tr("Resume scraping");
    if (action === "stop") return tr("Stop scraping");
    return tr("Restart scraping");
  }
  if (kind === "members") {
    if (action === "pause") return tr("Pause scan members");
    if (action === "resume") return tr("Resume scan members");
    if (action === "stop") return tr("Stop scan members");
    return tr("Restart scan members");
  }
  if (action === "pause") return tr("Pause hunting");
  if (action === "resume") return tr("Resume hunting");
  if (action === "stop") return tr("Stop hunting");
  return tr("Restart hunting");
}

function inProgressLabel(kind: CentralKind): string {
  if (kind === "sourcing") return tr("Sourcing in progress");
  if (kind === "scraping") return tr("Scraping in progress");
  if (kind === "members") return tr("Scan members in progress");
  return tr("Hunting in progress");
}


/** Overall + per-account status of one central run, with the
 * Pause / Resume / Stop / clean-Restart controls for it. Pause and
 * Stop are shown for the whole time a run is queued, running or
 * waiting (e.g. for BitBrowser), not only while it is moving. */
function CentralRunPanel({
  kind,
  run,
  nameFor,
  controlBusy,
  onControl,
}: {
  kind: CentralKind;
  run?: CentralRun | undefined;
  nameFor: (accountId: string) => string;
  controlBusy: string | null;
  onControl: (kind: CentralKind, action: CentralAction) => void;
}) {
  if (!run) {
    return <p className="text-sm text-muted-foreground">{tr("No run yet.")}</p>;
  }
  const display = centralRunDisplayStatus(run);
  const active = centralIsActive(run);
  const counts = centralCounts(run);
  const accounts = [...(run.accounts ?? [])].sort(
    (a, b) => (a.queuePosition ?? 0) - (b.queuePosition ?? 0),
  );
  const busyAction = (action: CentralAction) => controlBusy === `${kind}:${action}`;
  const anyBusy = controlBusy !== null;
  const progress = run.progress ?? {
    checked: accounts.reduce((sum, a) => sum + (a.checked ?? 0), 0),
    found: accounts.reduce((sum, a) => sum + (a.found ?? 0), 0),
    target: accounts.reduce((sum, a) => sum + (a.target ?? 0), 0) || null,
    targetPerAccount: accounts.find((a) => a.target)?.target ?? null,
  };
  const scrapingProgress = {
    sourcesChecked:
      progress.sourcesChecked ??
      accounts.reduce((sum, a) => sum + (a.sourcesChecked ?? a.checked ?? 0), 0),
    sourcesTotal:
      progress.sourcesTotal ??
      (accounts.reduce((sum, a) => sum + (a.sourcesTotal ?? a.target ?? 0), 0) || null),
    postsScraped:
      progress.postsScraped ??
      accounts.reduce((sum, a) => sum + (a.postsScraped ?? a.found ?? 0), 0),
    postsTarget:
      progress.postsTarget ??
      (accounts.reduce((sum, a) => sum + (a.postsTarget ?? 0), 0) || null),
  };

  const huntingProgress = {
    peopleChecked:
      progress.peopleChecked ??
      accounts.reduce((sum, a) => sum + (a.peopleChecked ?? a.checked ?? 0), 0),
    peopleTotal:
      progress.peopleTotal ??
      (accounts.reduce((sum, a) => sum + (a.peopleTotal ?? a.target ?? 0), 0) || null),
    matchesFound:
      progress.matchesFound ??
      accounts.reduce((sum, a) => sum + (a.matchesFound ?? a.found ?? 0), 0),
    matchesTarget:
      progress.matchesTarget ??
      (accounts.reduce((sum, a) => sum + (a.matchesTarget ?? 0), 0) || null),
  };
  const accountProgress = (a: (typeof accounts)[number]) =>
    kind === "sourcing"
      ? `${a.checked ?? 0} checked · ${a.found ?? 0} found${a.target ? ` / target ${a.target}` : ""}`
      : kind === "scraping"
        ? `${a.sourcesChecked ?? a.checked ?? 0}/${a.sourcesTotal ?? a.target ?? "?"} sources · ${a.postsScraped ?? a.found ?? 0} posts`
        : kind === "members"
          ? `${a.sourcesChecked ?? 0}/${a.sourcesTotal ?? "?"} groups · ${a.peopleChecked ?? a.checked ?? 0} people read · ${a.matchesFound ?? a.found ?? 0} matches`
          : `${a.peopleChecked ?? a.checked ?? 0}/${a.peopleTotal ?? a.target ?? "?"} people checked · ${a.matchesFound ?? a.found ?? 0} matches`;
  const totalProgress =
    kind === "sourcing"
      ? `${progress.checked} checked, ${progress.found} found${progress.target ? ` · target ${progress.target} total (${progress.targetPerAccount ?? progress.target} per account)` : ""}`
      : kind === "scraping"
        ? `${scrapingProgress.sourcesChecked}/${scrapingProgress.sourcesTotal ?? "?"} sources checked · ${scrapingProgress.postsScraped} posts scraped${scrapingProgress.postsTarget ? ` · up to ${scrapingProgress.postsTarget} posts` : ""}`
        : kind === "members"
          ? `${scrapingProgress.sourcesChecked}/${scrapingProgress.sourcesTotal ?? "?"} groups scanned · ${huntingProgress.peopleChecked} people read · ${huntingProgress.matchesFound} matches`
          : `${huntingProgress.peopleChecked}/${huntingProgress.peopleTotal ?? "?"} people checked · ${huntingProgress.matchesFound} matches found${huntingProgress.matchesTarget ? ` · target ${huntingProgress.matchesTarget} matches` : ""}`;

  return (
    <div className="space-y-3 rounded-lg border p-3">
      <div className="rounded-md bg-muted/60 px-3 py-2 text-sm">
        <div className="font-medium">{tr("Total progress")}: {totalProgress}</div>
        <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 text-muted-foreground">
          {accounts.map((a) => (
            <span key={a.accountId}>
              {nameFor(a.accountId)}: {accountProgress(a)}
            </span>
          ))}
        </div>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-sm font-medium">{tr("Overall status")}</span>
        <Badge variant={statusVariant(display)}>{centralStatusLabel(display)}</Badge>
        <span className="text-sm text-muted-foreground">
          {tr("{done} done · {running} running · {waiting} waiting · {queued} queued · {failed} failed", {
            done: counts.done,
            running: counts.running,
            waiting: counts.waiting,
            queued: counts.queued,
            failed: counts.failed,
          })}
          {counts.stopped > 0 ? ` · ${counts.stopped} ${tr("Stopped")}` : ""}
          {counts.paused > 0 ? ` · ${counts.paused} ${tr("Paused")}` : ""}
          {counts.interrupted > 0 ? ` · ${counts.interrupted} ${tr("Interrupted")}` : ""}
        </span>
      </div>
      {run.phase === "waiting-next-round" && run.nextRoundAt && (
        <p className="text-sm text-muted-foreground">
          {tr("Waiting for the next round")} · {new Date(run.nextRoundAt).toLocaleString()}
        </p>
      )}
      {(run.currentAccountId || run.nextAccountId) && (
        <p className="text-sm text-muted-foreground">
          {run.currentAccountId &&
            tr("Current account: {name}", { name: nameFor(run.currentAccountId) })}
          {run.currentAccountId && run.nextAccountId ? " · " : ""}
          {run.nextAccountId && tr("Next account: {name}", { name: nameFor(run.nextAccountId) })}
        </p>
      )}
      {run.detail && <p className="text-sm text-muted-foreground">{run.detail}</p>}
      {run.mode === "natural" && (
        <p className="text-sm text-muted-foreground">
          {tr("Natural queue — accounts keep taking turns until you pause or stop it.")}
          {run.round != null && run.round > 0
            ? ` ${tr("Round {n}", { n: run.round })}${run.rounds ? ` / ${run.rounds}` : ""}`
            : ""}
        </p>
      )}
      {(display === "waiting-bitbrowser" || display === "retrying-bitbrowser") && (
        <p className="text-sm text-muted-foreground">
          {tr("Waiting for BitBrowser to become reachable — this is not a failure; it will retry by itself. You can pause or stop it here.")}
        </p>
      )}
      {display === "paused" && (
        <p className="text-sm text-muted-foreground">
          {tr("Paused — the queue is kept. Resume continues where it left off, or Stop ends this run.")}
        </p>
      )}
      {!active && (
        <p className="text-sm text-muted-foreground">
          {tr("Restart starts again cleanly from the first account with the last-used settings.")}
        </p>
      )}

      <div className="flex flex-wrap gap-2">
        {active && display !== "paused" && display !== "stopping" && (
          <Button
            variant="outline"
            size="sm"
            disabled={anyBusy}
            onClick={() => onControl(kind, "pause")}
          >
            <Pause /> {busyAction("pause") ? tr("Pausing…") : controlLabel(kind, "pause")}
          </Button>
        )}
        {active && display === "paused" && (
          <Button
            variant="outline"
            size="sm"
            disabled={anyBusy}
            onClick={() => onControl(kind, "resume")}
          >
            <Play /> {busyAction("resume") ? tr("Resuming…") : controlLabel(kind, "resume")}
          </Button>
        )}
        {active && display !== "stopping" && (
          <Button
            variant="destructive"
            size="sm"
            disabled={anyBusy}
            onClick={() => onControl(kind, "stop")}
          >
            <Square /> {busyAction("stop") ? tr("Stopping…") : controlLabel(kind, "stop")}
          </Button>
        )}
        {!active && (
          <Button
            variant="outline"
            size="sm"
            disabled={anyBusy}
            onClick={() => onControl(kind, "restart")}
          >
            <RotateCcw /> {busyAction("restart") ? tr("Restarting…") : controlLabel(kind, "restart")}
          </Button>
        )}
      </div>

      {accounts.length > 0 && (
        <ul className="space-y-1 text-sm">
          {accounts.map((a, i) => {
            const aDisplay = centralAccountDisplayStatus(a);
            return (
              <li key={a.accountId} className="flex flex-wrap items-center gap-2">
                <span className="font-medium">{nameFor(a.accountId)}</span>
                <Badge variant={statusVariant(aDisplay)}>{centralStatusLabel(aDisplay)}</Badge>
                {(aDisplay === "queued" || aDisplay.includes("waiting")) && (
                  <span className="text-muted-foreground">
                    #{a.queuePosition ?? i + 1} {tr("in queue")}
                  </span>
                )}
                {a.phase &&
                  !(aDisplay === "running" && ["queued", "running"].includes(a.phase)) && (
                    <span className="text-muted-foreground">{a.phase}</span>
                  )}
                {kind === "sourcing" && (
                  <span className="text-muted-foreground">
                    {tr("{checked} checked, {found} found", {
                      checked: a.checked ?? 0,
                      found: a.found ?? 0,
                    })}
                    {a.target ? ` / ${tr("target {target}", { target: a.target })}` : ""}
                  </span>
                )}
                {kind === "scraping" && (
                  <span className="text-muted-foreground">
                    {tr("{checked}/{total} sources checked · {posts} posts scraped", {
                      checked: a.sourcesChecked ?? a.checked ?? 0,
                      total: a.sourcesTotal ?? a.target ?? "?",
                      posts: a.postsScraped ?? a.found ?? 0,
                    })}
                    {a.postsTarget
                      ? ` · ${tr("up to {target} posts", { target: a.postsTarget })}`
                      : ""}
                  </span>
                )}
                {kind === "hunting" && (
                  <span className="text-muted-foreground">
                    {tr("{checked}/{total} people checked · {matches} matches", {
                      checked: a.peopleChecked ?? a.checked ?? 0,
                      total: a.peopleTotal ?? a.target ?? "?",
                      matches: a.matchesFound ?? a.found ?? 0,
                    })}
                  </span>
                )}
                {kind === "hunting" && a.runId && (a.matchesFound ?? a.found ?? 0) > 0 && (
                  <Link
                    to="/analysis/$runId"
                    params={{ runId: a.runId }}
                    search={{ account: a.accountId }}
                    className="font-semibold text-primary hover:underline"
                  >
                    {tr("View {n} matches", { n: a.matchesFound ?? a.found ?? 0 })}
                  </Link>
                )}
                {kind === "members" && (
                  <span className="text-muted-foreground">
                    {a.sourcesChecked ?? 0}/{a.sourcesTotal ?? "?"} {tr("groups scanned")} ·{" "}
                    {a.peopleChecked ?? a.checked ?? 0} {tr("people read")} ·{" "}
                    {a.matchesFound ?? a.found ?? 0} {tr("matches")}
                  </span>
                )}
                {a.detail &&
                  !["Running.", "Waiting its turn.", "queued"].includes(a.detail) && (
                    <span className="text-muted-foreground">{a.detail}</span>
                  )}
                {(a.attempt ?? a.attempts) != null && (a.attempt ?? a.attempts)! > 0 && (
                  <span className="text-muted-foreground">
                    {tr("Attempt {n}", { n: (a.attempt ?? a.attempts)! })}
                  </span>
                )}
                {a.retryAt && (
                  <span className="text-muted-foreground">
                    {tr("Next retry {time}", { time: fmtDate(a.retryAt) })}
                  </span>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {kind === "hunting" && huntingProgress.matchesFound > 0 && (
        <p className="text-sm text-muted-foreground">
          {tr(
            "The {n} matched people are listed per account in AI Analysis (View matches above). They are not added to Leads automatically — open the list and use Add to Leads for the people you want.",
            { n: huntingProgress.matchesFound },
          )}
        </p>
      )}
    </div>
  );
}

function isToday(iso: string | null | undefined): boolean {
  if (!iso) return false;
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return false;
  const now = new Date();
  return (
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate()
  );
}

function stateText(state: string | null | undefined): string {
  if (!state) return "";
  switch (state.toLowerCase()) {
    case "done":
    case "published":
    case "sent":
      return tr("Done");
    case "scheduled":
      return tr("Scheduled");
    case "pending":
      return tr("Pending");
    case "queued":
      return tr("Queued");
    case "waiting":
      return tr("Waiting");
    case "running":
      return tr("Running");
    case "paused":
      return tr("Paused");
    case "stopped":
      return tr("Stopped");
    case "failed":
    case "error":
      return tr("Failed");
    case "skipped":
      return tr("Skipped");
    case "interrupted":
      return tr("Interrupted");
    case "idle":
      return tr("idle");
    case "publishing":
      return tr("publishing");
    case "unconfirmed":
      return tr("Unconfirmed");
    case "on":
    case "enabled":
      return tr("On");
    case "off":
    case "disabled":
      return tr("Off");
    default:
      return state.replace(/[-_]+/g, " ");
  }
}

/** Today's unique post/story for one account: the agent's daily
 * status when it reports one, otherwise derived from stable mode's
 * last post/story times, otherwise honestly "Not reported yet". */
function dailyText(
  item: DailyItemStatus | null | undefined,
  stable: StableModeView | null | undefined,
  which: "post" | "story",
): string {
  if (item) {
    const parts = [stateText(item.status) || tr("Not reported yet")];
    if (item.unique === true) parts.push(tr("unique today"));
    if (item.unique === false) parts.push(tr("not unique today"));
    if (item.at) parts.push(fmtDate(item.at));
    if (item.detail) parts.push(item.detail);
    return parts.join(" · ");
  }
  if (stable) {
    const lastAt = which === "post" ? stable.lastPostAt : stable.lastStoryAt;
    const nextAt = which === "post" ? stable.nextPostAt : stable.nextStoryAt;
    if (isToday(lastAt)) return `${tr("Done today")} · ${fmtDate(lastAt)}`;
    if (!stable.enabled) return tr("Stable mode off");
    if (nextAt) return `${tr("Not yet today")} · ${tr("Next due")} ${fmtDate(nextAt)}`;
    return tr("Not yet today");
  }
  return tr("Not reported yet");
}

function outreachText(account: OrchestrationAccount | undefined): {
  strategy: string;
  friendRequests: string;
  priorityReplies: string;
  telegramReport: string;
} {
  const o = account?.outreach;
  const notReported = tr("Not reported yet");
  if (!o) {
    return {
      strategy: notReported,
      friendRequests: notReported,
      priorityReplies: notReported,
      telegramReport: notReported,
    };
  }
  const strategy =
    [o.strategy, stateText(o.state), o.detail].filter(Boolean).join(" · ") || notReported;
  const fr = o.friendRequests;
  const friendRequests = fr
    ? [
        stateText(fr.state),
        fr.sentToday != null
          ? fr.cap != null
            ? tr("{sent} of {cap} sent today", { sent: fr.sentToday, cap: fr.cap })
            : tr("{sent} sent today", { sent: fr.sentToday })
          : "",
        fr.queued != null && fr.queued > 0 ? tr("{n} queued", { n: fr.queued }) : "",
        fr.detail ?? "",
      ]
        .filter(Boolean)
        .join(" · ") || notReported
    : notReported;
  const pr = o.priorityReplies;
  const priorityReplies = pr
    ? [
        stateText(pr.state),
        pr.queued != null ? tr("{n} queued", { n: pr.queued }) : "",
        pr.waiting != null && pr.waiting > 0 ? tr("{n} waiting", { n: pr.waiting }) : "",
        pr.detail ?? "",
      ]
        .filter(Boolean)
        .join(" · ") || notReported
    : notReported;
  const tg = o.telegramReport;
  const telegramReport = tg
    ? [
        stateText(tg.state),
        tg.enabled == null ? "" : tg.enabled ? tr("On") : tr("Off"),
        tg.lastSentAt ? tr("Last sent {time}", { time: fmtDate(tg.lastSentAt) }) : "",
        tg.detail ?? "",
      ]
        .filter(Boolean)
        .join(" · ") || notReported
    : notReported;
  return { strategy, friendRequests, priorityReplies, telegramReport };
}

function AllAccounts() {
  const { state, setWorkingAsAll } = useStore();
  useEffect(() => { if (!state.workingAsAll) setWorkingAsAll(true); }, [state.workingAsAll, setWorkingAsAll]);
  const agentUrl = state.settings.agentUrl;
  const activeAccounts = state.accounts.filter((a) => a.status === "active"
    && !(state.staleAccountIds ?? []).includes(a.id));
  const visibleAccounts = state.accounts.filter((a) =>
    !(state.staleAccountIds ?? []).includes(a.id));
  const accountIds = activeAccounts.map((a) => a.id);
  const [agents, setAgents] = useState<AgentsView | null>(null);
  const [central, setCentral] = useState<CentralView>({});
  const [orchestration, setOrchestration] = useState<OrchestrationView | null>(null);
  const [friendAuto, setFriendAuto] = useState<FriendAuto | null>(null);
  const [telegram, setTelegram] = useState<TelegramConfig | null>(null);
  const [error, setError] = useState("");
  const busyErrorFailures = useRef(0);
  const [busy, setBusy] = useState<CentralKind | null>(null);
  const [controlBusy, setControlBusy] = useState<string | null>(null);
  const [note, setNote] = useState("");
  const agentUrlRef = useRef(agentUrl);
  agentUrlRef.current = agentUrl;

  const [sourcingOpen, setSourcingOpen] = useState(false);
  const [scanOpen, setScanOpen] = useState(false);
  const [scanQuery, setScanQuery] = useState("");
  const [scanLimit, setScanLimit] = useState("15");
  const [scanCap, setScanCap] = useState("30");
  const [peopleCounts, setPeopleCounts] = useState<
    Record<string, { sourced: number; aiChecked: number; fresh: number }>
  >({});

  const [scrapeLimit, setScrapeLimit] = useState("20");
  const [criteria, setCriteria] = useState("");
  const [quantity, setQuantity] = useState(String(state.settings.leadRules.defaultLeadsCount || 20));
  const [stopAt, setStopAt] = useState("");
  const [recheck, setRecheck] = useState(false);
  const [analysisSources, setAnalysisSources] = useState<Record<string, AgentSource[]>>({});
  const [selectedAnalysisSources, setSelectedAnalysisSources] = useState<Record<string, string[]>>({});
  const [analysisSourceCounts, setAnalysisSourceCounts] = useState<Record<string, { people: number; unchecked: number }>>({});

  const nameFor = (accountId: string) => {
    const a = state.accounts.find((x) => x.id === accountId);
    return a ? (a.facebookName ? `${a.name} · ${a.facebookName}` : a.name) : tr("Account");
  };

  const entryFor = (accountId: string) =>
    agents?.agents.find(
      (a) =>
        a.accountId === accountId ||
        (!a.accountId && a.role === "hub" && accountId === (state.defaultAccountId || state.activeAccountId)),
    );

  const refresh = async () => {
    const [a, c, o, f, t] = await Promise.all([
      agentsGet(agentUrlRef.current),
      centralGet(agentUrlRef.current),
      // Optional status sources: an older agent that does not serve
      // them yet must not break this page — the UI then shows
      // "Not reported yet" / the global settings it does have.
      orchestrationGet(agentUrlRef.current),
      friendSettings(agentUrlRef.current),
      telegramConfig(agentUrlRef.current),
    ]);
    if (a.ok) {
      busyErrorFailures.current = 0;
      setAgents(a.value);
      setError("");
    } else if (/agent is busy|did not answer|took too long|not answering/i.test(a.error)
      && !isAgentDownError(a.error)) {
      busyErrorFailures.current += 1;
      if (busyErrorFailures.current >= 3) setError(a.error);
    } else {
      busyErrorFailures.current = 0;
      setError(a.error);
    }
    if (c.ok) {
      setCentral(c.value);
      if (c.value.orchestration) setOrchestration(c.value.orchestration);
    }
    if (o.ok && Array.isArray(o.value.accounts)) setOrchestration(o.value);
    if (f.ok) setFriendAuto(f.value);
    if (t.ok) setTelegram(t.value);
  };

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 2500);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const accountIdsKey = accountIds.join(",");
  useEffect(() => {
    let off = false;
    const loadCounts = async () => {
      const ids = accountIdsKey ? accountIdsKey.split(",") : [];
      const entries = await Promise.all(
        ids.map(async (accountId) => {
          const r = await uncheckedCounts(agentUrlRef.current, accountId);
          if (!r.ok) return null;
          const values = Object.values(r.value.sources ?? {});
          const sourced = values.reduce((n, v) => n + (v.people ?? 0), 0);
          const fresh = values.reduce((n, v) => n + (v.unchecked ?? 0), 0);
          return [accountId, {
            sourced,
            aiChecked: Math.max(0, sourced - fresh),
            fresh,
          }] as const;
        }),
      );
      if (!off) {
        setPeopleCounts((prev) => ({
          ...prev,
          ...Object.fromEntries(entries.filter((e): e is NonNullable<typeof e> => e !== null)),
        }));
      }
    };
    void loadCounts();
    const timer = window.setInterval(() => void loadCounts(), 15000);
    return () => {
      off = true;
      window.clearInterval(timer);
    };
  }, [accountIdsKey]);

  useEffect(() => {
    let off = false;
    const ids = accountIdsKey ? accountIdsKey.split(",") : [];
    void Promise.all(ids.map(async (accountId) => {
      const [sourcesResult, countsResult] = await Promise.all([
        listAgentSources(agentUrlRef.current, accountId),
        uncheckedCounts(agentUrlRef.current, accountId),
      ]);
      const sources = sourcesResult.ok
        ? sourcesResult.value.sources.filter((x) => x.postCount > 0 || (x.peopleCount ?? 0) > 0)
        : [];
      return { accountId, sources, counts: countsResult.ok ? countsResult.value.sources : {} };
    })).then((rows) => {
      if (off) return;
      setAnalysisSources(Object.fromEntries(rows.map((r) => [r.accountId, r.sources])));
      setSelectedAnalysisSources((prev) => Object.fromEntries(rows.map((r) => [
        r.accountId,
        prev[r.accountId] ?? r.sources.map((x) => x.id),
      ])));
      setAnalysisSourceCounts(Object.assign({}, ...rows.map((r) => r.counts)));
    });
    return () => { off = true; };
  }, [accountIdsKey]);

  useEffect(() => {
    if (!scanOpen || accountIds.length === 0) return;
    void getMembersSettings(agentUrl, accountIds[0]!).then((r) => {
      if (r.ok) setScanCap(String(r.value.dailyCap));
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scanOpen]);

  const start = async (
    kindName: CentralKind,
    body: Record<string, unknown>,
  ): Promise<boolean> => {
    if (busy) return false;
    if (accountIds.length === 0) {
      setNote(tr("No active accounts."));
      return false;
    }
    setBusy(kindName);
    // Every Working-as-all button is one complete pass: every
    // account starts at the same time. AI Analysis applies the
    // one common query to each account's own selected data.
    const once = true;
    const r = await centralStart(agentUrl, kindName, {
      ...body,
      accountIds,
      mode: once ? "once" : "natural",
      natural: !once,
      continuous: !once,
      rounds: once ? 1 : 0,
      intervalSeconds: 3600,
      paceSeconds: 2,
      staggerSeconds: 2,
      dailyCap: once ? 0 : 6,
    });
    setBusy(null);
    if (r.ok) {
      if (Array.isArray(r.value.accounts)) {
        setCentral((prev) => ({ ...prev, [kindName]: r.value }));
      }
      setNote(tr("Started for all active accounts."));
      void refresh();
      return true;
    }
    setNote(r.error);
    return false;
  };

  const control = async (kindName: CentralKind, action: CentralAction) => {
    if (controlBusy) return;
    setControlBusy(`${kindName}:${action}`);
    const call =
      action === "pause"
        ? centralPause
        : action === "resume"
          ? centralResume
          : action === "stop"
            ? centralStop
            : centralRestart;
    const r = await call(agentUrl, kindName);
    setControlBusy(null);
    if (r.ok) {
      if (Array.isArray(r.value.accounts)) {
        setCentral((prev) => ({ ...prev, [kindName]: r.value }));
      }
      setNote(
        action === "pause"
          ? tr("Pause requested — the queue is kept.")
          : action === "resume"
            ? tr("Resumed.")
            : action === "stop"
              ? tr("Stop requested — no new account will be started.")
              : tr("Restarted cleanly from the first account."),
      );
      void refresh();
    } else {
      setNote(
        action === "pause"
          ? `${tr("Could not pause:")} ${r.error}`
          : action === "resume"
            ? `${tr("Could not resume:")} ${r.error}`
            : action === "stop"
              ? `${tr("Could not stop:")} ${r.error}`
              : `${tr("Could not restart:")} ${r.error}`,
      );
    }
  };

  const controlAll = async (action: "pause" | "resume" | "stop") => {
    if (controlBusy) return;
    setControlBusy(`all:${action}`);
    const r =
      action === "pause"
        ? await centralPauseAll(agentUrl)
        : action === "resume"
          ? await centralResumeAll(agentUrl)
          : await centralStopAll(agentUrl);
    setControlBusy(null);
    if (r.ok) {
      setCentral((prev) => ({ ...prev, ...r.value }));
      setNote(
        action === "pause"
          ? tr("Pause requested — the queue is kept.")
          : action === "resume"
            ? tr("Resumed.")
            : tr("Stop requested — no new account will be started."),
      );
      void refresh();
    } else {
      setNote(
        action === "pause"
          ? `${tr("Could not pause:")} ${r.error}`
          : action === "resume"
            ? `${tr("Could not resume:")} ${r.error}`
            : `${tr("Could not stop:")} ${r.error}`,
      );
    }
  };

  const startSourcingAll = (payload: AddSourceAgentPayload) =>
    start("sourcing", { ...payload });

  const startScanMembers = async () => {
    if (!scanQuery.trim()) {
      setNote(tr("Write who you are looking for first."));
      return;
    }
    const cap = Math.max(1, Math.min(200, Math.floor(Number(scanCap)) || 30));
    const limit = Math.max(1, Math.min(cap, Math.floor(Number(scanLimit)) || 15));
    await setMembersCap(agentUrl, cap);
    if (await start("members", { query: scanQuery.trim(), limit })) {
      setScanOpen(false);
    }
  };

  const startHunting = () => {
    if (criteria.trim().length < 5) {
      setNote(tr("Write who you are looking for."));
      return;
    }
    void start("hunting", {
      provider: state.settings.provider,
      model: state.settings.model.trim(),
      geminiKey: state.settings.geminiApiKey,
      ollamaUrl: state.settings.ollamaUrl,
      verifyModel: state.settings.verifyModel ?? "",
      excludeUrls: state.leads.map((l) => l.profileUrl),
      criteria: criteria.trim(),
      quantity: Math.max(1, Math.floor(Number(quantity)) || 20),
      ...(Math.floor(Number(stopAt)) >= 1 ? { stopAt: Math.floor(Number(stopAt)) } : {}),
      rescan: recheck,
      sourceIdsByAccount: Object.fromEntries(
        accountIds.map((accountId) => [accountId, selectedAnalysisSources[accountId] ?? []]),
      ),
    });
  };

  const startButton = (
    kindName: CentralKind,
    startLabel: string,
    onClick: () => void,
  ) => {
    const active = centralIsActive(central[kindName]);
    return (
      <Button onClick={onClick} disabled={busy !== null || active}>
        {busy === kindName
          ? tr("Starting…")
          : active
            ? inProgressLabel(kindName)
            : startLabel}
      </Button>
    );
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title={tr("Working as all")}
        description={tr("Control sourcing, scraping and hunting for every active account from one place.")}
      />
      {note && <p className="text-sm text-muted-foreground">{note}</p>}
      <CentralTopProgressStrip central={central} nameFor={nameFor} />
      {(["sourcing", "scraping", "members", "hunting"] as CentralKind[]).some((k) =>
        centralIsActive(central[k]),
      ) && (
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-sm font-medium">{tr("All central runs")}</span>
          <Button
            variant="outline"
            size="sm"
            disabled={controlBusy !== null}
            onClick={() => void controlAll("pause")}
          >
            <Pause /> {controlBusy === "all:pause" ? tr("Pausing…") : tr("Pause all")}
          </Button>
          <Button
            variant="outline"
            size="sm"
            disabled={controlBusy !== null}
            onClick={() => void controlAll("resume")}
          >
            <Play /> {controlBusy === "all:resume" ? tr("Resuming…") : tr("Resume all")}
          </Button>
          <Button
            variant="destructive"
            size="sm"
            disabled={controlBusy !== null}
            onClick={() => void controlAll("stop")}
          >
            <Square /> {controlBusy === "all:stop" ? tr("Stopping…") : tr("Stop all")}
          </Button>
        </div>
      )}
      {error && !agents && (
        <EmptyState title={tr(isAgentDownError(error) ? "Agent offline" : "Agent busy")}>{error}</EmptyState>
      )}

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Server /> {tr("All accounts")}
          </CardTitle>
          <CardDescription>
            {tr("Every account, its agent, current activity, stable mode and errors.")}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {visibleAccounts.length === 0 ? (
            <EmptyState title={tr("No accounts yet")} />
          ) : (
            <ul className="space-y-3">
              {visibleAccounts.map((account) => {
                const entry = entryFor(account.id);
                return (
                  <li key={account.id} className="rounded-lg border p-3">
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="min-w-0 flex-1 text-sm font-semibold">{nameFor(account.id)}</span>
                      <Badge variant={account.status === "active" ? "success" : "neutral"}>
                        {tr(account.status)}
                      </Badge>
                      {entry && (
                        <Badge variant={entry.status === "running" ? "success" : entry.status === "failed" ? "destructive" : "neutral"}>
                          {tr(entry.status)}
                        </Badge>
                      )}
                    </div>
                    <p className="mt-1 text-sm text-muted-foreground">
                      {entry
                        ? entry.activity.detail || entry.activity.state || tr("idle")
                        : tr("No agent linked yet — link this account's BitBrowser profile in Agent Control → BitBrowser, then its agent starts automatically.")}
                    </p>
                    <p className="mt-1 text-sm text-muted-foreground">
                      {peopleCounts[account.id]?.sourced ?? 0} {tr("sourced people")} ·{" "}
                      {peopleCounts[account.id]?.aiChecked ?? 0} {tr("AI checked")} ·{" "}
                      {peopleCounts[account.id]?.fresh ?? 0} {tr("new")}
                    </p>
                    {entry?.stableMode?.enabled && (
                      <p className="mt-1 text-sm text-muted-foreground">
                        {tr("Stable mode")} · {tr("Next due")} {fmtDate(entry.stableMode.nextDueAt)}
                        {entry.stableMode.nextDueKind ? ` (${entry.stableMode.nextDueKind})` : ""}
                      </p>
                    )}
                    {entry?.rest?.resting && (
                      <p className="mt-1 text-sm text-amber-500">
                        {tr("Account health")}: {entry.rest.text}
                      </p>
                    )}
                    {entry?.lastError && <p className="mt-1 text-sm text-destructive">{entry.lastError}</p>}
                  </li>
                );
              })}
            </ul>
          )}
          <p className="mt-3 text-sm text-muted-foreground">
            <Link to="/agents" className="font-semibold text-primary hover:underline">
              {tr("Agents")}
            </Link>{" "}
            {tr("page has stable mode, manual schedule, restart and stop controls.")}
          </p>
        </CardContent>
      </Card>

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <CalendarCheck /> {tr("Daily posts, stories and outreach")}
          </CardTitle>
          <CardDescription>
            {tr("Today's unique post and story, outreach strategy, friend requests, priority replies and Telegram report for each account. “Not reported yet” means the agent has not provided that status.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {visibleAccounts.length === 0 ? (
            <EmptyState title={tr("No accounts yet")} />
          ) : (
            <ul className="space-y-3">
              {visibleAccounts.map((account) => {
                const orch = orchestration?.accounts.find(
                  (a) => a.accountId === account.id,
                );
                const stable = entryFor(account.id)?.stableMode ?? orch?.stableMode;
                const outreach = outreachText(orch);
                return (
                  <li key={account.id} className="rounded-lg border p-3">
                    <p className="text-sm font-semibold">{nameFor(account.id)}</p>
                    <dl className="mt-2 grid gap-x-4 gap-y-1 text-sm sm:grid-cols-2">
                      <div className="flex flex-wrap gap-x-2">
                        <dt className="text-muted-foreground">{tr("Post today")}</dt>
                        <dd>{dailyText(orch?.daily?.post, stable, "post")}</dd>
                      </div>
                      <div className="flex flex-wrap gap-x-2">
                        <dt className="text-muted-foreground">{tr("Story today")}</dt>
                        <dd>{dailyText(orch?.daily?.story, stable, "story")}</dd>
                      </div>
                      <div className="flex flex-wrap gap-x-2">
                        <dt className="text-muted-foreground">{tr("Outreach strategy")}</dt>
                        <dd>{outreach.strategy}</dd>
                      </div>
                      <div className="flex flex-wrap gap-x-2">
                        <dt className="text-muted-foreground">{tr("Friend requests")}</dt>
                        <dd>{outreach.friendRequests}</dd>
                      </div>
                      <div className="flex flex-wrap gap-x-2">
                        <dt className="text-muted-foreground">{tr("Priority replies")}</dt>
                        <dd>{outreach.priorityReplies}</dd>
                      </div>
                      <div className="flex flex-wrap gap-x-2">
                        <dt className="text-muted-foreground">{tr("Telegram report")}</dt>
                        <dd>{outreach.telegramReport}</dd>
                      </div>
                    </dl>
                  </li>
                );
              })}
            </ul>
          )}
          {friendAuto && (
            <p className="text-sm text-muted-foreground">
              {tr("Friend requests (all accounts): sending {send}, accepting {accept}.", {
                send: friendAuto.send ? tr("On") : tr("Off"),
                accept: friendAuto.accept ? tr("On") : tr("Off"),
              })}
            </p>
          )}
          {telegram && (
            <p className="text-sm text-muted-foreground">
              {tr("Telegram report (all accounts): {state}, {configured}.", {
                state: telegram.enabled ? tr("On") : tr("Off"),
                configured: telegram.hasToken ? tr("configured") : tr("not configured"),
              })}
            </p>
          )}
        </CardContent>
      </Card>

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Database /> {tr("Data Sourcing")}
          </CardTitle>
          <CardDescription>
            {tr("Handle data sourcing for every active account from this page. Each button starts every account at the same time; inside one account, sources are handled one by one.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-end gap-3">
            <Button
              onClick={() => setSourcingOpen(true)}
              disabled={busy !== null || centralIsActive(central.sourcing)}
            >
              {busy === "sourcing"
                ? tr("Starting…")
                : centralIsActive(central.sourcing)
                  ? inProgressLabel("sourcing")
                  : tr("Data sourcing")}
            </Button>
            <div className="space-y-1.5">
              <Label htmlFor="central-scrape-limit">{tr("Posts per source")}</Label>
              <Input
                id="central-scrape-limit"
                className="w-32"
                type="number"
                min={1}
                max={100}
                value={scrapeLimit}
                onChange={(e) => setScrapeLimit(e.target.value)}
              />
            </div>
            <Button
              variant="secondary"
              onClick={() =>
                void start("scraping", {
                  limit: Math.max(1, Math.min(100, Math.floor(Number(scrapeLimit)) || 20)),
                  allSources: true,
                })
              }
              disabled={busy !== null || centralIsActive(central.scraping)}
            >
              {busy === "scraping"
                ? tr("Starting…")
                : centralIsActive(central.scraping)
                  ? inProgressLabel("scraping")
                  : tr("Scraping")}
            </Button>
            <Button
              variant="outline"
              onClick={() => setScanOpen(true)}
              disabled={busy !== null || centralIsActive(central.members)}
            >
              {busy === "members"
                ? tr("Starting…")
                : centralIsActive(central.members)
                  ? inProgressLabel("members")
                  : tr("Scan members")}
            </Button>
          </div>
          <CentralRunPanel
            kind="sourcing"
            run={central.sourcing}
            nameFor={nameFor}
            controlBusy={controlBusy}
            onControl={(k, a) => void control(k, a)}
          />
          <CentralRunPanel
            kind="scraping"
            run={central.scraping}
            nameFor={nameFor}
            controlBusy={controlBusy}
            onControl={(k, a) => void control(k, a)}
          />
          <CentralRunPanel
            kind="members"
            run={central.members}
            nameFor={nameFor}
            controlBusy={controlBusy}
            onControl={(k, a) => void control(k, a)}
          />
        </CardContent>
      </Card>

      <AddSourceDialog
        open={sourcingOpen}
        onOpenChange={setSourcingOpen}
        onStarted={() => void refresh()}
        allAccountIds={accountIds}
        onStartAll={startSourcingAll}
      />
      <Dialog open={scanOpen} onOpenChange={setScanOpen}>
        <DialogContent>
          <DialogHeader>
            <DialogTitle>{tr("Scan members")}</DialogTitle>
            <DialogDescription>
              {tr("Every account scans the members of all its groups one by one, at the same time as the other accounts.")}
            </DialogDescription>
          </DialogHeader>
          <div className="space-y-4">
            <div className="space-y-1.5">
              <Label htmlFor="central-scan-query">{tr("Who are you looking for?")}</Label>
              <Textarea
                id="central-scan-query"
                rows={3}
                value={scanQuery}
                onChange={(e) => setScanQuery(e.target.value)}
                placeholder={tr("e.g. People who want to grow or monetize a YouTube channel")}
              />
            </div>
            <div className="grid gap-3 sm:grid-cols-2">
              <div className="space-y-1.5">
                <Label htmlFor="central-scan-limit">{tr("People to read per group")}</Label>
                <Input
                  id="central-scan-limit"
                  type="number"
                  min={1}
                  max={200}
                  value={scanLimit}
                  onChange={(e) => setScanLimit(e.target.value)}
                />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="central-scan-cap">{tr("Daily limit per account")}</Label>
                <Input
                  id="central-scan-cap"
                  type="number"
                  min={1}
                  max={200}
                  value={scanCap}
                  onChange={(e) => setScanCap(e.target.value)}
                />
              </div>
            </div>
          </div>
          <DialogFooter>
            <Button variant="outline" onClick={() => setScanOpen(false)}>
              {tr("Cancel")}
            </Button>
            <Button onClick={() => void startScanMembers()} disabled={busy !== null}>
              {busy === "members" ? tr("Starting…") : tr("Start reading members")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <BrainCircuit /> {tr("AI Analysis")}
          </CardTitle>
          <CardDescription>
            {tr("Pick data, write who you're looking for, and the AI will read every post, comment, and reply to find them. The same common query starts for every account at the same time, on each account's own selected data.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-6 lg:grid-cols-3">
            <div className="space-y-3 lg:col-span-2">
              <div>
                <h3 className="text-base font-semibold">{tr("1. Which data?")}</h3>
                <p className="text-sm text-muted-foreground">{tr("Each account uses only its own groups/pages below.")}</p>
              </div>
              {activeAccounts.map((account) => {
                const sources = analysisSources[account.id] ?? [];
                const selected = selectedAnalysisSources[account.id] ?? [];
                return (
                  <div key={account.id} className="space-y-2 rounded-lg border p-3">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <p className="text-sm font-semibold">{nameFor(account.id)}</p>
                      <p className="text-xs text-muted-foreground">{sources.length} {tr("group/page with collected data")}</p>
                    </div>
                    {sources.length === 0 ? (
                      <p className="text-sm text-muted-foreground">{tr("No scraped posts yet")}</p>
                    ) : sources.map((source) => {
                      const on = selected.includes(source.id);
                      const count = analysisSourceCounts[source.id];
                      return (
                        <label key={source.id} className={`flex cursor-pointer items-center gap-3 rounded-lg border p-3 ${on ? "border-primary bg-accent/60" : "hover:bg-muted/50"}`}>
                          <Checkbox checked={on} onCheckedChange={() => setSelectedAnalysisSources((prev) => ({
                            ...prev,
                            [account.id]: on ? selected.filter((id) => id !== source.id) : [...selected, source.id],
                          }))} />
                          <span className="min-w-0 flex-1">
                            <span className="block truncate text-sm font-semibold">{source.name}</span>
                            <span className="block text-xs text-muted-foreground tabular">{source.postCount} {tr("posts scraped")}{(source.peopleCount ?? 0) > 0 ? ` · ${source.peopleCount} ${tr("people read")}` : ""}</span>
                            {count && <span className="mt-1.5 flex flex-wrap gap-1.5"><Badge variant="outline">{count.people} {tr("unique people")}</Badge><Badge variant="success">{count.people - count.unchecked} {tr("checked")}</Badge><Badge variant="warning">{count.unchecked} {tr("new (no analysis yet)")}</Badge></span>}
                          </span>
                        </label>
                      );
                    })}
                  </div>
                );
              })}
            </div>
            <div className="h-fit space-y-4">
              <div>
                <h3 className="text-base font-semibold">{tr("2. What are you looking for?")}</h3>
                <p className="text-sm text-muted-foreground">{tr("In your own words, e.g. “People looking for software to create YouTube videos”.")}</p>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="central-criteria">{tr("Who are you looking for?")}</Label>
                <Textarea id="central-criteria" rows={5} value={criteria} onChange={(e) => setCriteria(e.target.value)} placeholder={tr("e.g. People who need a software or tool to create YouTube videos faster and may pay for it.")} />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="central-quantity">{tr("How many people per account?")}</Label>
                <Input id="central-quantity" type="number" min={1} max={500} value={quantity} onChange={(e) => setQuantity(e.target.value)} />
                <p className="text-xs text-muted-foreground">{tr("All data is checked; the best of these go to Leads.")}</p>
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="central-stop-at">{tr("Stop after how many matches? (optional)")}</Label>
                <Input id="central-stop-at" type="number" min={1} value={stopAt} onChange={(e) => setStopAt(e.target.value)} placeholder={tr("empty = all data")} />
                <p className="text-xs text-muted-foreground">{tr("Once this many matches are found, the analysis stops and completes on its own.")}</p>
              </div>
              <label className="flex cursor-pointer items-start gap-3 rounded-lg border bg-muted/40 p-3 text-sm">
                <Checkbox checked={recheck} onCheckedChange={(v) => setRecheck(v === true)} />
                <span><span className="block font-semibold">{tr("Recheck people already checked for this query")}</span><span className="mt-0.5 block text-xs text-muted-foreground">{tr("Use this when a run says everyone was already checked and 0 were checked by AI.")}</span></span>
              </label>
              <div className="rounded-lg border bg-muted/40 p-3 text-sm">
                <p className="text-xs text-muted-foreground">{tr("AI model (from Configurations)")}</p>
                <p className="mt-0.5 font-semibold">{state.settings.provider === "ollama" ? "Ollama" : "Gemini"} · <span className="font-mono">{state.settings.model || "—"}</span></p>
              </div>
              {startButton("hunting", tr("Start a new analysis for all accounts"), startHunting)}
            </div>
          </div>
          <CentralRunPanel kind="hunting" run={central.hunting} nameFor={nameFor} controlBusy={controlBusy} onControl={(k, a) => void control(k, a)} />
        </CardContent>
      </Card>
    </div>
  );
}
