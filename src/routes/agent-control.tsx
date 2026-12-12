import { createFileRoute } from "@tanstack/react-router";
import {
  Ban,
  Bot,
  Eye,
  EyeOff,
  Globe,
  LogIn,
  Play,
  RefreshCw,
  RotateCcw,
  Save,
  Square,
} from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { EmptyState, PageHeader } from "@/components/page-header";
import { AgentHelpCard } from "@/components/agent-help-card";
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
import type {
  AgentSessionState,
  AgentStatus,
  BitbrowserView,
  ChatResult,
  SessionCheckResult,
  SessionDiagnostic,
} from "@/lib/chat-client";
import { bitbrowserGet, bitbrowserSave } from "@/lib/chat-client";
import { isAgentDownError } from "@/lib/agent-error";
import { fmtAgo } from "@/lib/format";
import {
  dailyChatLimit,
  formatStageAge,
  sendStatusCaption,
} from "@/lib/leadhunter-service";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

export const Route = createFileRoute("/agent-control")({
  component: AgentControl,
});

/**
 * Plain-language verdict for a session state. The two verdicts the
 * user asked for are verbatim ("Session OK" / "Still empty —
 * restart the browser"); the hints say which button fixes it.
 */
function sessionVerdict(state: AgentSessionState): { title: string; hint: string } {
  switch (state) {
    case "ok":
      return { title: "Session OK", hint: "Facebook session is live — messages can be sent." };
    case "empty":
      return {
        title: "Still empty — restart the browser",
        hint: "The Messenger page is coming up blank. Click Relaunch browser, then Re-check session.",
      };
    case "logged_out":
      return {
        title: "Logged out",
        hint: "Click Sign in to Facebook (in Controls above) — a Chrome window will open; sign in yourself, then click Relaunch browser.",
      };
    case "checkpoint":
      return {
        title: "Checkpoint",
        hint: "Facebook asked for verification — check it in your own browser, then click Re-check session.",
      };
    case "blocked":
      return {
        title: "Blocked",
        hint: "Facebook has blocked it — wait a while, then Relaunch browser + Re-check session.",
      };
  }
}

function sessionBadgeVariant(state: AgentSessionState) {
  switch (state) {
    case "ok":
      return "success" as const;
    case "empty":
      return "destructive" as const;
    case "logged_out":
    case "checkpoint":
      return "warning" as const;
    case "blocked":
      return "danger" as const;
  }
}

function DiagnosticRow({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex flex-wrap items-baseline justify-between gap-2 border-b py-2 last:border-b-0">
      <span className="text-sm text-muted-foreground">{label}</span>
      <span className="text-sm font-medium text-foreground">{children}</span>
    </div>
  );
}

