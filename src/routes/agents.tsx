import { createFileRoute } from "@tanstack/react-router";
import { Play, RotateCcw, Server, Square } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { EmptyState, PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Switch } from "@/components/ui/switch";
import type { AgentEntry, AgentsView, StableModeView } from "@/lib/chat-client";
import {
  agentRestart,
  agentStop,
  agentsGet,
  agentsReconcile,
  stableModeGet,
  stableModeSave,
} from "@/lib/chat-client";
import { isAgentDownError } from "@/lib/agent-error";
import { fmtAgo, fmtDate } from "@/lib/format";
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

function toLocalInput(iso: string | null | undefined) {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const local = new Date(d.getTime() - d.getTimezoneOffset() * 60000);
  return local.toISOString().slice(0, 16);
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
  const busyViewFailures = useRef(0);
  const [runNote, setRunNote] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  // Stable mode per account: server status + local drafts. A dirty
  // draft (topic typed / switch flipped, not saved yet) is never
  // clobbered by the 10 s poll.
  const [stableByAccount, setStableByAccount] = useState<Record<string, StableModeView>>({});
  const [topicDrafts, setTopicDrafts] = useState<Record<string, string>>({});
  const [enabledDrafts, setEnabledDrafts] = useState<Record<string, boolean>>({});
  const [postDrafts, setPostDrafts] = useState<Record<string, string>>({});
  const [storyDrafts, setStoryDrafts] = useState<Record<string, string>>({});
  const dirtyStable = useRef<Record<string, boolean>>({});
  const fallbackAccountRef = useRef("");
  fallbackAccountRef.current = state.defaultAccountId || state.activeAccountId || "";
  const agentUrlRef = useRef(agentUrl);
  agentUrlRef.current = agentUrl;

  const mergeStable = (accountId: string, stable: StableModeView) => {
    setStableByAccount((prev) => ({ ...prev, [accountId]: stable }));
    if (!dirtyStable.current[accountId]) {
      setTopicDrafts((prev) => ({ ...prev, [accountId]: stable.topic }));
      setEnabledDrafts((prev) => ({ ...prev, [accountId]: stable.enabled }));
      setPostDrafts((prev) => ({
        ...prev,
        [accountId]: stable.manualPost ? toLocalInput(stable.nextPostAt) : "",
      }));
      setStoryDrafts((prev) => ({
        ...prev,
        [accountId]: stable.manualStory ? toLocalInput(stable.nextStoryAt) : "",
      }));
    }
  };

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
    const r = await agentsGet(agentUrlRef.current);
    if (r.ok) {
      busyViewFailures.current = 0;
      setView(r.value);
      setViewError(null);
      for (const entry of r.value.agents) {
        if (entry.accountId) {
          // Stable config is shared-DB/hub-served: read it directly
          // so the schedule form still works when a sidecar is down.
          const sr = await stableModeGet(agentUrlRef.current, entry.accountId);
          if (sr.ok) mergeStable(entry.accountId, sr.value);
          else if (entry.stableMode) mergeStable(entry.accountId, entry.stableMode);
        } else if (!entry.accountId && entry.role === "hub") {
          // Single-account / Chromium: the hub entry has no account
          // id — stable mode belongs to the default/active account.
          const fallback = fallbackAccountRef.current;
          if (fallback) {
            const sr = await stableModeGet(agentUrlRef.current, fallback);
            if (sr.ok) mergeStable(fallback, sr.value);
          }
        }
      }
    } else if (/agent is busy|did not answer|took too long|not answering/i.test(r.error)
      && !isAgentDownError(r.error)) {
      busyViewFailures.current += 1;
      if (busyViewFailures.current >= 3) setViewError(r.error);
    } else {
      busyViewFailures.current = 0;
      setView(null);
      setViewError(r.error);
    }
  };

  useEffect(() => {
    let cancelled = false;
    void refreshAgents();
    const timer = window.setInterval(() => {
      if (cancelled) return;
      void refreshAgents();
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
    run(`restart-${entry.accountId || state.defaultAccountId || state.activeAccountId}`, async () => {
      const r = await agentRestart(agentUrl, entry.accountId || state.defaultAccountId || state.activeAccountId);
      if (r.ok) {
        await refreshAgents();
        setRunNote(`${tr("Restarting")} ${displayName(entry.accountId || state.defaultAccountId || state.activeAccountId, entry.facebookName)}…`);
      } else {
        setRunNote(`${tr("Restart failed:")} ${r.error}`);
      }
    });

  const onStop = (entry: AgentEntry) =>
    run(`stop-${entry.accountId || state.defaultAccountId || state.activeAccountId}`, async () => {
      const r = await agentStop(agentUrl, entry.accountId || state.defaultAccountId || state.activeAccountId);
      if (r.ok) {
        await refreshAgents();
        setRunNote(`${tr("Stopped")} ${displayName(entry.accountId, entry.facebookName)}.`);
      } else {
        setRunNote(`${tr("Stop failed:")} ${r.error}`);
      }
    });

  const onSaveStable = (accountId: string) =>
    run(`stable-${accountId}`, async () => {
      // Entering manual times and pressing Save means "run this":
      // a new account still showing Off with an empty topic must
      // save (inheriting another account's topic), not silently
      // discard the schedule.
      const hasManualTime = Boolean(postDrafts[accountId] || storyDrafts[accountId]);
      const inheritedTopic = Object.entries(stableByAccount)
        .find(([id, s]) => id !== accountId && s.topic)?.[1].topic ?? "";
      const r = await stableModeSave(agentUrl, {
        accountId,
        enabled: hasManualTime
          ? true
          : enabledDrafts[accountId] ?? stableByAccount[accountId]?.enabled ?? false,
        topic: (topicDrafts[accountId] ?? stableByAccount[accountId]?.topic ?? "") || inheritedTopic,
        nextPostAt: postDrafts[accountId]
          ? new Date(postDrafts[accountId]).toISOString()
          : "",
        nextStoryAt: storyDrafts[accountId]
          ? new Date(storyDrafts[accountId]).toISOString()
          : "",
      });
      if (r.ok) {
        const wantedPost = postDrafts[accountId]
          ? new Date(postDrafts[accountId]).getTime() : null;
        const wantedStory = storyDrafts[accountId]
          ? new Date(storyDrafts[accountId]).getTime() : null;
        const savedPost = r.value.nextPostAt ? new Date(r.value.nextPostAt).getTime() : null;
        const savedStory = r.value.nextStoryAt ? new Date(r.value.nextStoryAt).getTime() : null;
        if (r.value.enabled && ((wantedPost !== null && savedPost !== wantedPost) ||
            (wantedStory !== null && savedStory !== wantedStory))) {
          setRunNote(`${tr("Could not save stable mode:")} ${tr("the agent returned a different time — please save again.")}`);
          return;
        }
        dirtyStable.current[accountId] = false;
        mergeStable(accountId, r.value);
        setRunNote(
          r.value.enabled
            ? `${tr("Saved")} — ${tr("Stable mode on for")} ${displayName(accountId)}${r.value.nextDueAt ? ` · ${tr("Next due")} ${fmtDate(r.value.nextDueAt)}` : ""}.`
            : `${tr("Stable mode off for")} ${displayName(accountId)}.`,
        );
      } else {
        setRunNote(`${tr("Could not save stable mode:")} ${r.error}`);
      }
    });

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
            {tr("Refreshes every 10 seconds. Restart and Stop work for every account and clear a stable-mode pause.")}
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
            <EmptyState title={tr(isAgentDownError(viewError) ? "Agent offline" : "Agent busy")}>
              {viewError} {isAgentDownError(viewError) && tr("Check the agent window (run-agent.bat) — if it is closed, start it again.")}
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
                <li key={entry.accountId || `hub-${state.defaultAccountId || state.activeAccountId}`} className="rounded-lg border p-3">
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
                  {(() => {
                    const effectiveId =
                      entry.accountId ||
                      (entry.role === "hub"
                        ? state.defaultAccountId || state.activeAccountId || ""
                        : "");
                    const stable = effectiveId ? stableByAccount[effectiveId] : undefined;
                    const enabled =
                      enabledDrafts[effectiveId] ?? stable?.enabled ?? false;
                    return (
                      <div className="mt-3 space-y-2 border-t pt-3">
                        <div className="flex flex-wrap items-center gap-2">
                          <Switch
                            id={`stable-${effectiveId || entry.role}`}
                            aria-label={`${tr("Stable mode for")} ${displayName(effectiveId, entry.facebookName)}`}
                            checked={enabled}
                            disabled={!effectiveId || busy !== null}
                            onCheckedChange={(on) => {
                              dirtyStable.current[effectiveId] = true;
                              setEnabledDrafts((prev) => ({ ...prev, [effectiveId]: on }));
                            }}
                          />
                          <Label htmlFor={`stable-${effectiveId || entry.role}`}>
                            {tr("Stable mode")}
                          </Label>
                          <span className="text-sm text-muted-foreground">
                            {stable?.enabled ? tr("On") : tr("Off")}
                            {stable ? ` · ${tr(stable.state)}` : ""}
                          </span>
                        </div>
                        {!effectiveId ? (
                          <p className="text-sm text-muted-foreground">
                            {tr("Create an account first — stable mode belongs to an account.")}
                          </p>
                        ) : (
                          <>
                            <div className="flex flex-wrap items-center gap-2">
                              <Input
                                aria-label={`${tr("Stable mode topic for")} ${displayName(effectiveId, entry.facebookName)}`}
                                className="min-w-52 flex-1"
                                placeholder={tr("Topic, e.g. stock market learning")}
                                value={topicDrafts[effectiveId] ?? stable?.topic ?? ""}
                                disabled={busy !== null}
                                onChange={(e) => {
                                  dirtyStable.current[effectiveId] = true;
                                  setTopicDrafts((prev) => ({
                                    ...prev,
                                    [effectiveId]: e.target.value,
                                  }));
                                }}
                              />
                              <Button
                                size="sm"
                                disabled={busy !== null}
                                onClick={() => onSaveStable(effectiveId)}
                              >
                                {busy === `stable-${effectiveId}` ? tr("Saving…") : tr("Save")}
                              </Button>
                            </div>
                            <div className="grid gap-2 sm:grid-cols-2">
                              <div className="space-y-1">
                                <Label htmlFor={`stable-post-${effectiveId}`}>
                                  {tr("Next post time (optional)")}
                                </Label>
                                <Input
                                  id={`stable-post-${effectiveId}`}
                                  type="datetime-local"
                                  value={postDrafts[effectiveId] ?? ""}
                                  disabled={busy !== null}
                                  onChange={(e) => {
                                    dirtyStable.current[effectiveId] = true;
                                    if (e.target.value) setEnabledDrafts((prev) => ({ ...prev, [effectiveId]: true }));
                                    setPostDrafts((prev) => ({
                                      ...prev,
                                      [effectiveId]: e.target.value,
                                    }));
                                  }}
                                />
                              </div>
                              <div className="space-y-1">
                                <Label htmlFor={`stable-story-${effectiveId}`}>
                                  {tr("Next story time (optional)")}
                                </Label>
                                <Input
                                  id={`stable-story-${effectiveId}`}
                                  type="datetime-local"
                                  value={storyDrafts[effectiveId] ?? ""}
                                  disabled={busy !== null}
                                  onChange={(e) => {
                                    dirtyStable.current[effectiveId] = true;
                                    if (e.target.value) setEnabledDrafts((prev) => ({ ...prev, [effectiveId]: true }));
                                    setStoryDrafts((prev) => ({
                                      ...prev,
                                      [effectiveId]: e.target.value,
                                    }));
                                  }}
                                />
                              </div>
                            </div>
                            <p className="text-sm text-muted-foreground">
                              {tr("Leave a time empty for automatic scheduling. The agent itself posts about this topic and updates stories — one post and one story a day, with an image.")}
                            </p>
                            {stable && (
                              <div className="flex flex-wrap gap-x-4 gap-y-1 text-sm text-muted-foreground">
                                {stable.enabled && stable.nextDueAt && (
                                  <span>
                                    {tr("Next due")}{" "}
                                    <span className="text-foreground">
                                      {fmtDate(stable.nextDueAt)}
                                      {stable.nextDueKind ? ` (${stable.nextDueKind})` : ""}
                                    </span>
                                  </span>
                                )}
                                <span>
                                  {tr("Last post")}{" "}
                                  <span className="text-foreground">{fmtDate(stable.lastPostAt)}</span>
                                </span>
                                <span>
                                  {tr("Last story")}{" "}
                                  <span className="text-foreground">{fmtDate(stable.lastStoryAt)}</span>
                                </span>
                              </div>
                            )}
                            {stable?.lastError && (
                              <p className="text-sm text-destructive">
                                {stable.lastErrorAt
                                  ? `${tr("Last error")} ${fmtDate(stable.lastErrorAt)}: ${stable.lastError}`
                                  : stable.lastError}
                              </p>
                            )}
                          </>
                        )}
                      </div>
                    );
                  })()}
                  {(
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
          {view && state.accounts
            .filter((a) => !(state.staleAccountIds ?? []).includes(a.id)
              && !view.agents.some((entry) => entry.accountId === a.id))
            .map((a) => (
              <p key={a.id} className="text-sm text-muted-foreground">
                <span className="font-semibold text-foreground">{displayName(a.id)}</span>{" "}
                {tr("— No agent linked yet. Link this account's BitBrowser profile in Agent Control → BitBrowser, then its agent starts automatically.")}
              </p>
            ))}
          {runNote && <p className="text-sm text-muted-foreground">{runNote}</p>}
        </CardContent>
      </Card>

    </div>
  );
}
