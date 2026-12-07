import { createFileRoute } from "@tanstack/react-router";
import { Play, RotateCcw, Server, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { EmptyState, PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import type { AgentEntry, AgentsView, SourcingRunAllProgress, SourcingRunAllView } from "@/lib/chat-client";
import {
  agentRestart,
  agentStop,
  agentsGet,
  agentsReconcile,
  sourcingRunAll,
  sourcingRunAllStatus,
  sourcingRunAllStop,
} from "@/lib/chat-client";
import { fmtAgo } from "@/lib/format";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

export const Route = createFileRoute("/agents")({
  component: Agents,
});

function statusBadgeVariant(status: AgentEntry["status"]) {
  switch (status) {
    case "running":
      return "success" as const;
    case "starting":
      return "warning" as const;
    case "failed":
      return "destructive" as const;
    case "stopped":
      return "neutral" as const;
  }
}

function statusLabel(status: AgentEntry["status"]) {
  switch (status) {
    case "running":
      return tr("Running");
    case "starting":
      return tr("Starting");
    case "failed":
      return tr("Problem");
    case "stopped":
      return tr("Stopped");
  }
}

function browserLabel(browser: AgentEntry["browser"]) {
  switch (browser) {
    case "alive":
      return tr("Alive");
    case "dead":
      return tr("Dead");
    case "not-started":
      return tr("Not started yet");
  }
}

function Agents() {
  const { state } = useStore();
  const agentUrl = state.settings.agentUrl;

  const [view, setView] = useState<AgentsView | null>(null);
  const [viewError, setViewError] = useState<string | null>(null);
  const [runView, setRunView] = useState<SourcingRunAllView | null>(null);
  const [runNote, setRunNote] = useState<string | null>(null);
  const [limit, setLimit] = useState(20);
  const [busy, setBusy] = useState<string | null>(null);

  // Whether a shared sourcing run is active — the run-all status
  // is only polled while one is running (plus once on mount, so a
  // run started before opening this page still shows up).
  const [runActive, setRunActive] = useState(false);
  const runActiveRef = useRef(false);
  runActiveRef.current = runActive;

  /** Account display name: the app's own store is authoritative
   * (the hub does not know display names) — store name +
   * Facebook name, falling back to the entry's Facebook name,
   * then the raw account id. */
  const displayName = (accountId: string, fallbackFacebookName = "") => {
    const account = state.accounts.find((a) => a.id === accountId);
    if (account) {
      return account.facebookName ? `${account.name} · ${account.facebookName}` : account.name;
    }
    return fallbackFacebookName || accountId;
  };

  const refreshAgents = async () => {
    const r = await agentsGet(agentUrl);
    if (r.ok) {
      setView(r.value);
      setViewError(null);
    } else {
      setView(null);
      setViewError(r.error);
    }
  };

  const refreshRunAll = async () => {
    const r = await sourcingRunAllStatus(agentUrl);
    if (r.ok) {
      setRunView(r.value);
      setRunActive(r.value.running);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void refreshAgents();
    void refreshRunAll();
    const timer = window.setInterval(() => {
      if (cancelled) return;
      void refreshAgents();
      if (runActiveRef.current) void refreshRunAll();
    }, 10000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
    };
    // Mount + 10 s poll, like Agent Control.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const run = async (key: string, fn: () => Promise<void>) => {
    if (busy) return;
    setBusy(key);
    try {
      await fn();
    } finally {
      setBusy(null);
    }
  };

  const onReconcile = () =>
    run("reconcile", async () => {
      const r = await agentsReconcile(agentUrl);
      if (r.ok) {
        setView(r.value);
        setViewError(null);
        setRunNote(tr("Starting all agents — watch the statuses turn to Running."));
      } else {
        setRunNote(`${tr("Could not start the agents:")} ${r.error}`);
      }
    });

  const onRestart = (entry: AgentEntry) =>
    run(`restart-${entry.accountId}`, async () => {
      const r = await agentRestart(agentUrl, entry.accountId);
      if (r.ok) {
        await refreshAgents();
        setRunNote(`${tr("Restarting")} ${displayName(entry.accountId, entry.facebookName)}…`);
      } else {
        setRunNote(`${tr("Restart failed:")} ${r.error}`);
      }
    });

  const onStop = (entry: AgentEntry) =>
    run(`stop-${entry.accountId}`, async () => {
      const r = await agentStop(agentUrl, entry.accountId);
      if (r.ok) {
        await refreshAgents();
        setRunNote(`${tr("Stopped")} ${displayName(entry.accountId, entry.facebookName)}.`);
      } else {
        setRunNote(`${tr("Stop failed:")} ${r.error}`);
      }
    });

  const onRunAll = () =>
    run("run-all", async () => {
      const clamped = Math.max(1, Math.min(100, Number.isFinite(limit) ? limit : 20));
      const r = await sourcingRunAll(agentUrl, clamped);
      if (r.ok) {
        setRunActive(true);
        setRunNote(
          r.value.agents.filter((a) => a.status === "started").length === r.value.agents.length
            ? tr("Sourcing started on every agent.")
            : tr("Sourcing started on some agents — see the per-agent results below."),
        );
        await refreshRunAll();
      } else {
        setRunNote(`${tr("Sourcing did not start:")} ${r.error}`);
      }
    });

  const onStopAll = () =>
    run("stop-all", async () => {
      const r = await sourcingRunAllStop(agentUrl);
      if (r.ok) {
        setRunView(r.value);
        setRunActive(r.value.running);
        setRunNote(tr("Stopping sourcing on every agent."));
      } else {
        setRunNote(`${tr("Stop failed:")} ${r.error}`);
      }
    });

  const runningSource = (p: SourcingRunAllProgress) =>
    p.syncAll.sources.find((s) => s.status === "running");

  return (
    <div className="space-y-6">
      <PageHeader
        title={tr("Agents")}
        description={tr("One agent per BitBrowser account — every account, what its agent is doing right now, and whether anything is wrong.")}
      />

      {/* Agents */}
      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Server /> {tr("Agents")}
          </CardTitle>
          <CardDescription>
            {tr("Refreshes every 10 seconds. The hub is the main agent process — it cannot be restarted or stopped from here.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {view && !view.multiAgent && (
            <p className="text-sm text-muted-foreground">
              {tr("Only one BitBrowser account is linked — add more in Agent Control → BitBrowser to run agents side by side.")}
            </p>
          )}
          <div className="flex flex-wrap gap-2">
            <Button onClick={onReconcile} disabled={busy !== null}>
              <Play /> {busy === "reconcile" ? tr("Starting…") : tr("Start all agents")}
            </Button>
          </div>

          {viewError && !view ? (
            <EmptyState title={tr("Agent offline")}>
              {viewError} {tr("Check the agent window (run-agent.bat) — if it is closed, start it again.")}
            </EmptyState>
          ) : !view ? (
            <EmptyState title={tr("Checking agents…")} />
          ) : view.agents.length === 0 ? (
            <EmptyState title={tr("No agents yet")}>
              {tr("No BitBrowser account is linked — link one in Agent Control → BitBrowser.")}
            </EmptyState>
          ) : (
            <ul className="space-y-3">
              {view.agents.map((entry) => (
                <li key={entry.accountId} className="rounded-lg border p-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="min-w-0 flex-1 text-sm font-semibold text-foreground">
                      {displayName(entry.accountId, entry.facebookName)}
                    </span>
                    <Badge variant={statusBadgeVariant(entry.status)}>
                      {statusLabel(entry.status)}
                    </Badge>
                    <Badge variant="neutral">
                      {entry.role === "hub" ? tr("Hub") : tr("Sidecar")}
                    </Badge>
                  </div>
                  <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-sm text-muted-foreground">
                    <span>
                      {tr("Profile")}{" "}
                      <span className="font-mono text-xs break-all text-foreground">
                        {entry.profileId ? entry.profileId.slice(0, 8) : "—"}
                      </span>
                    </span>
                    <span>
                      {tr("Port")} <span className="text-foreground">{entry.port}</span>
                    </span>
                    <span>
                      {tr("Browser")}{" "}
                      <span className="text-foreground">{browserLabel(entry.browser)}</span>
                    </span>
                    <span>
                      {tr("Sends today")} <span className="text-foreground">{entry.sendsToday}</span>
                    </span>
                    {entry.startedAt && (
                      <span>
                        {tr("Started")} {fmtAgo(entry.startedAt)}
                      </span>
                    )}
                  </div>
                  <p className="mt-1 text-sm text-foreground">
                    {entry.activity.detail || entry.activity.state || tr("idle")}
                  </p>
                  {entry.lastError && (
                    <p className="mt-1 text-sm text-destructive">{entry.lastError}</p>
                  )}
                  {entry.role === "sidecar" && (
                    <div className="mt-2 flex flex-wrap gap-2">
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => onRestart(entry)}
                        disabled={busy !== null}
                      >
                        <RotateCcw />{" "}
                        {busy === `restart-${entry.accountId}` ? tr("Restarting…") : tr("Restart")}
                      </Button>
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => onStop(entry)}
                        disabled={busy !== null}
                      >
                        <Square />{" "}
                        {busy === `stop-${entry.accountId}` ? tr("Stopping…") : tr("Stop")}
                      </Button>
                    </div>
                  )}
                </li>
              ))}
            </ul>
          )}
          {runNote && <p className="text-sm text-muted-foreground">{runNote}</p>}
        </CardContent>
      </Card>

      {/* Shared sourcing — the ONE dedicated place for common work */}
      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="text-base">{tr("Shared sourcing")}</CardTitle>
          <CardDescription>
            {tr("Sourcing runs on every agent at once, from here only. Chatting and AI analysis stay per-account and are not shared.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap items-end gap-2">
            <div className="space-y-1.5">
              <Label htmlFor="run-all-limit">{tr("Posts per source")}</Label>
              <Input
                id="run-all-limit"
                type="number"
                min={1}
                max={100}
                value={limit}
                onChange={(e) => setLimit(Number(e.target.value))}
                className="w-24"
              />
            </div>
            <Button onClick={onRunAll} disabled={busy !== null}>
              <Play /> {busy === "run-all" ? tr("Starting…") : tr("Run sourcing on all accounts")}
            </Button>
            <Button variant="outline" onClick={onStopAll} disabled={busy !== null || !runActive}>
              <Square /> {busy === "stop-all" ? tr("Stopping…") : tr("Stop all")}
            </Button>
          </div>

          {runView && runView.agents.length > 0 && (
            <div>
              <p className="text-sm font-medium text-foreground">{tr("Last run")}</p>
              <ul className="mt-1 space-y-1">
                {runView.agents.map((a) => (
                  <li key={a.accountId} className="text-sm text-muted-foreground">
                    {displayName(a.accountId)}{" "}
                    ·{" "}
                    {a.status === "started" ? (
                      <Badge variant="success">{tr("Started")}</Badge>
                    ) : (
                      <>
                        <Badge variant="destructive">{tr("Failed")}</Badge>{" "}
                        <span className="text-destructive">{a.detail}</span>
                      </>
                    )}
                  </li>
                ))}
              </ul>
            </div>
          )}

          {runView && runView.progress.length > 0 && runView.progress.some((p) => p.syncAll.total > 0) && (
            <div>
              <p className="text-sm font-medium text-foreground">{tr("Progress")}</p>
              <ul className="mt-1 space-y-2">
                {runView.progress.map((p) => {
                  const current = runningSource(p);
                  const newPosts = p.syncAll.sources.reduce((n, s) => n + s.newPosts, 0);
                  return (
                    <li key={p.accountId} className="rounded-lg border px-3 py-2 text-sm">
                      <span className="font-medium text-foreground">
                        {displayName(p.accountId)}
                      </span>{" "}
                      <span className="text-muted-foreground">
                        {p.syncAll.completed} / {p.syncAll.total}{" "}
                        {p.syncAll.running ? tr("running") : tr("done")}
                        {current ? ` · ${current.name}` : ""}
                        {newPosts > 0 ? ` · ${newPosts} ${tr("new posts")}` : ""}
                      </span>
                    </li>
                  );
                })}
              </ul>
            </div>
          )}
        </CardContent>
      </Card>
    </div>
  );
}
