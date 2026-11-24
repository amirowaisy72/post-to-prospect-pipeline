import { CheckCircle2, CircleDashed, Loader2, RefreshCw, Square, XCircle } from "lucide-react";
import { useCallback, useEffect, useRef, useState } from "react";
import { toast } from "sonner";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { useT } from "@/lib/i18n";
import { getSyncAll, startSyncAll, stopSyncAll, type SyncAllState } from "@/lib/sourcing-client";

const POSTS_PER_SOURCE = 20;

/** "Sync All": scrape every joined source, one after the other. Shows
 * "3/10 sources", a status per source and a Stop button. The run lives
 * on the agent, so leaving the page does not stop it. */
export function SyncAllButton({
  agentUrl,
  accountId,
  disabled,
  onProgress,
}: {
  agentUrl: string;
  accountId: string;
  /** True while another job runs (Sync All then waits in the queue anyway). */
  disabled?: boolean;
  /** Called when sources/posts changed so the page can reload. */
  onProgress?: () => void;
}) {
  const t = useT();
  const [st, setSt] = useState<SyncAllState | null>(null);
  const [busy, setBusy] = useState(false);
  const last = useRef({ completed: -1, running: false });

  const poll = useCallback(async () => {
    const r = await getSyncAll(agentUrl);
    if (!r.ok) return;
    setSt(r.value);
    if (r.value.completed !== last.current.completed || r.value.running !== last.current.running) {
      last.current = { completed: r.value.completed, running: r.value.running };
      onProgress?.();
    }
  }, [agentUrl, onProgress]);

  useEffect(() => {
    void poll();
    const timer = window.setInterval(() => void poll(), st?.running ? 2000 : 8000);
    return () => window.clearInterval(timer);
  }, [poll, st?.running]);

  const running = !!st?.running;

  const start = async () => {
    if (busy || running || !accountId) return;
    setBusy(true);
    const r = await startSyncAll(agentUrl, { accountId, limit: POSTS_PER_SOURCE });
    setBusy(false);
    if (!r.ok) {
      toast.error(r.error);
      return;
    }
    setSt(r.value);
    toast.success(t("Sync All started — {n} source(s), one by one", { n: r.value.total }));
  };

  const stop = async () => {
    const r = await stopSyncAll(agentUrl);
    if (r.ok) setSt(r.value);
    else toast.error(r.error);
  };

  const showList = !!st && st.total > 0 && (running || st.finishedAt);

  return (
    <div className="flex flex-col items-end gap-2">
      <div className="flex items-center gap-2">
        {running && (
          <Button variant="outline" onClick={() => void stop()} disabled={st?.stopRequested}>
            <Square className="size-3" /> {st?.stopRequested ? t("Stopping…") : t("Stop")}
          </Button>
        )}
        <Button onClick={() => void start()} disabled={!accountId || busy || running || disabled}>
          {running ? <Loader2 className="animate-spin" /> : <RefreshCw />}
          {running
            ? t("{done}/{total} sources", { done: Math.min(st!.index, st!.total), total: st!.total })
            : t("Sync All")}
        </Button>
      </div>
      {showList && st && (
        <ul className="w-full min-w-[260px] max-w-sm space-y-1 rounded-md border bg-muted/30 p-2 text-xs" aria-label={t("Sync All progress")}>
          {st.sources.map((s) => (
            <li key={s.id} className="flex items-center gap-2">
              {s.status === "done" ? (
                <CheckCircle2 className="size-3.5 shrink-0 text-success" />
              ) : s.status === "failed" ? (
                <XCircle className="size-3.5 shrink-0 text-destructive" />
              ) : s.status === "running" ? (
                <Loader2 className="size-3.5 shrink-0 animate-spin text-primary" />
              ) : (
                <CircleDashed className="size-3.5 shrink-0 text-muted-foreground" />
              )}
              <span className="min-w-0 flex-1 truncate font-medium">{s.name}</span>
              <span className="shrink-0 text-muted-foreground">
                {s.status === "done"
                  ? t("{n} new post(s)", { n: s.newPosts })
                  : s.status === "running"
                    ? s.message || t("working…")
                    : s.status === "failed"
                      ? t("failed")
                      : s.status === "pending"
                        ? t("waiting")
                        : t(s.status === "stopped" ? "stopped" : "skipped")}
              </span>
            </li>
          ))}
          {!running && st.finishedAt && (
            <li>
              <Badge variant="neutral">
                {t("Finished: {done} of {total} sources", { done: st.sources.filter((x) => x.status === "done").length, total: st.total })}
              </Badge>
            </li>
          )}
        </ul>
      )}
    </div>
  );
}
