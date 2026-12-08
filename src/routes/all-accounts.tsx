import { createFileRoute, Link } from "@tanstack/react-router";
import { BrainCircuit, Database, RefreshCw, Server } from "lucide-react";
import { useEffect, useRef, useState } from "react";

import { EmptyState, PageHeader } from "@/components/page-header";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { AgentsView, CentralKind, CentralRun, CentralView } from "@/lib/chat-client";
import { agentsGet, centralGet, centralStart } from "@/lib/chat-client";
import { fmtDate } from "@/lib/format";
import { translate as tr } from "@/lib/i18n";
import { useStore } from "@/lib/store";

export const Route = createFileRoute("/all-accounts")({
  component: AllAccounts,
});

function CentralStatus({
  run,
  nameFor,
}: {
  run?: CentralRun | undefined;
  nameFor: (accountId: string) => string;
}) {
  if (!run) return null;
  return (
    <ul className="space-y-1 text-sm">
      {run.accounts.map((a) => (
        <li key={a.accountId} className="flex flex-wrap items-center gap-2">
          <span className="font-medium">{nameFor(a.accountId)}</span>
          <Badge variant={a.status === "failed" ? "destructive" : a.status === "done" || a.status === "started" ? "success" : "neutral"}>
            {tr(a.status)}
          </Badge>
          {a.detail && <span className="text-muted-foreground">{a.detail}</span>}
        </li>
      ))}
    </ul>
  );
}

