import { Badge } from "@/components/ui/badge";
import type { AnalysisMatch, AnalysisSummary } from "@/lib/analysis-client";
import type { Lead } from "@/lib/types";
import { translate as tr } from "@/lib/i18n";

export const CRIT_KEY = "leadhunter:analysis-criteria";

export const readLS = (k: string, d: string) => {
  try {
    return window.localStorage.getItem(k) ?? d;
  } catch {
    return d;
  }
};
export const writeLS = (k: string, v: string) => {
  try {
    window.localStorage.setItem(k, v);
  } catch {
    /* storage can be blocked; the page works without it */
  }
};

export function toLead(m: AnalysisMatch, accountId: string, query = ""): Lead {
  // Preserve the match KIND end-to-end. A member/reactor wrote no
  // comment: mapping them to quoteWhere "comment" (the old code) made
  // the agent hunt for their nonexistent comment forever instead of
  // using the post's comment box, and quoting the scan reason as
  // their words broke the member prompt. Role wins over `where`
  // (legacy member matches carry where:"comment"); a reply stays a
  // reply. Lead.quoteWhere in types.ts still lists only
  // post|comment|reaction — widen it to include "member"|"reply"
  // (integration); the runtime value is already correct here.
  const kind =
    m.role === "member" ? "member"
    : m.role === "reactor" || m.where === "reaction" ? "reaction"
    : m.where === "post" || m.role === "poster" ? "post"
    : m.where === "reply" ? "reply"
    : "comment";
  const wroteNothing = kind === "member" || kind === "reaction";
  return {
    id: `lead-${crypto.randomUUID()}`,
    name: m.name,
    profileUrl: m.profileUrl,
    priority: "other",
    ...(m.category ? { category: m.category } : {}),
    reason: `Match ${m.score}% — ${m.reason}`,
    // Member: they wrote nothing — quotedComment stays empty and the
    // scan reason lives only in `reason` (background, never quoted
    // back as their words). Reaction: the quote is the POST text
    // they reacted to, which the reaction prompt frames as such.
    quotedComment: kind === "member" ? "" : m.quote,
    sourcePostId: `agent:${m.postId}`,
    sourcePostUrl: m.postUrl,
    sourcePostTitle: m.postTitle,
    accountId,
    status: "new",
    quoteWhere: kind as Exclude<Lead["quoteWhere"], undefined>,
    contextText: wroteNothing && kind === "member" ? "" : (m.reference?.postText || m.reference?.parentText || "").slice(0, 300),
    firstMessageState: "pending",
    ...(query ? { query } : {}),
    ...(!wroteNothing && (m.commentUrl || m.reference?.commentUrl) ? { commentUrl: (m.commentUrl || m.reference?.commentUrl) as string } : {}),
    ...(!wroteNothing && m.commentId ? { commentId: m.commentId } : {}),
  };
}

export function RunStatusBadge({ run }: { run: Pick<AnalysisSummary, "status" | "progress"> }) {
  switch (run.status) {
    case "running":
      return <Badge variant="info">{tr("Running")}</Badge>;
    case "stop-requested":
      return <Badge variant="warning">{tr("Stopping…")}</Badge>;
    case "stopped":
      return <Badge variant="warning">{tr("Stopped · You can resume")}</Badge>;
    case "failed":
      return <Badge variant="danger">{tr("Failed · You can resume")}</Badge>;
    default:
      return run.progress.partial ? (
        <Badge variant="neutral">{tr("Target reached · rest not checked")}</Badge>
      ) : (
        <Badge variant="success">{tr("Complete")}</Badge>
      );
  }
}

/** True when the record has unfinished work the user can continue. */
export const canResume = (run: Pick<AnalysisSummary, "status" | "progress">) =>
  run.status === "stopped" || run.status === "failed" || (run.status === "done" && !!run.progress.partial);

/** Same wording (ignoring case, spaces, trailing punctuation) = the same query. */
export const critKeyOf = (s: string) =>
  s.toLowerCase().replace(/\s+/g, " ").replace(/[\s.!?,;:]+$/g, "").trim();

export interface QueryGroup {
  key: string;
  criteria: string;
  /** newest first */
  runs: AnalysisSummary[];
  /** id of the newest run: used in the page address */
  id: string;
  live: boolean;
  best: number;
  sourceIds: string[];
}

export function groupRuns(runs: AnalysisSummary[]): QueryGroup[] {
  const map = new Map<string, AnalysisSummary[]>();
  for (const r of runs) {
    const k = critKeyOf(r.criteria);
    map.set(k, [...(map.get(k) ?? []), r]);
  }
  const out: QueryGroup[] = [];
  for (const [key, list] of map) {
    const sorted = [...list].sort((a, b) => b.createdAt.localeCompare(a.createdAt));
    const first = sorted[0];
    if (!first) continue;
    out.push({
      key,
      criteria: first.criteria,
      runs: sorted,
      id: first.id,
      live: sorted.some((r) => r.status === "running" || r.status === "stop-requested"),
      best: Math.max(...sorted.map((r) => r.matchCount)),
      sourceIds: [...new Set(sorted.flatMap((r) => r.sourceIds))],
    });
  }
  return out.sort((a, b) => (b.runs[0]?.createdAt ?? "").localeCompare(a.runs[0]?.createdAt ?? ""));
}
