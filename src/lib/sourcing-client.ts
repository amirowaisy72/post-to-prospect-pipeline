/**
 * Data Sourcing client: talks to the local agent (run-agent.bat) for
 * sources, scraped posts and the collect / scrape / sync / stop jobs.
 * Never throws: every call returns { ok, value } or { ok:false, error }.
 */
import { agentDownOrBusy, AGENT_DOWN } from "./agent-error";

export type SrcResult<T> = { ok: true; value: T } | { ok: false; error: string };

export interface AgentSource {
  id: string;
  name: string;
  type: "group" | "page" | "profile";
  url: string;
  memberCount: number | null;
  /** requested = join request sent (waiting for an admin); questions = needs YOUR answers. */
  status: "joined" | "not-joined" | "requested" | "following" | "questions";
  accountId: string;
  lastScrapedAt: string | null;
  postCount: number;
  /** People read from the group's member list (Data Sourcing "People"). */
  peopleCount?: number;
  peopleMatches?: number;
  /** What the AI judges members against. */
  membersQuery?: string;
  /** The questions the group asks before it accepts a member. */
  joinQuestions?: string[];
}

export interface PostSummary {
  id: string;
  accountId?: string;
  postUrl: string;
  author: { name: string; url: string };
  text: string;
  commentCount: number;
  replyCount: number;
  collectedAt: string | null;
  lastSyncedAt: string | null;
}

export interface FullReply {
  author: { name: string; url: string };
  text: string;
  postedAt: string | null;
  postedAtLabel: string;
  /** Facebook's own id of this comment/reply ('' for old records: re-sync). */
  commentId?: string;
  /** Exact link to this comment/reply on Facebook ('' for old records). */
  permalink?: string;
}
export interface FullComment extends FullReply {
  replies: FullReply[];
}
export interface FullPost {
  id: string;
  sourceId: string | null;
  accountId: string;
  postUrl: string;
  author: { name: string; url: string };
  text: string;
  comments: FullComment[];
  collectedAt: string | null;
  lastSyncedAt: string | null;
}

export interface RejectedSource {
  name: string;
  url: string;
  type: "group" | "page" | "profile";
  memberCount: number | null;
  why: string;
}

export interface AgentJob {
  result?: { rejected?: RejectedSource[] } | null;
  id: string;
  kind: "scrape" | "sync" | "collect" | "join" | "members";
  sourceId: string | null;
  postId: string | null;
  status: string;
  postsProcessed: number;
  newPosts: number;
  postsTotal?: number;
  commentsDone?: number;
  startedAt: string | null;
  finishedAt: string | null;
  error: string | null;
  message: string | null;
  accountId?: string;
}

export const isJobLive = (j: { status: string } | null | undefined) =>
  !!j && (j.status === "running" || j.status === "stop-requested" || j.status === "queued");

export interface SyncAllSource {
  id: string;
  name: string;
  type: "group" | "page" | "profile";
  status: "pending" | "running" | "done" | "failed" | "skipped" | "stopped";
  message: string;
  newPosts: number;
}

export interface SyncAllState {
  running: boolean;
  stopRequested: boolean;
  startedAt: string | null;
  finishedAt: string | null;
  total: number;
  /** 1-based position of the source being worked on. */
  index: number;
  /** Sources already finished (done, failed, skipped or stopped). */
  completed: number;
  sources: SyncAllSource[];
}

export const startSyncAll = (url: string, b: { accountId: string; limit: number }) =>
  call<SyncAllState>(url, "/sync-all", post(b));

export const getSyncAll = (url: string) => call<SyncAllState>(url, "/sync-all", undefined, 8000);

export const stopSyncAll = (url: string) => call<SyncAllState>(url, "/sync-all/stop", post({}));

const DOWN = AGENT_DOWN;