function AgentControl() {
  const {
    state,
    refreshAgentStatus,
    runAgentSessionCheck,
    relaunchAgentBrowser,
    reloadAgentMessenger,
    signInAgent,
    unwatchAgent,
    refreshAgentLogs,
    refreshChatLive,
    sendChatWatch,
    stopAllChatting,
  } = useStore();

  const [status, setStatus] = useState<AgentStatus | null>(null);
  const [statusError, setStatusError] = useState<string | null>(null);
  const busyStatusFailures = useRef(0);
  const [logs, setLogs] = useState<string[]>([]);
  const [checkResult, setCheckResult] = useState<ChatResult<SessionCheckResult> | null>(null);
  const [actionNote, setActionNote] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [nowMs, setNowMs] = useState(() => Date.now());

  // BitBrowser setup (loads once on mount — not on the 10 s poll,
  // so a closed BitBrowser is not re-probed constantly).
  const [bbView, setBbView] = useState<BitbrowserView | null>(null);
  const [bbError, setBbError] = useState<string | null>(null);
  const [bbBackend, setBbBackend] = useState<"chromium" | "bitbrowser">("chromium");
  const [bbApiUrl, setBbApiUrl] = useState("http://127.0.0.1:54345");
  // The Local API token is never returned by the agent, so this
  // field always starts empty: a saved token shows as a hint
  // (see the placeholder), and typing here replaces it on save.
  const [bbApiKey, setBbApiKey] = useState("");
  const [bbProfileIds, setBbProfileIds] = useState<Record<string, string>>({});
  const [bbNote, setBbNote] = useState<string | null>(null);
  const bbLoaded = useRef(false);
  const bbDirty = useRef(false);

  const account = state.accounts.find((a) => a.id === state.activeAccountId) ?? null;
  const cap = account ? dailyChatLimit(account, new Date().toISOString()) : 0;

  // Recent send stages: own messages that carry a stage trail.
  const stagedMessages = state.chatMessages
    .filter((m) => m.role === "agent" && m.sendStage)
    .sort((a, b) => (a.createdAt < b.createdAt ? 1 : -1))
    .slice(0, 8);

  const refreshAll = async () => {
    const s = await refreshAgentStatus();
    if (s.ok) {
      busyStatusFailures.current = 0;
      setStatus(s.value);
      setStatusError(null);
    } else if (/agent is busy|did not answer|took too long|not answering/i.test(s.error)
      && !isAgentDownError(s.error)) {
      // Transient busy status must not contradict Agents online.
      // Keep checking silently; only persistent failure is shown.
      busyStatusFailures.current += 1;
      if (busyStatusFailures.current >= 3) setStatusError(s.error);
    } else {
      busyStatusFailures.current = 0;
      if (isAgentDownError(s.error)) setStatus(null);
      setStatusError(s.error);
    }
    const l = await refreshAgentLogs();
    if (l.ok) setLogs(l.value.lines);
    await refreshChatLive();
  };

  useEffect(() => {
    let cancelled = false;
    void refreshAll();
    const timer = window.setInterval(() => {
      if (!cancelled) void refreshAll();
    }, 10000);
    const clock = window.setInterval(() => setNowMs(Date.now()), 1000);
    return () => {
      cancelled = true;
      window.clearInterval(timer);
      window.clearInterval(clock);
    };
    // Mount + 10 s poll, like the Inbox live poll.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const applyBbView = (view: BitbrowserView, force = false) => {
    setBbView(view);
    bbLoaded.current = true;
    // Never clobber a BT3 profile id typed while settings loaded.
    if (force || !bbDirty.current) {
      setBbBackend(view.backend);
      setBbApiUrl(view.apiUrl);
      setBbProfileIds({ ...view.profiles });
    }
  };

  const loadBitbrowser = async (refresh = false) => {
    const r = await bitbrowserGet(state.settings.agentUrl, refresh);
    if (r.ok) {
      applyBbView(r.value);
      setBbError(null);
      return true;
    }
    setBbError(r.error);
    return false;
  };

  useEffect(() => {
    let cancelled = false;
    let timer: number | undefined;
    const load = async () => {
      const ok = await loadBitbrowser();
      if (!cancelled && !ok) timer = window.setTimeout(() => void load(), 5000);
    };
    void load();
    return () => {
      cancelled = true;
      if (timer) window.clearTimeout(timer);
    };
    // Retry silently until settings load; form stays visible.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const onBbSave = () =>
    run("bb-save", async () => {
      const profiles: Record<string, string> = {};
      const accountIds = state.accounts.map((a) => a.id);
      for (const [accountId, profileId] of Object.entries(bbProfileIds)) {
        // Deleted / orphan accounts never go back into the mapping.
        if (!accountIds.includes(accountId)) continue;
        const id = profileId.trim();
        if (id) profiles[accountId] = id;
      }
      const r = await bitbrowserSave(state.settings.agentUrl, {
        // If settings never loaded, do not overwrite the saved
        // backend/address with form defaults while linking BT3.
        ...(bbLoaded.current
          ? { backend: bbBackend, apiUrl: bbApiUrl.trim() || "http://127.0.0.1:54345" }
          : {}),
        profiles,
        accountIds,
        ...(bbLoaded.current ? {} : { mergeProfiles: true }),
        // Only send the token when the user typed one — an empty
        // field leaves the stored token unchanged.
        ...(bbApiKey.trim() ? { apiKey: bbApiKey.trim() } : {}),
      });
      if (r.ok) {
        bbDirty.current = false;
        applyBbView(r.value, true);
        setBbApiKey("");
        // Newly mapped BT3: reconcile already spawns its sidecar;
        // arm watchers now instead of waiting for the next poll.
        void sendChatWatch();
        setBbNote(
          r.value.backend === "bitbrowser"
            ? "Saved — BitBrowser mode. It takes effect the next time the browser launches; a running session is not interrupted."
            : "Saved — back to the agent's own Chrome.",
        );
      } else {
        setBbNote(`Could not save: ${r.error}`);
      }
    });

  const onBbTest = () =>
    run("bb-test", async () => {
      const r = await bitbrowserGet(state.settings.agentUrl, true);
      if (r.ok) {
        applyBbView(r.value);
        setBbNote(
          r.value.available
            ? `Connected — BitBrowser answered and knows ${r.value.profileCount} profile${r.value.profileCount === 1 ? "" : "s"}.` +
                (r.value.profileCount === 0 && r.value.listError
                  ? ` But the profile list could not be read: ${r.value.listError}`
                  : "")
            : (r.value.availableError ?? "BitBrowser did not answer."),
        );
      } else {
        setBbNote(`Test failed: ${r.error}`);
      }
    });

  const run = async (key: string, fn: () => Promise<void>) => {
    if (busy) return;
    setBusy(key);
    setActionNote(null);
    try {
      await fn();
    } finally {
      setBusy(null);
    }
  };

  const onSignin = () =>
    run("signin", async () => {
      const r = await signInAgent();
      if (r.ok) {
        setActionNote(
          "Chrome window opened — sign in to Facebook yourself, then click Relaunch browser.",
        );
        await refreshAll();
      } else {
        setActionNote(`Sign-in window did not open: ${r.error}`);
      }
    });

  const onSessionCheck = () =>
    run("check", async () => {
      const r = await runAgentSessionCheck();
      setCheckResult(r);
      if (r.ok) {
        await refreshAll();
      } else {
        setActionNote(`Session check failed: ${r.error}`);
      }
    });

  const onReload = () =>
    run("reload", async () => {
      const r = await reloadAgentMessenger();
      if (r.ok) {
        setCheckResult({ ok: true, value: r.value });
        setActionNote(
          r.value.reloaded
            ? "Messenger page reloaded."
            : "Messenger page did not load — see the session verdict below.",
        );
        await refreshAll();
      } else {
        setActionNote(`Reload failed: ${r.error}`);
      }
    });

  const onRelaunch = () =>
    run("relaunch", async () => {
      const r = await relaunchAgentBrowser();
      if (r.ok) {
        setActionNote(
          `Browser relaunched (${r.value.browser}). Now click Re-check session — the session will be checked again.`,
        );
        await refreshAll();
      } else {
        setActionNote(`Relaunch failed: ${r.error}`);
      }
    });

  const onWatchToggle = () =>
    run("watch", async () => {
      if (status?.watching) {
        const r = await unwatchAgent();
        if (r.ok) {
          setActionNote("Watching stopped — no replies will be watched after the current check.");
          await refreshAll();
        } else {
          setActionNote(`Stop watching failed: ${r.error}`);
        }
      } else {
        const joined = await sendChatWatch();
        setActionNote(
          joined
            ? "Watching started — the agent will now wait for replies."
            : "Nothing to watch — there is no active chat, or the Gemini key is missing.",
        );
        await refreshAll();
      }
    });

  const onStopAll = () =>
    run("stop", async () => {
      const ok = await stopAllChatting();
      setActionNote(
        ok ? "All chatting stopped." : "Stop failed — check above whether the agent is running.",
      );
      await refreshAll();
    });

  const lastCheck = checkResult?.ok
    ? { state: checkResult.value.state, at: checkResult.value.at, detail: checkResult.value.detail }
    : status?.lastSessionCheck ?? null;
  const verdict = lastCheck ? sessionVerdict(lastCheck.state) : null;

  return (
    <div className="space-y-6">
      <PageHeader
        title={tr("Agent Control")}
        description={tr("The agent's status, session, and browser — everything from here. Anything the controls can't do is written clearly below.")}
      />

      <AgentHelpCard />

      {/* Status */}
      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Bot /> {tr("Agent status")}
          </CardTitle>
          <CardDescription>
            {tr("Refreshes every 10 seconds. The status check does not launch a browser — it only reports the status.")}
          </CardDescription>
        </CardHeader>
        <CardContent>
          {statusError && !status ? (
            <EmptyState title={tr(isAgentDownError(statusError) ? "Agent offline" : "Agent busy")}>
              {statusError} {isAgentDownError(statusError) && tr("Check the agent window (run-agent.bat) — if it is closed, start it again.")}
            </EmptyState>
          ) : !status ? (
            <EmptyState title={tr("Checking agent…")} />
          ) : (
            <div>
              <DiagnosticRow label={tr("Agent")}>
                <Badge variant="success">{tr("Online")}</Badge>
              </DiagnosticRow>
              <DiagnosticRow label={tr("Chrome profile")}>
                <span className="font-mono text-xs break-all">{status.profile}</span>{" "}
                <Badge variant={status.profileExists ? "success" : "destructive"}>
                  {status.profileExists ? "exists" : "missing"}
                </Badge>
              </DiagnosticRow>
              {status.rest?.resting && (
                <DiagnosticRow label={tr("Account health")}>
                  <span className="text-amber-500">
                    {status.rest.text}
                  </span>
                </DiagnosticRow>
              )}
              <DiagnosticRow label={tr("Browser window")}>
                {status.headed ? "Headed (visible window)" : "Headless (silent)"} ·{" "}
                <Badge
                  variant={
                    status.browser === "alive"
                      ? "success"
                      : status.browser === "dead"
                        ? "destructive"
                        : "neutral"
                  }
                >
                  {status.browser === "alive"
                    ? "Alive"
                    : status.browser === "dead"
                      ? "Dead"
                      : "Not started yet"}
                </Badge>
              </DiagnosticRow>
              <DiagnosticRow label={tr("Watching")}>
                {status.watching ? (
                  <>
                    <Badge variant="success">{tr("On")}</Badge> · {status.watchedThreads} {tr("thread")}
                    {status.watchedThreads === 1 ? "" : "s"}
                  </>
                ) : (
                  <Badge variant="neutral">{tr("Off")}</Badge>
                )}
              </DiagnosticRow>
              <DiagnosticRow label={tr("Send in flight")}>
                {status.chatStartBusy ? "Yes — a message is sending" : "No"}
              </DiagnosticRow>
              <DiagnosticRow label={tr("Session")}>
                {lastCheck ? (
                  <>
                    <Badge variant={sessionBadgeVariant(lastCheck.state)}>
                      {lastCheck.state === "ok"
                        ? "Session OK"
                        : lastCheck.state === "empty"
                          ? "Empty"
                          : lastCheck.state === "logged_out"
                            ? "Logged out"
                            : lastCheck.state === "checkpoint"
                              ? "Checkpoint"
                              : "Blocked"}
                    </Badge>{" "}
                    <span className="text-xs text-muted-foreground">
                      {tr("last check")} {fmtAgo(lastCheck.at)}
                    </span>
                  </>
                ) : (
                  "Not checked yet — click Re-check session."
                )}
              </DiagnosticRow>
              <DiagnosticRow label={tr("Sends today")}>
                {account
                  ? `${status.sendsToday} / ${cap} (cap, ${status.sendsTodayDate})`
                  : `${status.sendsToday} sent — no account selected, so no cap to show.`}
              </DiagnosticRow>
            </div>
          )}
        </CardContent>
      </Card>

      {/* Controls */}
      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="text-base">{tr("Controls")}</CardTitle>
          <CardDescription>
            {tr("Fix an empty session here too: first Re-check session, then Relaunch browser, then Re-check again.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="flex flex-wrap gap-2">
            <Button onClick={onSignin} disabled={busy !== null}>
              <LogIn /> {busy === "signin" ? "Opening…" : "Sign in to Facebook"}
            </Button>
            <Button onClick={onSessionCheck} disabled={busy !== null}>
              <RefreshCw /> {busy === "check" ? "Checking…" : "Re-check session"}
            </Button>
            <Button variant="outline" onClick={onReload} disabled={busy !== null}>
              <RotateCcw /> {busy === "reload" ? "Reloading…" : "Reload Messenger page"}
            </Button>
            <Button variant="outline" onClick={onRelaunch} disabled={busy !== null}>
              <Bot /> {busy === "relaunch" ? "Relaunching…" : "Relaunch browser"}
            </Button>
            <Button variant="outline" onClick={onWatchToggle} disabled={busy !== null || !account}>
              {status?.watching ? <EyeOff /> : <Eye />}{" "}
              {busy === "watch" ? "Working…" : status?.watching ? "Stop watching" : "Start watching"}
            </Button>
            <Button variant="destructive" onClick={onStopAll} disabled={busy !== null}>
              <Ban /> {busy === "stop" ? "Stopping…" : "Stop all chatting"}
            </Button>
          </div>

          {checkResult && !checkResult.ok && (
            <p className="text-sm text-destructive">{tr("Session check failed:")} {checkResult.error}</p>
          )}
          {verdict && (
            <div className="rounded-lg border p-3">
              <p className="text-sm font-semibold text-foreground">{verdict.title}</p>
              <p className="mt-0.5 text-sm text-muted-foreground">{verdict.hint}</p>
            </div>
          )}
          {actionNote && <p className="text-sm text-muted-foreground">{actionNote}</p>}

          <div className="rounded-lg border border-dashed p-3 text-sm text-muted-foreground">
            <p className="font-semibold text-foreground">{tr("What the UI can NOT do — nothing hidden:")}</p>
            <ul className="mt-1 list-disc space-y-1 pl-5">
              <li>
                {tr("You can't restart the agent process from here — it runs in a separate window (run-agent.bat). Press Ctrl+C in that window, then run run-agent.bat again.")}
              </li>
              <li>
                {tr("Sign in only once: click \"Sign in to Facebook\" — a Chrome window will open, sign in yourself. The session is saved in the agent's own profile (agent\\profiles); no other app's profile is used.")}
              </li>
            </ul>
          </div>
        </CardContent>
      </Card>

      {/* BitBrowser */}
      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <Globe /> {tr("BitBrowser")}
          </CardTitle>
          <CardDescription>
            {tr(
              "Run Facebook through BitBrowser profiles instead of the agent's own Chrome. Sign in to Facebook once in each BitBrowser profile window — the agent never asks for or stores a password. Switching browser takes effect the next time the browser launches.",
            )}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          {(
            <>
              {bbError && !bbView && (
                <p className="text-sm text-muted-foreground">
                  {tr("Settings are still loading — you can link a new account below and save; LeadHunter keeps retrying in the background.")}
                </p>
              )}
              <div className="grid gap-4 sm:grid-cols-2">
                <div className="space-y-1.5">
                  <Label htmlFor="bb-backend">{tr("Browser")}</Label>
                  <Select
                    value={bbBackend}
                    onValueChange={(v) => { bbDirty.current = true; setBbBackend(v as "chromium" | "bitbrowser"); }}
                  >
                    <SelectTrigger id="bb-backend">
                      <SelectValue />
                    </SelectTrigger>
                    <SelectContent>
                      <SelectItem value="chromium">
                        {tr("Chromium (agent's own Chrome)")}
                      </SelectItem>
                      <SelectItem value="bitbrowser">{tr("BitBrowser")}</SelectItem>
                    </SelectContent>
                  </Select>
                </div>
                <div className="space-y-1.5">
                  <Label htmlFor="bb-api-url">{tr("BitBrowser address")}</Label>
                  <Input
                    id="bb-api-url"
                    value={bbApiUrl}
                    onChange={(e) => { bbDirty.current = true; setBbApiUrl(e.target.value); }}
                    placeholder="http://127.0.0.1:54345"
                    className="font-mono text-sm"
                  />
                </div>
              </div>

              <div className="space-y-1.5">
                <Label htmlFor="bb-api-key">{tr("Local API token")}</Label>
                <Input
                  id="bb-api-key"
                  type="password"
                  value={bbApiKey}
                  onChange={(e) => setBbApiKey(e.target.value)}
                  placeholder={
                    bbView?.apiKeyConfigured
                      ? tr("Token saved — leave empty to keep it")
                      : tr("Paste the Local API token here")
                  }
                  className="font-mono text-sm"
                  autoComplete="off"
                />
                <p className="text-xs text-muted-foreground">
                  {tr(
                    "Only needed if BitBrowser asks for it: in BitBrowser go to Settings → Browser Settings → Local API, turn on Enable Authentication Control, copy the token and paste it here. The token is stored only on this PC in the agent settings and is never sent anywhere else.",
                  )}
                </p>
              </div>

              <div className="space-y-2">
                <p className="text-sm font-medium text-foreground">
                  {tr("Facebook accounts → BitBrowser profiles")}
                </p>
                {state.accounts.filter((a) => !(state.staleAccountIds ?? []).includes(a.id)).length === 0 ? (
                  <p className="text-sm text-muted-foreground">
                    {tr(
                      "No accounts yet — add an account first, then link it to a BitBrowser profile here.",
                    )}
                  </p>
                ) : (
                  state.accounts.filter((a) => !(state.staleAccountIds ?? []).includes(a.id)).map((a) => (
                    <div key={a.id} className="flex flex-wrap items-center gap-2">
                      <span className="min-w-0 flex-1 text-sm text-foreground">
                        {a.name}
                        {a.facebookName ? (
                          <span className="text-muted-foreground"> · {a.facebookName}</span>
                        ) : (
                          ""
                        )}
                      </span>
                      <Input
                        aria-label={`${tr("BitBrowser profile id for")} ${a.name}`}
                        value={bbProfileIds[a.id] ?? ""}
                        onChange={(e) => {
                          bbDirty.current = true;
                          setBbProfileIds((prev) => ({ ...prev, [a.id]: e.target.value }));
                        }}
                        placeholder={tr("BitBrowser profile id")}
                        className="w-64 max-w-full font-mono text-sm"
                      />
                    </div>
                  ))
                )}
                <p className="text-xs text-muted-foreground">
                  {tr(
                    "Paste the profile id from BitBrowser (open the profile list and copy its id). Leave it empty to unlink an account.",
                  )}
                </p>
              </div>

              <div className="flex flex-wrap items-center gap-2">
                <Button onClick={onBbSave} disabled={busy !== null}>
                  <Save /> {busy === "bb-save" ? "Saving…" : "Save BitBrowser settings"}
                </Button>
                <Button variant="outline" onClick={onBbTest} disabled={busy !== null}>
                  <RefreshCw /> {busy === "bb-test" ? "Testing…" : "Test connection"}
                </Button>
                <Badge variant={bbView?.available ? "success" : "neutral"}>
                  {bbView?.available
                    ? `Connected · ${bbView.profileCount} profile${bbView.profileCount === 1 ? "" : "s"} found`
                    : bbView ? "Not connected" : "Checking…"}
                </Badge>
              </div>

              {bbView && bbView.profilesFound.length > 0 && (
                <div>
                  <p className="text-sm text-muted-foreground">
                    {tr("Profiles BitBrowser knows about — copy an id above:")}
                  </p>
                  <div className="mt-1 flex flex-wrap gap-1.5">
                    {bbView.profilesFound.map((p) => (
                      <Badge key={p.id} variant="neutral" className="font-mono">
                        {p.name ? `${p.name} · ${p.id}` : p.id}
                      </Badge>
                    ))}
                  </div>
                </div>
              )}
              {bbView && !bbView.available && bbView.availableError && (
                <p className="text-sm text-destructive">{bbView.availableError}</p>
              )}
              {bbView?.available && bbView.profileCount === 0 && bbView.listError && (
                <p className="text-sm text-destructive">
                  {tr("BitBrowser answered, but its profile list could not be read:")}{" "}
                  {bbView.listError}
                </p>
              )}
              {bbNote && <p className="text-sm text-muted-foreground">{bbNote}</p>}
            </>
          )}
        </CardContent>
      </Card>

      {/* Diagnostics */}
      <div className="grid gap-6 lg:grid-cols-2">
        <Card className="shadow-card">
          <CardHeader>
            <CardTitle className="text-base">{tr("Last session check")}</CardTitle>
            <CardDescription>{tr("Detail — url, body_len, selectors.")}</CardDescription>
          </CardHeader>
          <CardContent>
            {!lastCheck ? (
              <EmptyState title={tr("No session check yet")}>
                {tr("Click Re-check session — the detail will appear here.")}
              </EmptyState>
            ) : (
              <SessionDetail detail={lastCheck.detail} at={lastCheck.at} />
            )}
          </CardContent>
        </Card>

        <Card className="shadow-card">
          <CardHeader>
            <CardTitle className="text-base">{tr("Recent send stages")}</CardTitle>
            <CardDescription>{tr("The latest status of your messages (the Inbox stages).")}</CardDescription>
          </CardHeader>
          <CardContent>
            {stagedMessages.length === 0 ? (
              <EmptyState title={tr("No sends with a stage yet")}>
                {tr("No message has been sent yet, or its stage has ended.")}
              </EmptyState>
            ) : (
              <ul className="space-y-2">
                {stagedMessages.map((m) => (
                  <li key={m.id} className="rounded-lg border px-3 py-2">
                    <p className="line-clamp-1 text-sm text-foreground">{m.text}</p>
                    <p className="mt-0.5 text-xs text-muted-foreground">
                      {sendStatusCaption(m, nowMs)}
                      {m.sendStageSince && formatStageAge(m.sendStageSince, nowMs)
                        ? ` · ${formatStageAge(m.sendStageSince, nowMs)}`
                        : ""}
                      {m.sendStageDetail ? ` — ${m.sendStageDetail}` : ""}
                    </p>
                  </li>
                ))}
              </ul>
            )}
          </CardContent>
        </Card>
      </div>

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="text-base">{tr("Agent logs")}</CardTitle>
          <CardDescription>{tr("Last ~50 lines (newest last). The full log is in the agent window.")}</CardDescription>
        </CardHeader>
        <CardContent>
          {logs.length === 0 ? (
            <EmptyState title={tr("No log lines yet")}>
              {tr("No lines from the agent yet — press a control or send a chat.")}
            </EmptyState>
          ) : (
            <pre className="max-h-80 overflow-auto rounded-lg bg-muted/60 p-3 font-mono text-xs whitespace-pre-wrap text-foreground">
              {logs.join("\n")}
            </pre>
          )}
        </CardContent>
      </Card>

      <div className="flex items-center gap-2 text-sm text-muted-foreground">
        <Play className="size-4" /> {tr("To start the agent: run run-agent.bat in the agent window.")}
        <Square className="ml-4 size-4" /> {tr("To stop it, press Ctrl+C in the same window.")}
      </div>
    </div>
  );
}

function SessionDetail({ detail, at }: { detail: SessionDiagnostic; at: string }) {
  return (
    <div>
      <DiagnosticRow label={tr("Checked")}>
        {fmtAgo(at)} · <span className="font-mono text-xs">{at}</span>
      </DiagnosticRow>
      <DiagnosticRow label={tr("URL")}>
        <span className="font-mono text-xs break-all">{detail.url}</span>
      </DiagnosticRow>
      <DiagnosticRow label={tr("Title")}>{detail.title || "—"}</DiagnosticRow>
      <DiagnosticRow label={tr("Body length")}>{detail.body_len}</DiagnosticRow>
      <DiagnosticRow label={tr("Links")}>{detail.links_count}</DiagnosticRow>
      <div className="pt-2">
        <p className="text-sm text-muted-foreground">{tr("Selectors (signs of a logged-in page):")}</p>
        <div className="mt-1 flex flex-wrap gap-1.5">
          {Object.entries(detail.selectors).map(([label, count]) => (
            <Badge key={label} variant={count === 0 || count === "error" ? "destructive" : "success"}>
              {label}={String(count)}
            </Badge>
          ))}
        </div>
      </div>
    </div>
  );
}
