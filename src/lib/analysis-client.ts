/**
 * AI Analysis client: talks to the local agent (analysis_api.py).
 * Never throws: every call returns { ok, value } or { ok:false, error }.
 */
import { agentDownOrBusy } from "./agent-error";

export type AnResult<T> = { ok: true; value: T } | { ok: false; error: string };

export interface AnalysisProgress {
  stage?: string;
  message?: string;
  partial?: boolean;
  stopAt?: number;
  posts?: number;
  comments?: number;
  replies?: number;
  people?: number;
  trivial?: number;
  excluded?: number;
  reused?: number;
  toScreen?: number;
  backlog?: number;
  backlogDone?: number;
  screened?: number;
  candidates?: number;
  /** Phase 2 (indexed search): people the full-text search found. */
  searchHits?: number;
  /** People the AI judge will check (best first) / has checked. */
  toCheck?: number;
  checked?: number;
  /** People whose meaning is far from the query: skipped without AI. */
  unrelated?: number;
  judged?: number;
  matches?: number;
  failed?: number;
  lastError?: string;
  /** Two-stage judging: the strong model, a note when it is missing, and its counts. */
  verifyModel?: string;
  verifyNote?: string;
  prefiltered?: number;
  verified?: number;
  verifyRejected?: number;
  unverified?: number;
}

export interface AnalysisMatchReference {
  /** Who wrote what: the person, the post, the comment they replied to. */
  authorName?: string;
  postAuthor?: string;
  parentAuthor?: string;
  postText: string;
  itemText: string;
  itemKind: string;
  parentText: string;
  sourceName: string;
  postUrl: string;
  postTitle: string;
  /** Exact link of the quoted comment/post ('' for old records). */
  commentUrl?: string;
}

export interface AnalysisMatch {
  personKey: string;
  name: string;
  profileUrl: string;
  score: number;
  bonus: number;
  combined: number;
  role: "poster" | "commenter" | "reactor" | "member";
  reason: string;
  quote: string;
  where: "post" | "comment" | "reply" | "reaction";
  postId: string;
  postUrl: string;
  postTitle: string;
  /** Exact link of the comment/post behind this match ('' for old records: re-sync). */
  commentUrl?: string;
  /** Facebook id of the matched comment / reply. */
  commentId?: string;
  lastActiveAt: string | null;
  activityCount: number;
  /** Category tag from the query's training (e.g. "beginner"). */
  category?: string;
  /** Full reference behind this match, so the pick can be verified. */
  reference?: AnalysisMatchReference;
  /** When this person was first found as a match (ISO). */
  foundAt?: string;
  /** The strong model that confirmed this match ('' = analysis model only). */
  verifiedBy?: string;
  /** seeker / helper / provider / chatter. */
  who?: string;
  /** Rejected cards: who said no. */
  rejectedBy?: "second-check" | "audit" | "you";
}

export type RunStatus = "running" | "stop-requested" | "done" | "stopped" | "failed";

export interface AnalysisSummary {
  id: string;
  accountId: string;
  status: RunStatus;
  createdAt: string;
  finishedAt: string | null;
  criteria: string;
  quantity: number;
  provider: string;
  model: string;
  sourceIds: string[];
  progress: AnalysisProgress;
  error: string | null;
  matchCount: number;
  rejectedCount?: number;
  live: boolean;
  /** only on overlap results */
  similarity?: number;
  sameData?: boolean;
}

export interface AnalysisRun extends AnalysisSummary {
  /** Refused by the second check, an audit of this query, or you. */
  rejected?: AnalysisMatch[];
  matches: AnalysisMatch[];
}

export const isRunLive = (r: { status: string } | null | undefined) =>
  !!r && (r.status === "running" || r.status === "stop-requested");

export interface Overlap {
  posts: number;
  comments: number;
  replies: number;
  people: number;
  noLink: number;
  inLeads: number;
  empty: number;
  neverChecked: number;
  alreadyForQuery: number;
  pendingForQuery: number | null;
  runs: AnalysisSummary[];
}

export interface SourceAnalysis {
  sourceId: string;
  name: string;
  posts: number;
  comments: number;
  replies: number;
  people: number;
  checkable: number;
  unchecked: number;
  checked: number;
  runs: (AnalysisSummary & { matchesHere: number; pendingHere: number; checkedHere: number })[];
}

export interface TrainingRule {
  question: string;
  answer: string;
}

/** Per-query training: the answers collected before an analysis runs. */
export interface Training {
  rules: TrainingRule[];
  categories: string[];
}

export interface GetTrainingResult {
  found: boolean;
  criteria: string;
  rules: TrainingRule[];
  categories: string[];
  updated_at: string | null;
}

export interface ClarifyQuestion {
  id: string;
  text: string;
}

export interface ClarifyQuestionsResult {
  questions: ClarifyQuestion[];
  sample: { people: number; posts: number; comments: number };
}

export interface ChatAnalysisResult {
  reply: string;
  error: string;
}

export interface AnalysisSettings {
  provider: string;
  model: string;
  geminiKey: string;
  ollamaUrl: string;
  excludeUrls: string[];
  verifyModel?: string;
}