async function call<T>(
  agentUrl: string,
  path: string,
  init?: RequestInit,
  timeoutMs = 15000,
): Promise<SrcResult<T>> {
  const base = agentUrl.replace(/\/+$/, "");
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${base}${path}`, { ...init, signal: controller.signal });
    const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
    if (!res.ok) {
      const detail =
        data && typeof data["detail"] === "string" ? data["detail"] : `Agent error ${res.status}`;
      return { ok: false, error: detail };
    }
    return { ok: true, value: data as T };
  } catch (err) {
    const timedOut = err instanceof DOMException && err.name === "AbortError";
    if (timedOut) {
      return {
        ok: false,
        error: "The agent took too long to answer — it may still be working. Check Agents/Data Sourcing before retrying.",
      };
    }
    return { ok: false, error: await agentDownOrBusy(base, DOWN) };
  } finally {
    window.clearTimeout(timer);
  }
}

const post = (body: unknown): RequestInit => ({
  method: "POST",
  headers: { "Content-Type": "application/json" },
  body: JSON.stringify(body),
});

export const listAgentSources = (url: string, accountId: string) =>
  call<{ sources: AgentSource[] }>(url, `/sources?accountId=${encodeURIComponent(accountId)}`);

export const listSourcePosts = (url: string, sourceId: string, offset: number, limit: number) =>
  call<{ total: number; posts: PostSummary[] }>(
    url,
    `/sources/${encodeURIComponent(sourceId)}/posts?offset=${offset}&limit=${limit}`,
  );

export const getAgentPost = (url: string, postId: string) =>
  call<{ post: FullPost }>(url, `/posts/${encodeURIComponent(postId)}`);

export const addManualSource = (
  url: string,
  b: {
    accountId: string;
    name: string;
    url: string;
    memberCount: number | null;
    status?: "joined" | "not-joined";
  },
) => call<{ id: string }>(url, "/sources/manual", post(b));

export const removeSource = (url: string, sourceId: string, force = false) =>
  call<{ ok: boolean; left: boolean; detail: string }>(
    url,
    `/sources/${encodeURIComponent(sourceId)}/remove${force ? "?force=true" : ""}`,
    post({}),
    120000,
  );

export const startCollect = (
  url: string,
  b: {
    accountId: string;
    keyword: string;
    country: string;
    recheck: boolean;
    type: "group" | "page" | "profile" | "both" | "all";
    maxNew: number;
    join: boolean;
    minComments: number;
    minMembers: number;
    /** Keep quiet groups too (their members can be read later), judged by `membersQuery`. */
    acceptQuiet?: boolean;
    membersQuery?: string;
  },
) => call<{ jobId: string }>(url, "/collect-sources", post(b));

export const startScrape = async (
  url: string,
  b: { accountId: string; source: AgentSource; limit: number },
): Promise<SrcResult<{ jobId: string; starting?: boolean }>> => {
  const clickedAt = Date.now();
  const r = await call<{ jobId: string }>(
    url,
    "/scrape",
    post({
      accountId: b.accountId,
      sourceId: b.source.id,
      sourceUrl: b.source.url,
      sourceName: b.source.name,
      sourceType: b.source.type,
      limit: b.limit,
    }),
    45000,
  );
  if (r.ok || !/busy|too long/i.test(r.error)) return r;
  // The hub may accept the job while its response is lost/slow.
  // Reconcile against the shared job list instead of showing a
  // false agent-down error minutes before scraping appears.
  for (let i = 0; i < 45; i += 1) {
    const jobs = await call<{ jobs: AgentJob[] }>(url, "/jobs", undefined, 15000);
    if (jobs.ok) {
      const job = jobs.value.jobs.find(
        (j) =>
          j.kind === "scrape" &&
          j.sourceId === b.source.id &&
          (!j.accountId || j.accountId === b.accountId) &&
          (!j.startedAt || Date.parse(j.startedAt) >= clickedAt - 5000),
      );
      if (job) return { ok: true, value: { jobId: job.id, starting: true } };
    }
    await new Promise((resolve) => window.setTimeout(resolve, 2000));
  }
  return {
    ok: false,
    error: "Scraping is still starting — check Data Sourcing before retrying.",
  };
};

export const startSync = (
  url: string,
  b: { accountId: string; postId: string; postUrl: string },
) => call<{ jobId: string }>(url, "/sync", post(b));

/** "Sync All" of ONE source: re-sync every post of it (joined or not). */
export const startSyncSource = (url: string, b: { accountId: string; sourceId: string }) =>
  call<{ jobId: string }>(url, "/sync", post(b));

/** Join a group / follow a page through the agent. Answers are only used when YOU typed them. */
export const joinSource = (url: string, sourceId: string, b: { accountId: string; answers?: string[]; joinCap?: number }) =>
  call<{ jobId: string }>(url, `/sources/${encodeURIComponent(sourceId)}/join`, post(b));

export const stopJob = (url: string, jobId: string, accountId?: string) =>
  call<{ jobId: string; status: string; detail?: string }>(
    url, "/stop", post({ jobId, accountId: accountId ?? "" }));

export const listJobs = (url: string) => call<{ jobs: AgentJob[] }>(url, "/jobs", undefined, 15000);

/** Set a source's status by hand (when the agent cannot read it). */
export const setSourceStatus = (url: string, sourceId: string, status: "not-joined" | "requested" | "joined" | "following") =>
  call<{ ok: boolean; status: string }>(url, `/sources/${encodeURIComponent(sourceId)}/status`, post({ status }));

/** Make the agent open the group / page and read its real status. */
export const checkSourceStatus = (url: string, sourceId: string, accountId: string) =>
  call<{ jobId: string }>(url, `/sources/${encodeURIComponent(sourceId)}/check-status`, post({ accountId }));

// ---- Data Sourcing "People": read the members of a group (opt-in, capped, paced) ----
export interface MemberPerson {
  id: string;
  name: string;
  url: string;
  verdict: "match" | "maybe" | "no" | "none" | "";
  reason: string;
  text: string;
  scannedAt: string | null;
}

export const startMembersScan = (url: string, b: { accountId: string; sourceId: string; query: string; limit: number }) =>
  call<{ jobId: string }>(url, "/members/scan", post(b));

export const listSourceMembers = (url: string, sourceId: string, verdict: string, offset: number, limit: number) =>
  call<{ counts: { total: number; match: number; maybe: number }; people: MemberPerson[] }>(
    url,
    `/sources/${encodeURIComponent(sourceId)}/members?verdict=${encodeURIComponent(verdict)}&offset=${offset}&limit=${limit}`,
    undefined,
    15000,
  );

export const getMembersSettings = (url: string, accountId: string) =>
  call<{ dailyCap: number; scannedToday: number }>(url, `/members/settings?accountId=${encodeURIComponent(accountId)}`, undefined, 8000);

export const setMembersCap = (url: string, dailyCap: number) => call<{ dailyCap: number }>(url, "/members/settings", post({ dailyCap }), 8000);
