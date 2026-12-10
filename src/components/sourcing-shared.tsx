import { Loader2, Square } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { isJobLive, listJobs, stopJob, type AgentJob } from "@/lib/sourcing-client";
import {
  centralGet,
  centralIsActive,
  type CentralView,
} from "@/lib/chat-client";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

/**
 * Polls the agent's /jobs. Returns the job that is running now (or
 * null) and the number of jobs that finished since mount, so pages
 * can reload their data when a job ends.
 */
export function useLiveJob(): {
  job: AgentJob | null;
  doneTick: number;
  online: boolean;
  refresh: () => void;
  finished: AgentJob | null;
  clearFinished: () => void;
} {
  const { state } = useStore();
  const agentUrl = state.settings.agentUrl;
  const [job, setJob] = useState<AgentJob | null>(null);
  const [doneTick, setDoneTick] = useState(0);
  const [online, setOnline] = useState(true);
  const [finished, setFinished] = useState<AgentJob | null>(null);
  const lastId = useRef<string | null>(null);
  const failures = useRef(0);

  const poll = useCallback(async () => {
    const r = await listJobs(agentUrl);
    if (!r.ok) {
      failures.current += 1;
      // A live scraping job proves the agent is running; one slow
      // or dropped poll must not flip the page to agent-down.
      if (!lastId.current && failures.current >= 3) setOnline(false);
      return;
    }
    failures.current = 0;
    setOnline(true);
    // Prefer the job that is running now over one waiting in the queue.
    const live =
      r.value.jobs.find((j) => j.status === "running" || j.status === "stop-requested") ??
      r.value.jobs.find((j) => isJobLive(j)) ??
      null;
    if (lastId.current && (!live || live.id !== lastId.current)) {
      setDoneTick((n) => n + 1);
      const ended = r.value.jobs.find((j) => j.id === lastId.current);
      // Kept in page memory only: a refresh clears it on purpose.
      if (ended && ended.kind === "collect") setFinished(ended);
    }
    lastId.current = live ? live.id : null;
    setJob(live);
  }, [agentUrl]);

  useEffect(() => {
    void poll();
    const t = window.setInterval(() => void poll(), 2500);
    return () => window.clearInterval(t);
  }, [poll]);

  return {
    job,
    doneTick,
    online,
    refresh: () => void poll(),
    finished,
    clearFinished: () => setFinished(null),
  };
}


/** Polls the central (Working as all) runs so Data Sourcing can
 * show the exact same total + per-account strip as All accounts
 * instead of one unlabeled single-job figure. Returns null when
 * not in Working as all or no central run is active. */
export function useCentralProgress(): CentralView | null {
  const { state } = useStore();
  const agentUrl = state.settings.agentUrl;
  const workingAsAll = state.workingAsAll === true;
  const [central, setCentral] = useState<CentralView | null>(null);

  useEffect(() => {
    if (!workingAsAll) {
      setCentral(null);
      return;
    }
    let off = false;
    const poll = async () => {
      const r = await centralGet(agentUrl);
      if (off) return;
      if (r.ok) {
        const view = r.value;
        const active = (["sourcing", "scraping", "members", "hunting"] as const).some(
          (kind) => centralIsActive(view[kind]),
        );
        setCentral(active ? view : null);
      }
      // A dropped poll keeps the last central figures; the strip
      // must not flicker back to the single-job banner.
    };
    void poll();
    const t = window.setInterval(() => void poll(), 2500);
    return () => {
      off = true;
      window.clearInterval(t);
    };
  }, [agentUrl, workingAsAll]);

  return central;
}

const KIND_LABEL: Record<string, string> = {
  collect: "Finding new groups/pages",
  scrape: "Scraping posts",
  sync: "Syncing posts",
  join: "Checking / joining a group",
  members: "Reading group members",
};

/** Real progress text: "5 / 23 posts · 312 comments". */
export function jobProgress(job: AgentJob): string {
  if (job.kind === "collect") return `${job.postsProcessed} checked, ${job.newPosts} found`;
  if (job.kind === "join") return "";
  if (job.kind === "members") return job.status === "queued" ? "" : `${job.postsProcessed} / ${job.postsTotal ?? 0} people · ${job.newPosts} match`;
  const total = job.postsTotal ?? 0;
  const posts = total > 0 ? `${job.postsProcessed} / ${total} posts` : `${job.postsProcessed} posts`;
  const comments = (job.commentsDone ?? 0) > 0 ? ` · ${job.commentsDone} comments` : "";
  return job.status === "queued" ? "" : posts + comments;
}

/** Banner for the running job, with a Stop button. Stop is routed
 * to the agent that owns this job's account and interrupts at the
 * next safe checkpoint (usually a few seconds); if a browser step
 * cannot interrupt, the job message says so plainly with recovery
 * guidance instead of sitting silently in "Stopping…". */
export function JobBanner({ job }: { job: AgentJob | null }) {
  const { state } = useStore();
  const scopeAccount = job?.accountId
    ? state.accounts.find((a) => a.id === job.accountId)
    : undefined;
  const scopeLabel = scopeAccount
    ? `${scopeAccount.name}${scopeAccount.facebookName ? ` · ${scopeAccount.facebookName}` : ""}`
    : null;
  const [busy, setBusy] = useState(false);
  if (!job) return null;
  const stopping = job.status === "stop-requested" || busy;
  const queued = job.status === "queued";
  const onStop = async () => {
    setBusy(true);
    const r = await stopJob(state.settings.agentUrl, job.id, job.accountId);
    if (!r.ok) {
      toast.error(r.error);
      setBusy(false);
    }
  };
  return (
    <div className="mx-6 mb-4 flex flex-wrap items-center justify-between gap-3 rounded-md border border-primary/30 bg-primary/5 px-3 py-2 text-sm">
      <div className="flex items-center gap-2">
        <Loader2 className="size-4 animate-spin text-primary" />
        <span className="font-medium">{KIND_LABEL[job.kind] ?? "The agent is working"}</span>
        {scopeLabel && (
          <span className="text-muted-foreground">{tr("for")} {scopeLabel}</span>
        )}
        <span className="text-muted-foreground">
          {jobProgress(job)}
        </span>
        {queued && <span className="text-muted-foreground">{tr("· waiting in the queue")}</span>}
        {stopping && !queued && (
          <span className="text-amber-600">
            {job.message ? `· ${job.message}` : tr("· stopping at the next safe point…")}
          </span>
        )}
      </div>
      <Button variant="outline" size="sm" disabled={stopping} onClick={onStop}>
        <Square className="size-3" /> {stopping ? "Stopping…" : "Stop"}
      </Button>
    </div>
  );
}