export interface StartAnalysis extends AnalysisSettings {
  accountId: string;
  sourceIds: string[];
  criteria: string;
  quantity: number;
  rescan: boolean;
  /** Per-query training, when the user trained (or reused training for) this query. */
  training?: Training;
}

const DOWN = "The agent is not running — start run-agent.bat.";
const SLOW = "The agent is still working (the AI model can be slow on this PC, especially the first time). Wait a minute and try again.";

async function call<T>(agentUrl: string, path: string, init?: RequestInit, timeoutMs = 20000): Promise<AnResult<T>> {
  const base = agentUrl.replace(/\/+$/, "");
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), timeoutMs);
  try {
    const res = await fetch(`${base}${path}`, { ...init, signal: controller.signal });
    const data = (await res.json().catch(() => null)) as Record<string, unknown> | null;
    if (!res.ok) {
      const detail = data && typeof data["detail"] === "string" ? data["detail"] : `Agent error ${res.status}`;
      return { ok: false, error: detail };
    }
    return { ok: true, value: data as T };
  } catch (err) {
    // A timeout is NOT "agent down": the agent is busy (e.g. the local AI model is still
    // loading or answering on a slow PC). Say so, instead of sending the user to run-agent.bat.
    if (err instanceof DOMException && err.name === "AbortError") return { ok: false, error: SLOW };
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

export const overlapAnalysis = (
  url: string,
  body: { accountId: string; sourceIds: string[]; criteria: string; excludeUrls: string[] },
) => call<Overlap>(url, "/analysis/overlap", post(body), 90000);

export const startAnalysis = (url: string, body: StartAnalysis & { stopAt?: number }) =>
  call<{ id: string }>(url, "/analysis/start", post(body));

export const listAnalyses = (url: string, accountId: string) =>
  call<{ runs: AnalysisSummary[] }>(url, `/analysis/runs?accountId=${encodeURIComponent(accountId)}`);

export const getAnalysis = (url: string, runId: string) =>
  call<{ run: AnalysisRun }>(url, `/analysis/runs/${encodeURIComponent(runId)}`);

export const stopAnalysis = (url: string, runId: string) =>
  call<{ ok: boolean }>(url, `/analysis/runs/${encodeURIComponent(runId)}/stop`, post({}));

export const resumeAnalysis = (url: string, runId: string, body: AnalysisSettings & { stopAt?: number }) =>
  call<{ id: string }>(url, `/analysis/runs/${encodeURIComponent(runId)}/resume`, post(body));

export const shrinkAnalysis = (url: string, runId: string, quantity: number) =>
  call<{ ok: boolean }>(url, `/analysis/runs/${encodeURIComponent(runId)}/quantity`, post({ quantity }));

export const deleteAnalysis = (url: string, runId: string) =>
  call<{ ok: boolean }>(url, `/analysis/runs/${encodeURIComponent(runId)}/delete`, post({}));

export const sourceAnalysis = (url: string, sourceId: string) =>
  call<SourceAnalysis>(url, `/analysis/source/${encodeURIComponent(sourceId)}`, undefined, 60000);

export const uncheckedCounts = (url: string, accountId: string) =>
  call<{ sources: Record<string, { people: number; unchecked: number }> }>(
    url,
    `/analysis/unchecked?accountId=${encodeURIComponent(accountId)}`,
    undefined,
    90000,
  );

export const testModel = (url: string, provider: string, model: string, geminiKey: string, ollamaUrl: string) =>
  call<{ seconds: number; reply: string }>(url, "/ai/test", post({ provider, model, geminiKey, ollamaUrl }), 60000);

export const getTraining = (url: string, accountId: string, criteria: string) =>
  call<GetTrainingResult>(
    url,
    `/analysis/training?accountId=${encodeURIComponent(accountId)}&criteria=${encodeURIComponent(criteria)}`,
  );

export const saveTraining = (
  url: string,
  body: { accountId: string; criteria: string; rules: TrainingRule[]; categories: string[] },
) => call<{ ok: boolean; criteria: string; rules: number; categories: string[] }>(url, "/analysis/training", post(body));

export const suggestQuestions = (
  url: string,
  body: { accountId: string; sourceIds: string[]; criteria: string; provider: string; model: string; geminiKey: string; ollamaUrl: string },
) => call<ClarifyQuestionsResult>(url, "/analysis/clarify-questions", post(body), 120000);

export const chatAnalysis = (
  url: string,
  body: {
    accountId: string;
    criteria: string;
    sourceIds?: string[];
    provider: string;
    model: string;
    geminiKey: string;
    ollamaUrl: string;
    messages: { role: "user" | "assistant"; text: string }[];
  },
) => call<ChatAnalysisResult>(url, "/analysis/chat", post(body), 120000);
export type FeedbackLabel = "yes" | "no" | "";

/** The user's good / not-a-lead decisions for one query (personKey -> label). */
export const getFeedback = (url: string, accountId: string, criteria: string) =>
  call<{ labels: Record<string, "yes" | "no"> }>(
    url,
    `/analysis/feedback?accountId=${encodeURIComponent(accountId)}&criteria=${encodeURIComponent(criteria)}`,
  );

export const setFeedback = (
  url: string,
  body: { accountId: string; criteria: string; personKey: string; label: FeedbackLabel },
) => call<{ ok: boolean }>(url, "/analysis/feedback", post(body));
