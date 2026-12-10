import { Loader2 } from "lucide-react";

import type {
  CentralDisplayStatus,
  CentralKind,
  CentralRun,
  CentralView,
} from "@/lib/chat-client";
import { centralAccountDisplayStatus, centralIsActive } from "@/lib/chat-client";
import { translate as tr } from "@/lib/i18n";

export function centralStatusLabel(status: CentralDisplayStatus | "not-started"): string {
  switch (status) {
    case "not-started":
      return tr("Not started");
    case "queued":
      return tr("Queued");
    case "starting":
      return tr("Starting");
    case "running":
    case "started":
      return tr("Running");
    case "waiting":
      return tr("Waiting");
    case "waiting-bitbrowser":
      return tr("Waiting for BitBrowser");
    case "waiting-admin":
      return tr("BitBrowser: run as administrator");
    case "retrying":
      return tr("Retrying");
    case "retrying-bitbrowser":
      return tr("Retrying BitBrowser connection");
    case "paused":
      return tr("Paused");
    case "stopping":
      return tr("Stopping");
    case "stopped":
      return tr("Stopped");
    case "done":
      return tr("Done");
    case "failed":
      return tr("Failed");
    case "skipped":
      return tr("Skipped");
    case "interrupted":
      return tr("Interrupted");
    default:
      return String(status).replace(/[-_]+/g, " ");
  }
}

/** The same live strip Data Sourcing shows at its top
 * ("Finding new groups/pages · 0 checked, 0 found · waiting in
 * the queue"), lifted to the top of All accounts for every active
 * central run, with total + per-account progress. */
export function CentralTopProgressStrip({
  central,
  nameFor,
}: {
  central: CentralView;
  nameFor: (accountId: string) => string;
}) {
  const kinds = (["sourcing", "scraping", "members", "hunting"] as CentralKind[]).filter(
    (kind) => centralIsActive(central[kind]),
  );
  if (kinds.length === 0) return null;
  const labelFor = (kind: CentralKind) =>
    kind === "sourcing"
      ? tr("Finding new groups/pages")
      : kind === "scraping"
        ? tr("Scraping posts")
        : kind === "members"
          ? tr("Scanning members")
          : tr("Finding people");
  const totalFor = (kind: CentralKind, run: CentralRun) => {
    const accounts = run.accounts ?? [];
    const progress = run.progress;
    if (kind === "sourcing") {
      const checked = progress?.checked ?? accounts.reduce((n, a) => n + (a.checked ?? 0), 0);
      const found = progress?.found ?? accounts.reduce((n, a) => n + (a.found ?? 0), 0);
      return `${checked} checked, ${found} found`;
    }
    if (kind === "scraping") {
      const checked =
        progress?.sourcesChecked ??
        accounts.reduce((n, a) => n + (a.sourcesChecked ?? a.checked ?? 0), 0);
      const total =
        progress?.sourcesTotal ??
        (accounts.reduce((n, a) => n + (a.sourcesTotal ?? a.target ?? 0), 0) || null);
      const posts =
        progress?.postsScraped ??
        accounts.reduce((n, a) => n + (a.postsScraped ?? a.found ?? 0), 0);
      return `${checked}/${total ?? "?"} sources checked · ${posts} posts scraped`;
    }
    if (kind === "members") {
      const sourcesChecked =
        progress?.sourcesChecked ??
        accounts.reduce((n, a) => n + (a.sourcesChecked ?? 0), 0);
      const sourcesTotal =
        progress?.sourcesTotal ??
        (accounts.reduce((n, a) => n + (a.sourcesTotal ?? 0), 0) || null);
      const people =
        progress?.peopleChecked ??
        accounts.reduce((n, a) => n + (a.peopleChecked ?? a.checked ?? 0), 0);
      const matches =
        progress?.matchesFound ??
        accounts.reduce((n, a) => n + (a.matchesFound ?? a.found ?? 0), 0);
      return `${sourcesChecked}/${sourcesTotal ?? "?"} groups scanned · ${people} people read · ${matches} matches`;
    }
    const checked =
      progress?.peopleChecked ??
      accounts.reduce((n, a) => n + (a.peopleChecked ?? a.checked ?? 0), 0);
    const total =
      progress?.peopleTotal ??
      (accounts.reduce((n, a) => n + (a.peopleTotal ?? a.target ?? 0), 0) || null);
    const matches =
      progress?.matchesFound ??
      accounts.reduce((n, a) => n + (a.matchesFound ?? a.found ?? 0), 0);
    return `${checked}/${total ?? "?"} people checked · ${matches} matches found`;
  };
  const accountFor = (kind: CentralKind, a: NonNullable<CentralRun["accounts"]>[number]) =>
    kind === "sourcing"
      ? `${a.checked ?? 0} checked, ${a.found ?? 0} found`
      : kind === "scraping"
        ? `${a.sourcesChecked ?? a.checked ?? 0}/${a.sourcesTotal ?? a.target ?? "?"} sources checked · ${a.postsScraped ?? a.found ?? 0} posts scraped`
        : kind === "members"
          ? `${a.sourcesChecked ?? 0}/${a.sourcesTotal ?? "?"} groups scanned · ${a.peopleChecked ?? a.checked ?? 0} people read · ${a.matchesFound ?? a.found ?? 0} matches`
          : `${a.peopleChecked ?? a.checked ?? 0}/${a.peopleTotal ?? a.target ?? "?"} people checked · ${a.matchesFound ?? a.found ?? 0} matches found`;

  return (
    <div className="space-y-2" data-testid="central-top-progress">
      {kinds.map((kind) => {
        const run = central[kind]!;
        const accounts = run.accounts ?? [];
        const waiting = accounts.some((a) =>
          ["queued", "waiting", "retrying", "starting"].includes(
            centralAccountDisplayStatus(a),
          ),
        );
        const anyRunning = accounts.some(
          (a) => centralAccountDisplayStatus(a) === "running",
        );
        const stripClass =
          kind === "sourcing"
            ? "border-emerald-500/70 bg-emerald-500/15 text-emerald-950 shadow-sm dark:text-emerald-50"
            : kind === "scraping"
              ? "border-sky-500/70 bg-sky-500/15 text-sky-950 shadow-sm dark:text-sky-50"
              : kind === "members"
                ? "border-amber-500/70 bg-amber-500/15 text-amber-950 shadow-sm dark:text-amber-50"
                : "border-violet-500/70 bg-violet-500/15 text-violet-950 shadow-sm dark:text-violet-50";
        return (
          <div
            key={kind}
            className={`rounded-md border-2 px-3 py-2 text-sm font-medium ${stripClass}`}
          >
            <div className="flex flex-wrap items-center gap-2">
              <Loader2 className="size-4 animate-spin" />
              <span className="font-semibold">{labelFor(kind)}</span>
              <span className="font-semibold">{totalFor(kind, run)}</span>
              {waiting && (
                <span className="text-muted-foreground">
                  {tr(anyRunning ? "· some waiting in the queue" : "· waiting in the queue")}
                </span>
              )}
            </div>
            <div className="mt-1 flex flex-wrap gap-x-4 gap-y-1 pl-6 opacity-90">
              {accounts.map((a) => (
                <span key={a.accountId}>
                  {nameFor(a.accountId)}: {accountFor(kind, a)} ·{" "}
                  {centralStatusLabel(centralAccountDisplayStatus(a))}
                  {kind === "scraping" &&
                    a.phase &&
                    !["scraping sources", "queued", "running"].includes(a.phase) &&
                    ` · ${a.phase}`}
                </span>
              ))}
            </div>
          </div>
        );
      })}
    </div>
  );
}