function AllAccounts() {
  const { state } = useStore();
  const agentUrl = state.settings.agentUrl;
  const activeAccounts = state.accounts.filter((a) => a.status === "active");
  const accountIds = activeAccounts.map((a) => a.id);
  const [agents, setAgents] = useState<AgentsView | null>(null);
  const [central, setCentral] = useState<CentralView>({});
  const [error, setError] = useState("");
  const [busy, setBusy] = useState<CentralKind | null>(null);
  const [note, setNote] = useState("");
  const agentUrlRef = useRef(agentUrl);
  agentUrlRef.current = agentUrl;

  // Central sourcing fields — same as Add source / Find with the agent.
  const [topic, setTopic] = useState("");
  const [country, setCountry] = useState("");
  const [qty, setQty] = useState("5");
  const [kind, setKind] = useState<"group" | "page" | "both">("group");
  const [join, setJoin] = useState(true);
  const [recheck, setRecheck] = useState(false);
  const [acceptQuiet, setAcceptQuiet] = useState(false);
  const [membersQuery, setMembersQuery] = useState("");

  const [scrapeLimit, setScrapeLimit] = useState("20");
  const [criteria, setCriteria] = useState("");
  const [quantity, setQuantity] = useState(String(state.settings.leadRules.defaultLeadsCount || 20));
  const [stopAt, setStopAt] = useState("");

  const nameFor = (accountId: string) => {
    const a = state.accounts.find((x) => x.id === accountId);
    return a ? (a.facebookName ? `${a.name} · ${a.facebookName}` : a.name) : accountId;
  };

  const refresh = async () => {
    const [a, c] = await Promise.all([
      agentsGet(agentUrlRef.current),
      centralGet(agentUrlRef.current),
    ]);
    if (a.ok) {
      setAgents(a.value);
      setError("");
    } else {
      setError(a.error);
    }
    if (c.ok) setCentral(c.value);
  };

  useEffect(() => {
    void refresh();
    const timer = window.setInterval(() => void refresh(), 5000);
    return () => window.clearInterval(timer);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  const start = async (kindName: CentralKind, body: Record<string, unknown>) => {
    if (busy) return;
    if (accountIds.length === 0) {
      setNote(tr("No active accounts."));
      return;
    }
    setBusy(kindName);
    const r = await centralStart(agentUrl, kindName, { ...body, accountIds });
    setBusy(null);
    if (r.ok) {
      setCentral((prev) => ({ ...prev, [kindName]: r.value }));
      setNote(tr("Started for all active accounts."));
      void refresh();
    } else {
      setNote(r.error);
    }
  };

  const startSourcing = () => {
    if (!topic.trim()) {
      setNote(tr("Enter a topic / category (e.g. stock market Pakistan)."));
      return;
    }
    const n = Math.floor(Number(qty));
    if (!Number.isFinite(n) || n < 1 || n > 50) {
      setNote(tr("Quantity must be between 1 and 50."));
      return;
    }
    if (acceptQuiet && !membersQuery.trim()) {
      setNote(tr("Write who you are looking for — the AI needs it to judge the members of quiet groups."));
      return;
    }
    void start("sourcing", {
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
    });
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
      rescan: false,
    });
  };

  return (
    <div className="space-y-6">
      <PageHeader
        title={tr("Working as all")}
        description={tr("Control sourcing, scraping and hunting for every active account from one place.")}
      />
      {note && <p className="text-sm text-muted-foreground">{note}</p>}
      {error && !agents && (
        <EmptyState title={tr("Agent offline")}>{error}</EmptyState>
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
          {state.accounts.length === 0 ? (
            <EmptyState title={tr("No accounts yet")} />
          ) : (
            <ul className="space-y-3">
              {state.accounts.map((account) => {
                const entry = agents?.agents.find(
                  (a) =>
                    a.accountId === account.id ||
                    (!a.accountId && a.role === "hub" && account.id === (state.defaultAccountId || state.activeAccountId)),
                );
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
                        : tr("No agent linked for this account.")}
                    </p>
                    {entry?.stableMode?.enabled && (
                      <p className="mt-1 text-sm text-muted-foreground">
                        {tr("Stable mode")} · {tr("Next due")} {fmtDate(entry.stableMode.nextDueAt)}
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
            <Database /> {tr("Sourcing for all accounts")}
          </CardTitle>
          <CardDescription>
            {tr("Find new groups/pages in every active account with the same settings.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="grid gap-4 md:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="central-topic">{tr("Category / topic")}</Label>
              <Input id="central-topic" value={topic} onChange={(e) => setTopic(e.target.value)} placeholder={tr("e.g. stock market Pakistan")} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="central-country">{tr("Country (optional)")}</Label>
              <Input id="central-country" value={country} onChange={(e) => setCountry(e.target.value)} placeholder={tr("e.g. Pakistan — leave empty for a general search")} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="central-qty">{tr("How many per account (1–50)")}</Label>
              <Input id="central-qty" type="number" min={1} max={50} value={qty} onChange={(e) => setQty(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label>{tr("What to look for")}</Label>
              <div className="flex flex-wrap gap-4 text-sm">
                {(["group", "page", "both"] as const).map((k) => (
                  <label key={k} className="flex items-center gap-1.5">
                    <input type="radio" name="central-kind" checked={kind === k} onChange={() => setKind(k)} />
                    {k === "group" ? tr("Groups") : k === "page" ? tr("Pages") : tr("Both")}
                  </label>
                ))}
              </div>
            </div>
          </div>
          <div className="space-y-1.5">
            <Label>{tr("When found")}</Label>
            <div className="space-y-1 text-sm">
              <label className="flex items-center gap-1.5">
                <input type="radio" name="central-join" checked={join} onChange={() => setJoin(true)} />
                {tr("Join groups / follow pages (and save in records)")}
              </label>
              <label className="flex items-center gap-1.5">
                <input type="radio" name="central-join" checked={!join} onChange={() => setJoin(false)} />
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
              <span>{tr("Also keep quiet groups (few posts or comments)")}</span>
            </label>
            <div className="space-y-1.5">
              <Label htmlFor="central-members-query">{tr("Who are you looking for? (used to judge members)")}</Label>
              <Textarea id="central-members-query" rows={2} value={membersQuery} onChange={(e) => setMembersQuery(e.target.value)} placeholder={tr("e.g. People who want to grow or monetize a YouTube channel")} />
            </div>
          </div>
          <p className="text-xs text-muted-foreground">
            {tr("Min comments")} {state.settings.sourcing.minComments}, {tr("min members")} {state.settings.sourcing.minMembers} {tr("(from Configurations).")}
          </p>
          <Button onClick={startSourcing} disabled={busy !== null || central.sourcing?.running}>
            {busy === "sourcing" || central.sourcing?.running ? tr("Starting…") : tr("Start sourcing for all accounts")}
          </Button>
          <CentralStatus run={central.sourcing} nameFor={nameFor} />
        </CardContent>
      </Card>

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <RefreshCw /> {tr("Scraping for all accounts")}
          </CardTitle>
          <CardDescription>
            {tr("Scrape joined groups/pages in every active account.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="max-w-xs space-y-1.5">
            <Label htmlFor="central-scrape-limit">{tr("Posts per source")}</Label>
            <Input id="central-scrape-limit" type="number" min={1} max={100} value={scrapeLimit} onChange={(e) => setScrapeLimit(e.target.value)} />
          </div>
          <Button
            onClick={() => void start("scraping", { limit: Math.max(1, Math.min(100, Math.floor(Number(scrapeLimit)) || 20)) })}
            disabled={busy !== null || central.scraping?.running}
          >
            {busy === "scraping" || central.scraping?.running ? tr("Starting…") : tr("Start scraping for all accounts")}
          </Button>
          <CentralStatus run={central.scraping} nameFor={nameFor} />
        </CardContent>
      </Card>

      <Card className="shadow-card">
        <CardHeader>
          <CardTitle className="flex items-center gap-2 text-base">
            <BrainCircuit /> {tr("Hunting for all accounts")}
          </CardTitle>
          <CardDescription>
            {tr("AI Analysis runs one account at a time in a queue, using each account's scraped sources and saved training when available.")}
          </CardDescription>
        </CardHeader>
        <CardContent className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="central-criteria">{tr("Who are you looking for?")}</Label>
            <Textarea id="central-criteria" rows={4} value={criteria} onChange={(e) => setCriteria(e.target.value)} placeholder={tr("e.g. People who need a software or tool to create YouTube videos faster and may pay for it.")} />
          </div>
          <div className="grid gap-4 md:grid-cols-2">
            <div className="space-y-1.5">
              <Label htmlFor="central-quantity">{tr("How many people per account?")}</Label>
              <Input id="central-quantity" type="number" min={1} max={500} value={quantity} onChange={(e) => setQuantity(e.target.value)} />
            </div>
            <div className="space-y-1.5">
              <Label htmlFor="central-stop-at">{tr("Stop after how many matches? (optional)")}</Label>
              <Input id="central-stop-at" type="number" min={1} value={stopAt} onChange={(e) => setStopAt(e.target.value)} placeholder={tr("empty = all data")} />
            </div>
          </div>
          <Button onClick={startHunting} disabled={busy !== null || central.hunting?.running}>
            {busy === "hunting" || central.hunting?.running ? tr("Starting…") : tr("Start hunting for all accounts")}
          </Button>
          <CentralStatus run={central.hunting} nameFor={nameFor} />
        </CardContent>
      </Card>
    </div>
  );
}
