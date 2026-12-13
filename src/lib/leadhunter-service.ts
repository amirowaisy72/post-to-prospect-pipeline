/**
 * LeadHunter data service — every business rule lives here as a pure function
 * over AppState. The React store (src/lib/store.tsx) only calls these.
 * When the backend arrives, swap these for REST calls with the same signatures.
 */
import type {
  Account,
  AccountStatus,
  Activity,
  ActivityType,
  AppState,
  ChatDelivery,
  ChatMessage,
  ChatMessageRole,
  ChatScript,
  ChatThread,
  ChatThreadStatus,
  Comment,
  InboxSourceType,
  Lead,
  LeadPriority,
  LeadStatus,
  Person,
  PostData,
  Settings,
  Source,
} from "./types";

export type Result<T> = { ok: true; value: T } | { ok: false; error: string };

/** Compare Facebook URLs regardless of protocol, www./m. prefix, case or trailing slash. */
export function normalizeUrl(url: string): string {
  return url
    .trim()
    .toLowerCase()
    .replace(/^https?:\/\//, "")
    .replace(/^(www\.|m\.|web\.)/, "")
    .replace(/\/+$/, "");
}

export const sameUrl = (a: string, b: string) => normalizeUrl(a) === normalizeUrl(b);

function activity(
  type: ActivityType,
  accountId: string,
  message: string,
  id: string,
  at: string,
): Activity {
  return { id, type, accountId, message, at };
}

function withActivity(state: AppState, entry: Activity): AppState {
  return { ...state, activity: [entry, ...state.activity].slice(0, 100) };
}

/** Append one activity entry (newest first, capped at 100). */
export function logActivity(
  state: AppState,
  type: ActivityType,
  accountId: string,
  message: string,
  id: string,
  at: string,
): AppState {
  return withActivity(state, activity(type, accountId, message, id, at));
}

export const accountName = (state: AppState, id: string | null | undefined) =>
  state.accounts.find((a) => a.id === id)?.name ?? "Unknown account";

/* ---------------- Accounts ---------------- */

export function createAccount(
  state: AppState,
  input: { name: string; facebookName: string; facebookCreatedAt?: string | null },
  id: string,
  now: string,
): Result<AppState> {
  const name = input.name.trim();
  const facebookName = input.facebookName.trim();
  if (!name || !facebookName) return { ok: false, error: "Name and Facebook name are required." };
  const facebookCreatedAt = (input.facebookCreatedAt ?? "").trim() || null;
  if (facebookCreatedAt && !/^\d{4}-\d{2}-\d{2}$/.test(facebookCreatedAt)) {
    return { ok: false, error: "Facebook created date must be YYYY-MM-DD." };
  }
  if (state.accounts.some((a) => a.name.toLowerCase() === name.toLowerCase())) {
    return { ok: false, error: `An account named "${name}" already exists.` };
  }
  const account: Account = { id, name, facebookName, status: "active", createdAt: now, facebookCreatedAt };
  // The first account becomes the active and default account, so the
  // app never sits on a blank selection after the user starts.
  const isFirst = state.accounts.length === 0;
  const next = {
    ...state,
    accounts: [...state.accounts, account],
    activeAccountId: isFirst ? id : state.activeAccountId,
    defaultAccountId: isFirst ? id : state.defaultAccountId,
  };
  return {
    ok: true,
    value: withActivity(
      next,
      activity("account-created", id, `Created account ${name}`, `act-${id}`, now),
    ),
  };
}

export function setAccountStatus(state: AppState, id: string, status: AccountStatus): AppState {
  return {
    ...state,
    accounts: state.accounts.map((a) => (a.id === id ? { ...a, status } : a)),
  };
}

/**
 * Set (or clear) the Facebook account's own created date for one
 * existing account. The daily chat cap reads this date at once
 * (dailyChatLimit), so saving an old date lifts a 0/day cap
 * immediately. Empty clears it back to the date the account was
 * added here in LeadHunter.
 */
export function setFacebookCreatedAt(
  state: AppState,
  id: string,
  facebookCreatedAt: string | null,
): Result<AppState> {
  const account = state.accounts.find((a) => a.id === id);
  if (!account) return { ok: false, error: "Account not found." };
  const clean = (facebookCreatedAt ?? "").trim() || null;
  if (clean && !/^\d{4}-\d{2}-\d{2}$/.test(clean)) {
    return { ok: false, error: "Facebook created date must be YYYY-MM-DD." };
  }
  if (account.facebookCreatedAt === clean) return { ok: true, value: state };
  return {
    ok: true,
    value: {
      ...state,
      accounts: state.accounts.map((a) =>
        a.id === id ? { ...a, facebookCreatedAt: clean } : a,
      ),
    },
  };
}

/** What deleting one account removes (for the confirm dialog). */
export function deleteAccountCounts(state: AppState, accountId: string) {
  const sourceIds = new Set(
    state.sources.filter((s) => s.joinedByAccountId === accountId).map((s) => s.id),
  );
  const postIds = new Set(
    state.posts
      .filter((p) => p.accountId === accountId || sourceIds.has(p.sourceId))
      .map((p) => p.id),
  );
  return {
    sources: sourceIds.size,
    posts: postIds.size,
    leads: state.leads.filter(
      (l) => l.accountId === accountId || postIds.has(l.sourcePostId),
    ).length,
    chats: state.threads.filter((t) => t.accountId === accountId).length,
  };
}

/**
 * Delete one account from LeadHunter: the account, its sources,
 * posts (its own or from its sources), leads (its own or from those
 * posts), chats + messages, and its earlier activity all go. The
 * Facebook account itself and any BitBrowser profile are NOT
 * deleted. Active/default move to a remaining account (active ->
 * default when it remains, default -> first remaining, last account
 * -> ""). The agent is told first (store wrapper); this pure
 * function only shapes the local state.
 */
export function deleteAccount(
  state: AppState,
  accountId: string,
  now: string,
): Result<AppState> {
  const account = state.accounts.find((a) => a.id === accountId);
  if (!account) return { ok: false, error: "Account not found." };
  const sourceIds = new Set(
    state.sources.filter((s) => s.joinedByAccountId === accountId).map((s) => s.id),
  );
  const postIds = new Set(
    state.posts
      .filter((p) => p.accountId === accountId || sourceIds.has(p.sourceId))
      .map((p) => p.id),
  );
  const threadIds = new Set(
    state.threads.filter((t) => t.accountId === accountId).map((t) => t.id),
  );
  const accounts = state.accounts.filter((a) => a.id !== accountId);
  const remains = (id: string) => accounts.some((a) => a.id === id);
  const defaultAccountId = remains(state.defaultAccountId)
    ? state.defaultAccountId
    : (accounts[0]?.id ?? "");
  const activeAccountId = remains(state.activeAccountId)
    ? state.activeAccountId
    : defaultAccountId;
  const next: AppState = {
    ...state,
    accounts,
    sources: state.sources.filter((s) => !sourceIds.has(s.id)),
    posts: state.posts.filter((p) => !postIds.has(p.id)),
    leads: state.leads.filter(
      (l) => l.accountId !== accountId && !postIds.has(l.sourcePostId),
    ),
    threads: state.threads.filter((t) => !threadIds.has(t.id)),
    chatMessages: state.chatMessages.filter((m) => !threadIds.has(m.threadId)),
    activity: state.activity.filter((a) => a.accountId !== accountId),
    activeAccountId,
    defaultAccountId,
  };
  return {
    ok: true,
    value: withActivity(
      next,
      activity(
        "account-deleted",
        activeAccountId,
        `Deleted account ${account.name} — removed it from LeadHunter only`,
        `act-del-acc-${accountId}-${now}`,
        now,
      ),
    ),
  };
}

/* ---------------- Sources ---------------- */

export interface AddSourceInput {
  id: string;
  name: string;
  /** Pasted Facebook link — with or without the https:// prefix. */
  url: string;
  memberCount: number;
}

/**
 * Add one source by hand (name, Facebook link, member count). The
 * type is derived from the link: a /groups/ path is a Group,
 * anything else is a Page. A URL already joined by ANY account is
 * rejected with "Already joined by <account>" (the no-duplication
 * rule) — the add is blocked, nothing is overwritten.
 */
export function addSource(
  state: AppState,
  input: AddSourceInput,
  accountId: string,
  now: string,
): Result<AppState> {
  if (!state.accounts.some((a) => a.id === accountId)) {
    return { ok: false, error: "Account not found." };
  }
  const name = input.name.trim();
  if (!name) return { ok: false, error: "Enter the page or group name." };
  const raw = input.url.trim();
  if (!raw) return { ok: false, error: "Enter the Facebook link." };
  let parsed: URL;
  try {
    parsed = new URL(/:\/\//.test(raw) ? raw : `https://${raw}`);
  } catch {
    return { ok: false, error: "Enter a valid Facebook link." };
  }
  if (!parsed.hostname.toLowerCase().endsWith("facebook.com")) {
    return { ok: false, error: "The link must be a facebook.com URL." };
  }
  if (!Number.isInteger(input.memberCount) || input.memberCount < 0) {
    return { ok: false, error: "Members must be a whole number, 0 or more." };
  }
  const url = parsed.toString();
  const twin = state.sources.find((s) => !!s.url && sameUrl(s.url, url));
  if (twin) {
    return { ok: false, error: `Already joined by ${accountName(state, twin.joinedByAccountId)}.` };
  }
  const source: Source = {
    id: input.id,
    name,
    type: parsed.pathname.includes("/groups/") ? "group" : "page",
    url,
    quantity: null,
    memberCount: input.memberCount,
    status: "joined",
    joinedByAccountId: accountId,
    lastScrapedAt: null,
  };
  return {
    ok: true,
    value: withActivity(
      { ...state, sources: [...state.sources, source] },
      activity("source-added", accountId, `Added source ${name}`, `act-add-${input.id}`, now),
    ),
  };
}

/**
 * Remove a source from EVERYWHERE in LeadHunter: the Sources list,
 * its collected posts, and any leads derived from those posts. This
 * is local-only — it does NOT leave the group or unfollow the page
 * on Facebook; the user does that by hand on Facebook if needed.
 */
export function deleteSource(state: AppState, sourceId: string, now: string): Result<AppState> {
  const source = state.sources.find((s) => s.id === sourceId);
  if (!source) return { ok: false, error: "Source not found." };
  const postIds = new Set(state.posts.filter((p) => p.sourceId === sourceId).map((p) => p.id));
  const next: AppState = {
    ...state,
    sources: state.sources.filter((s) => s.id !== sourceId),
    posts: state.posts.filter((p) => p.sourceId !== sourceId),
    leads: state.leads.filter((l) => !postIds.has(l.sourcePostId)),
  };
  return {
    ok: true,
    value: withActivity(
      next,
      activity(
        "source-deleted",
        source.joinedByAccountId ?? "",
        `Deleted ${source.name} — removed it from LeadHunter and its posts`,
        `act-del-${sourceId}-${now}`,
        now,
      ),
    ),
  };
}

/* ---------------- Post data ---------------- */

export const countReplies = (post: Pick<PostData, "comments">) =>
  post.comments.reduce((n, c) => n + c.replies.length, 0);

export function findCollectedPost(state: AppState, postUrl: string) {
  return state.posts.find((p) => sameUrl(p.postUrl, postUrl));
}

export interface PostDraft {
  postUrl: string;
  author: Person;
  text: string;
  comments: Comment[];
  sourceId: string | null;
}

/** Unvalidated JSON shape: every field optional and unknown until checked. */
interface Loose {
  name?: unknown;
  url?: unknown;
  postUrl?: unknown;
  text?: unknown;
  author?: unknown;
  comments?: unknown;
  replies?: unknown;
  sourceId?: unknown;
  posts?: unknown;
  postedAt?: unknown;
  postedAtLabel?: unknown;
}

export interface PostImportResult {
  /** Drafts that parsed cleanly and are ready to save. */
  drafts: PostDraft[];
  /** One entry per post that failed to parse: which post, and why. */
  errors: { label: string; reason: string }[];
  /** Posts whose URL was already collected (by any account). */
  alreadyCollected: { postUrl: string; accountName: string }[];
}

function readPerson(value: unknown, path: string, errors: string[]): Person | null {
  if (!value || typeof value !== "object") {
    errors.push(`${path} must be an object with "name" and "url".`);
    return null;
  }
  const v = value as Loose;
  if (typeof v.name !== "string" || !v.name.trim()) errors.push(`${path}.name is required.`);
  // Anonymous participants have no profile link: a null / missing url is
  // accepted as "" (they can never become leads — see analysePosts).
  if (v.url !== null && v.url !== undefined && typeof v.url !== "string") {
    errors.push(`${path}.url must be a string or null.`);
  }
  if (typeof v.name !== "string") return null;
  return { name: v.name.trim(), url: typeof v.url === "string" ? v.url.trim() : "" };
}

/** Timestamps: postedAt is an ISO string when present, else null;
 * postedAtLabel is the visible relative label ("5d"), else "".
 * Older files without them parse fine — both default. */
function readPostedAt(v: unknown): string | null {
  return typeof v === "string" && v.trim() ? v.trim() : null;
}
function readPostedAtLabel(v: unknown): string {
  return typeof v === "string" ? v : "";
}

/** Validate one PostData object. `label` identifies the post in errors. */
function parseOnePost(
  value: unknown,
  label: string,
  state: AppState,
): {
  draft: PostDraft | null;
  errors: string[];
  alreadyCollected: { postUrl: string; accountName: string } | null;
} {
  const errors: string[] = [];
  if (!value || typeof value !== "object" || Array.isArray(value)) {
    return {
      draft: null,
      errors: [`${label}: expected a PostData object.`],
      alreadyCollected: null,
    };
  }
  const o = value as Loose;
  if (typeof o.postUrl !== "string" || !o.postUrl.trim()) errors.push("postUrl is required.");
  if (typeof o.text !== "string") errors.push("text is required.");
  const author = readPerson(o.author, "author", errors);

  const comments: Comment[] = [];
  if (!Array.isArray(o.comments)) {
    errors.push("comments must be an array (use [] for none).");
  } else {
    o.comments.forEach((c, i) => {
      if (!c || typeof c !== "object") {
        errors.push(`comments[${i}] must be an object.`);
        return;
      }
      const cc = c as Loose;
      const cAuthor = readPerson(cc.author, `comments[${i}].author`, errors);
      if (typeof cc.text !== "string") errors.push(`comments[${i}].text is required.`);
      const replies: Comment["replies"] = [];
      if (cc.replies !== undefined && !Array.isArray(cc.replies)) {
        errors.push(`comments[${i}].replies must be an array.`);
      } else if (Array.isArray(cc.replies)) {
        cc.replies.forEach((r, j) => {
          const rr = (r ?? {}) as Loose;
          const rAuthor = readPerson(rr.author, `comments[${i}].replies[${j}].author`, errors);
          if (typeof rr.text !== "string")
            errors.push(`comments[${i}].replies[${j}].text is required.`);
          if (rAuthor && typeof rr.text === "string")
            replies.push({
              author: rAuthor,
              text: rr.text,
              postedAt: readPostedAt(rr.postedAt),
              postedAtLabel: readPostedAtLabel(rr.postedAtLabel),
            });
        });
      }
      if (cAuthor && typeof cc.text === "string")
        comments.push({
          author: cAuthor,
          text: cc.text,
          postedAt: readPostedAt(cc.postedAt),
          postedAtLabel: readPostedAtLabel(cc.postedAtLabel),
          replies,
        });
    });
  }

  const sourceId =
    typeof o.sourceId === "string" && state.sources.some((s) => s.id === o.sourceId)
      ? o.sourceId
      : null;

  const postUrl = typeof o.postUrl === "string" ? o.postUrl.trim() : "";
  const existing = postUrl ? findCollectedPost(state, postUrl) : undefined;
  const alreadyCollected = existing
    ? { postUrl: existing.postUrl, accountName: accountName(state, existing.accountId) }
    : null;

  const draft =
    errors.length === 0 && author
      ? { postUrl, author, text: String(o.text), comments, sourceId }
      : null;

  return { draft, errors, alreadyCollected };
}

/**
 * Validate pasted / uploaded PostData JSON. Nothing is saved here.
 * Accepts all three shapes the collector produces:
 * (a) a single PostData object, (b) {"posts": [...]}, (c) a bare array.
 * With options.allowExisting, already-collected URLs are returned as
 * drafts instead of being reported (Sync re-imports known posts to
 * merge new activity into them).
 */
export function parsePostDataJson(
  raw: string,
  state: AppState,
  options?: { allowExisting?: boolean },
): PostImportResult {
  const result: PostImportResult = { drafts: [], errors: [], alreadyCollected: [] };
  let json: unknown;
  try {
    json = JSON.parse(raw);
  } catch (e) {
    result.errors.push({ label: "File", reason: `Invalid JSON: ${(e as Error).message}` });
    return result;
  }
  let items: unknown[];
  let labelFor: (i: number, item: unknown) => string;
  if (Array.isArray(json)) {
    items = json;
    labelFor = (i, item) => postLabel(item, i);
  } else if (json && typeof json === "object" && Array.isArray((json as Loose).posts)) {
    items = (json as Loose).posts as unknown[];
    labelFor = (i, item) => postLabel(item, i);
  } else if (json && typeof json === "object") {
    items = [json];
    labelFor = (_i, item) => postLabel(item, 0);
  } else {
    result.errors.push({
      label: "File",
      reason: 'Expected a PostData object, a {"posts": [...]} wrapper, or an array of posts.',
    });
    return result;
  }
  items.forEach((item, i) => {
    const label = labelFor(i, item);
    const parsed = parseOnePost(item, label, state);
    if (parsed.draft && (!parsed.alreadyCollected || options?.allowExisting))
      result.drafts.push(parsed.draft);
    if (parsed.alreadyCollected && !options?.allowExisting)
      result.alreadyCollected.push(parsed.alreadyCollected);
    for (const e of parsed.errors) result.errors.push({ label, reason: e });
  });
  return result;
}

/** Human label for one post in the import preview: its URL, else "Post N". */
function postLabel(item: unknown, index: number): string {
  const url = (item as Loose)?.postUrl;
  return typeof url === "string" && url.trim() ? url.trim() : `Post ${index + 1}`;
}

export function addPost(
  state: AppState,
  draft: PostDraft,
  sourceId: string,
  accountId: string,
  id: string,
  now: string,
): Result<AppState> {
  if (findCollectedPost(state, draft.postUrl)) return { ok: false, error: "Already collected" };
  const source = state.sources.find((s) => s.id === sourceId);
  if (!source) return { ok: false, error: "Pick a source for this post." };
  if (source.joinedByAccountId !== accountId) {
    return { ok: false, error: "This account must join the source before collecting from it." };
  }
  const post: PostData = {
    id,
    sourceId,
    accountId,
    postUrl: draft.postUrl,
    author: draft.author,
    text: draft.text,
    comments: draft.comments,
    collectedAt: now,
    lastSyncedAt: null,
  };
  const next: AppState = {
    ...state,
    posts: [post, ...state.posts],
    sources: state.sources.map((s) => (s.id === sourceId ? { ...s, lastScrapedAt: now } : s)),
  };
  return {
    ok: true,
    value: withActivity(
      next,
      activity(
        "post-collected",
        accountId,
        `Collected a post from ${source.name}`,
        `act-${id}`,
        now,
      ),
    ),
  };
}

export interface AddPostsResult {
  added: number;
  skipped: number;
  alreadyCollected: { postUrl: string; accountName: string }[];
}

/**
 * Import several parsed drafts for one source in a single call.
 * Posts already collected (by any account, or twice in this batch) are
 * skipped and reported instead of saved.
 */
export function addPosts(
  state: AppState,
  drafts: PostDraft[],
  sourceId: string,
  accountId: string,
  makeId: () => string,
  now: string,
): { state: AppState } & AddPostsResult {
  let next = state;
  let added = 0;
  let skipped = 0;
  const alreadyCollected: AddPostsResult["alreadyCollected"] = [];
  for (const draft of drafts) {
    const existing = findCollectedPost(next, draft.postUrl);
    if (existing) {
      skipped++;
      alreadyCollected.push({
        postUrl: existing.postUrl,
        accountName: accountName(next, existing.accountId),
      });
      continue;
    }
    const r = addPost(next, draft, sourceId, accountId, makeId(), now);
    if (!r.ok) {
      skipped++;
      continue;
    }
    next = r.value;
    added++;
  }
  return { state: next, added, skipped, alreadyCollected };
}

/* ---------------- Data Sourcing v2: titles, counts, sync merge, jobs ---------------- */

/** Display title for a scraped post: first ~60 chars of its text, one line. */
export function postTitle(post: { text: string }): string {
  const single = post.text.replace(/\s+/g, " ").trim();
  return single.length > 60 ? `${single.slice(0, 60)}…` : single;
}

export function postsForSource(state: AppState, sourceId: string): PostData[] {
  return state.posts.filter((p) => p.sourceId === sourceId);
}

/** Number of collected posts for one source (the "Scraped" column). */
export function scrapedCount(state: AppState, sourceId: string): number {
  return postsForSource(state, sourceId).length;
}

const activityKey = (authorName: string, text: string) =>
  `${authorName.trim().toLowerCase()}\n${text.trim()}`;

/**
 * Merge a freshly re-scraped post into the stored one (Sync).
 * New comments/replies (dedupe by author + text) are appended;
 * already-known ones are never duplicated. The post text is updated
 * when the author edited it. lastSyncedAt is always set to now — a
 * sync re-visited the post even when nothing new was found.
 */
export function mergePostActivity(
  state: AppState,
  postId: string,
  incoming: PostDraft,
  now: string,
): { state: AppState; addedComments: number; addedReplies: number; changed: boolean } {
  const idx = state.posts.findIndex((p) => p.id === postId);
  if (idx === -1) return { state, addedComments: 0, addedReplies: 0, changed: false };
  const post = state.posts[idx]!;
  let addedComments = 0;
  let addedReplies = 0;
  const comments = post.comments.map((c) => ({ ...c, replies: [...c.replies] }));
  for (const inc of incoming.comments) {
    const key = activityKey(inc.author.name, inc.text);
    const existing = comments.find((c) => activityKey(c.author.name, c.text) === key);
    if (!existing) {
      comments.push({ ...inc, replies: inc.replies.map((r) => ({ ...r })) });
      addedComments += 1;
      addedReplies += inc.replies.length;
      continue;
    }
    for (const r of inc.replies) {
      const rkey = activityKey(r.author.name, r.text);
      if (!existing.replies.some((er) => activityKey(er.author.name, er.text) === rkey)) {
        existing.replies.push({ ...r });
        addedReplies += 1;
      }
    }
  }
  const textChanged = incoming.text.trim() !== "" && incoming.text !== post.text;
  const changed = addedComments > 0 || addedReplies > 0 || textChanged;
  const next: PostData = {
    ...post,
    text: textChanged ? incoming.text : post.text,
    comments,
    lastSyncedAt: now,
  };
  const posts = [...state.posts];
  posts[idx] = next;
  return { state: { ...state, posts }, addedComments, addedReplies, changed };
}

/* ---------------- Source last-scraped stamp ---------------- */

/**
 * Mark a source as scraped just now. A completed run
 * re-visited the source even when it found nothing new, so the
 * "Last scraped" column must advance — otherwise the row keeps
 * showing an old failure after a run that actually finished.
 */
export function markSourceScraped(
  state: AppState,
  sourceId: string,
  now: string,
): { state: AppState } {
  return {
    state: {
      ...state,
      sources: state.sources.map((s) => (s.id === sourceId ? { ...s, lastScrapedAt: now } : s)),
    },
  };
}

/* ---------------- Analysis (simulated AI) ---------------- */

const REJECT_PATTERNS = [
  "telegram",
  "t.me/",
  "whatsapp",
  "signals",
  "dm me for",
  "inbox me",
  "course",
  "% off",
  "join now",
  "join my",
  "guaranteed",
  "tips",
];
const WEALTH_PATTERNS = [
  "crore",
  "lakh",
  "million",
  "aed",
  "sold a plot",
  "sold my",
  "business",
  "villa",
  "apartments",
  "rental income",
  "cash reserve",
  "extra cash",
  "savings",
  "export",
  "pharmacies",
  "chain of",
  "salons",
  "factory",
  "units",
];
const BEGINNER_PATTERNS = [
  "new to",
  "never invested",
  "beginner",
  "first time",
  "where do i",
  "where to start",
  "how do i start",
  "no idea",
  "want to learn",
  "just starting",
];
const EXPERIENCED_PATTERNS = [
  "been investing",
  "portfolio",
  "already invest",
  "already flipped",
  "mutual funds",
  "dividend",
  "held ",
  "holding",
  "since 20",
];

const matches = (text: string, patterns: string[]) => {
  const t = text.toLowerCase();
  return patterns.filter((p) => t.includes(p));
};

export type Classification =
  | { kind: "lead"; priority: LeadPriority; reason: string }
  | { kind: "reject"; reason: string }
  | { kind: "none" };

/** Simulated AI judgement of one comment, following the lead criteria. */
export function classifyComment(text: string): Classification {
  const reject = matches(text, REJECT_PATTERNS);
  if (reject.length) {
    return {
      kind: "reject",
      reason: `Matches reject criteria (“${reject.slice(0, 2).join("”, “")}”).`,
    };
  }
  const wealth = matches(text, WEALTH_PATTERNS);
  const beginner = matches(text, BEGINNER_PATTERNS);
  const experienced = matches(text, EXPERIENCED_PATTERNS);
  const years = text.match(/\b\d+\s+years\b/i);
  if (years) experienced.push(years[0].toLowerCase());
  const q = (list: string[]) =>
    `“${list
      .slice(0, 3)
      .map((s) => s.trim())
      .join("”, “")}”`;

  if (wealth.length && experienced.length) {
    return {
      kind: "lead",
      priority: "rich-experienced",
      reason: `Already investing (${q(experienced)}) and shows wealth (${q(wealth)}).`,
    };
  }
  if (wealth.length && beginner.length) {
    return {
      kind: "lead",
      priority: "rich-beginner",
      reason: `New to investing (${q(beginner)}) and shows wealth (${q(wealth)}).`,
    };
  }
  if (beginner.length || experienced.length) {
    return {
      kind: "lead",
      priority: "other",
      reason: `Shows interest in investing (${q([...beginner, ...experienced])}) but no clear sign of wealth.`,
    };
  }
  return { kind: "none" };
}

export interface AnalysisResult {
  found: Lead[];
  duplicates: { name: string; profileUrl: string; existing: Lead }[];
  rejected: { name: string; profileUrl: string; reason: string; text: string }[];
}

/** Run the simulated analysis over posts. Leads are de-duplicated by profile URL. */
export function analysePosts(
  state: AppState,
  postIds: string[],
  accountId: string,
  makeId: () => string,
): AnalysisResult {
  const result: AnalysisResult = { found: [], duplicates: [], rejected: [] };
  const seen = new Set<string>();
  const posts = state.posts.filter((p) => postIds.includes(p.id) && p.accountId === accountId);

  for (const post of posts) {
    const voices = post.comments.flatMap((c) => [
      { author: c.author, text: c.text },
      ...c.replies.map((r) => ({ author: r.author, text: r.text })),
    ]);
    for (const v of voices) {
      // Anonymous commenters have no profile link and can never become leads.
      if (!v.author.url.trim()) continue;
      // Post authors are discussion starters, not leads.
      if (sameUrl(v.author.url, post.author.url)) continue;
      const key = normalizeUrl(v.author.url);
      if (seen.has(key)) continue;
      const verdict = classifyComment(v.text);
      if (verdict.kind === "none") continue;
      seen.add(key);
      if (verdict.kind === "reject") {
        result.rejected.push({
          name: v.author.name,
          profileUrl: v.author.url,
          reason: verdict.reason,
          text: v.text,
        });
        continue;
      }
      const existing = state.leads.find((l) => sameUrl(l.profileUrl, v.author.url));
      if (existing) {
        result.duplicates.push({ name: v.author.name, profileUrl: v.author.url, existing });
        continue;
      }
      result.found.push({
        id: makeId(),
        name: v.author.name,
        profileUrl: v.author.url,
        priority: verdict.priority,
        reason: verdict.reason,
        quotedComment: v.text,
        sourcePostId: post.id,
        accountId,
        status: "new",
      });
    }
  }
  return result;
}

/** Save leads, skipping anyone whose profile URL is already in Leads
 * under the same account. The same person may be a lead of another
 * account too - that must not silently block this account's add. */
export function addLeads(
  state: AppState,
  leads: Lead[],
  accountId: string,
  postCount: number,
  now: string,
): { state: AppState; added: number; skipped: number } {
  const accepted: Lead[] = [];
  for (const lead of leads) {
    const dup =
      state.leads.some((l) => l.accountId === lead.accountId && sameUrl(l.profileUrl, lead.profileUrl)) ||
      accepted.some((l) => l.accountId === lead.accountId && sameUrl(l.profileUrl, lead.profileUrl));
    if (!dup) accepted.push(lead);
  }
  const next = withActivity(
    { ...state, leads: [...accepted, ...state.leads] },
    activity(
      "analysis-finished",
      accountId,
      `Analysis finished on ${postCount} post${postCount === 1 ? "" : "s"} — ${accepted.length} lead${accepted.length === 1 ? "" : "s"} found`,
      `act-analysis-${now}`,
      now,
    ),
  );
  return { state: next, added: accepted.length, skipped: leads.length - accepted.length };
}

/** The instructions a lead's chat will start with: the lead's own
 * (per field) win over the default from Leads > Chat settings. An
 * empty default changes nothing. */
export function effectiveInstructions(state: AppState, lead: Lead): { topic: string; endGoal: string } {
  const d = state.chatDefaults;
  return {
    topic: (lead.chatTopic ?? "").trim() || (d?.topic ?? "").trim(),
    endGoal: (lead.chatEndGoal ?? "").trim() || (d?.endGoal ?? "").trim(),
  };
}

/** Save the default chat instructions. Chats already in the Inbox keep
 * what they have; only chats started afterwards use the new default. */
export function setChatDefaults(state: AppState, d: { topic: string; endGoal: string }): AppState {
  const topic = d.topic.trim();
  const endGoal = d.endGoal.trim();
  const cur = state.chatDefaults;
  if ((cur?.topic ?? "") === topic && (cur?.endGoal ?? "") === endGoal) return state;
  const { chatDefaults: _old, ...rest } = state;
  return topic || endGoal ? { ...rest, chatDefaults: { topic, endGoal } } : rest;
}

/** Does this person already have a chat (active OR finished)? A lead
 * with any chat is never started a second time from Leads. */
export function leadHasChat(state: AppState, lead: Lead): boolean {
  return state.threads.some(
    (t) => t.accountId === lead.accountId && sameUrl(t.profileUrl, lead.profileUrl),
  );
}

/** Current opening-message prompt version (must equal
 * first_message.PROMPT_VERSION in the agent; a test checks it). */
export const FIRST_MESSAGE_VERSION = "fm7";

/** A lead that is still to be worked: no chat yet and not set aside
 * by an older Reject. Leads with a chat live in "In Inbox". */
export function isOpenLead(state: AppState, lead: Lead): boolean {
  return !needsAttention(lead) && lead.status !== "rejected" && lead.status !== "completed" && !leadHasChat(state, lead);
}

/** Flagged by the audit, or no honest first message can be written. */
export const needsAttention = (lead: Lead): boolean => !!lead.audit || lead.firstMessageState === "none";

export function attentionLeads(state: AppState, accountId: string): Lead[] {
  return state.leads.filter((l) => l.accountId === accountId && needsAttention(l));
}

/** Leads (of this account) whose chat already started: kept with all
 * their data but hidden from the main Leads list. */
export function inboxLeads(state: AppState, accountId: string): Lead[] {
  return state.leads.filter((l) => l.accountId === accountId && !needsAttention(l) && leadHasChat(state, l));
}

// Old (v1) opening messages that asked the PERSON for advice.
const OLD_BAD_OPENER =
  /(what do you think|your (thoughts|opinion|advice|tips|ideas)|any (tips|advice|ideas|suggestions)|wondering (what|if|how)|what are some|can you (share|suggest|recommend))/i;

/** Does this lead's stored opening message come from an older prompt
 * and need rewriting? Never when you edited it by hand. A message
 * saved before versions existed is rewritten only when it was a plain
 * template or is known-bad (asks the person for advice), because an
 * old hand edit cannot be told apart from an AI message. */
export function firstMessageIsStale(lead: Lead): boolean {
  if (lead.firstMessage && forbiddenText(lead.firstMessage)) return true;
  if (lead.firstMessageEdited) return false;
  if (lead.firstMessageState === "pending") return false;
  if (!lead.firstMessage?.trim()) return false;
  return lead.firstMessageVersion !== FIRST_MESSAGE_VERSION;
}

// The retired template / self-introduction, and audit reasons: never a message. (Same as send_gate.py.)
const TEMPLATE_TEXT =
  /first\s+steps?\s+in\s+investing|simple\s+plan\s+and\s+no\s+pressure|\{\s*(name|sourceText|sourceKind|introduction)\s*\}|\bI\s+(read|saw)\s+your\s+(post|comment)\s+where\s+you\s+said\b|我看到了你的(帖子|评论)：“/i;
const AUDIT_TEXT =
  /^\W*(verification\s+said|wrong\s+lead|seeker\s+but|(helper|promoter\s*\/\s*seller|promoter)\b\s*(:|$)|no\s+need(\s+of\s+their\s+own|\s*:)|rejected\s*:|asks\s+for\b|their\s+own\s+words\s+do\s+not|no\s+text\s+written|you\s+marked\s+this\s+person)/i;
export const forbiddenText = (text: string): boolean => TEMPLATE_TEXT.test(text) || AUDIT_TEXT.test(text.trim());

/** A first message that may be sent: your own edit, or the AI's with the current prompt. */
export function firstMessageReady(lead: Lead | undefined): boolean {
  const text = lead?.firstMessage?.trim();
  if (!lead || !text || forbiddenText(text) || lead.firstMessageState === "pending") return false;
  return !!lead.firstMessageEdited || (lead.firstMessageState === "ready" && lead.firstMessageVersion === FIRST_MESSAGE_VERSION);
}

/** Saved data from older versions: a template or audit reason is never kept as a message.
 * Chats where nothing was ever sent go back to "Not started"; sent history is not touched. */
export function cleanOldTexts(state: AppState): AppState {
  let changed = false;
  const leads = state.leads.map((l) => {
    const text = l.firstMessage?.trim() ?? "";
    const bad = !!text && (forbiddenText(text) || text === l.audit?.reason || l.firstMessageState === "fallback");
    const reasonShown = !!l.audit && !!l.noMessageReason;
    if (!bad && !reasonShown) return l;
    changed = true;
    const { noMessageReason: _n, ...rest } = l;
    if (!bad) return rest;
    const { firstMessage: old, firstMessageVersion: _v, firstMessageEdited: _e, ...kept } = rest;
    return { ...kept, firstMessageState: l.audit ? ("none" as const) : ("pending" as const), oldFirstMessage: old as string };
  });
  const real = new Set(
    state.chatMessages.filter((m) => m.delivery === "sent" || m.delivery === "received").map((m) => m.threadId),
  );
  const drop = new Set(
    state.chatMessages
      .filter((m) => m.role === "agent" && m.delivery !== "sent" && !real.has(m.threadId) && forbiddenText(m.text))
      .map((m) => m.id),
  );
  if (drop.size === 0) return changed ? { ...state, leads } : state;
  const back = new Set(state.chatMessages.filter((m) => drop.has(m.id)).map((m) => m.threadId));
  let next: AppState = { ...state, leads };
  for (const id of back) next = revertToNotStarted(next, id);
  return { ...next, chatMessages: next.chatMessages.filter((m) => !drop.has(m.id)) };
}

const SENDING = new Set(["typing message", "verifying sent", "sent"]);

/** Queued first messages go back to "Not sent" (Stop all chatting / Cancel). */
export function cancelUnsent(state: AppState, onlyThreadId?: string): AppState {
  const waiting = new Set(
    state.chatMessages
      // a message already being typed / checked is left to the agent: it may be sent
      .filter((m) => m.delivery === "pending-messenger" && !SENDING.has(m.sendStage ?? "") && (!onlyThreadId || m.threadId === onlyThreadId))
      .map((m) => m.threadId),
  );
  let next = state;
  for (const id of waiting) {
    const mine = next.chatMessages.filter((m) => m.threadId === id);
    if (mine.some((m) => m.delivery === "sent" || m.delivery === "received")) {
      next = {
        ...next,
        chatMessages: next.chatMessages.map((m) =>
          m.threadId === id && m.delivery === "pending-messenger"
            ? { ...m, delivery: "failed" as const, sendStage: "failed", sendStageDetail: "cancelled - nothing was sent" }
            : m,
        ),
      };
    } else next = revertToNotStarted(next, id);
  }
  return next;
}

/** Mark every stale opening message of this account's open leads as
 * "pending" so the local AI rewrites it with the current prompt. */
export function markStaleFirstMessages(
  state: AppState,
  accountId: string | null,
  /** Leads that are already in the Inbox as "Not started" are checked too. */
  alsoLeadIds: string[] = [],
): { state: AppState; count: number; ids: string[] } {
  const ids = new Set(
    state.leads
      .filter(
        (l) =>
          (accountId === null || l.accountId === accountId) &&
          (isOpenLead(state, l) || alsoLeadIds.includes(l.id)) &&
          firstMessageIsStale(l),
      )
      .map((l) => l.id),
  );
  if (ids.size === 0) return { state, count: 0, ids: [] };
  return {
    ids: [...ids],
    state: { ...state, leads: state.leads.map((l) => (ids.has(l.id) ? { ...l, firstMessageState: "pending" } : l)) },
    count: ids.size,
  };
}

export interface LeadChatPlan {
  /** Leads that can start a chat right now. */
  eligible: Lead[];
  /** Skipped: the opening message is still being written. */
  waitingForMessage: number;
  /** Skipped: a chat with this person already exists. */
  alreadyChatted: number;
  /** Skipped: no usable Facebook profile link. */
  badLink: number;
}

/** Which of this account's leads would "Select All To Initiate Chat"
 * start? Rejected and completed leads are never started. */
export function planLeadChats(state: AppState, accountId: string): LeadChatPlan {
  const plan: LeadChatPlan = { eligible: [], waitingForMessage: 0, alreadyChatted: 0, badLink: 0 };
  for (const lead of state.leads) {
    if (lead.accountId !== accountId) continue;
    if (lead.audit || lead.status === "rejected" || lead.status === "completed") continue;
    if (leadHasChat(state, lead)) {
      plan.alreadyChatted += 1;
      continue;
    }
    if (!isFacebookProfileUrl(lead.profileUrl.trim())) {
      plan.badLink += 1;
      continue;
    }
    if (lead.firstMessageState === "pending" || !lead.firstMessage?.trim()) {
      plan.waitingForMessage += 1;
      continue;
    }
    plan.eligible.push(lead);
  }
  return plan;
}

/** Outreach limits with their defaults. */
export function outreachSettings(s: { outreach?: import("./types").OutreachSettings }): Required<import("./types").OutreachSettings> {
  const o = s.outreach ?? {};
  return {
    newChatCap: o.newChatCap ?? 12,
    commentCap: o.commentCap ?? 15,
    commentReview: o.commentReview ?? true,
    joinCap: o.joinCap ?? 5,
  };
}

export interface MoveToInboxPlan {
  eligible: Lead[];
  alreadyInInbox: number;
  badLink: number;
}

/** Which leads can be moved to the Inbox (as "Not started")?
 * accountId null = Working as all: every account's leads. */
export function planMoveToInbox(state: AppState, accountId: string | null, onlyIds?: string[]): MoveToInboxPlan {
  const plan: MoveToInboxPlan = { eligible: [], alreadyInInbox: 0, badLink: 0 };
  for (const lead of state.leads) {
    if (accountId !== null && lead.accountId !== accountId) continue;
    if (onlyIds && !onlyIds.includes(lead.id)) continue;
    if (needsAttention(lead) || lead.status === "rejected" || lead.status === "completed") continue;
    if (leadHasChat(state, lead)) {
      plan.alreadyInInbox += 1;
      continue;
    }
    if (!isFacebookProfileUrl(lead.profileUrl.trim())) {
      plan.badLink += 1;
      continue;
    }
    plan.eligible.push(lead);
  }
  return plan;
}

/** Move leads to the Inbox as "Not started" chats. NOTHING is sent: you pick
 * a way afterwards ("Send first message" or "Let them message first"). */
export function moveLeadsToInbox(
  state: AppState,
  accountId: string,
  leads: Lead[],
  newId: (prefix: string) => string,
  now: string,
): { state: AppState; threadIds: string[] } {
  let next = state;
  const threadIds: string[] = [];
  for (const lead of leads) {
    // The thread always belongs to the lead's own account, so Working as
    // all moves BT3 leads into BT3's Inbox, not the active account's.
    if (!state.accounts.some((a) => a.id === lead.accountId) || leadHasChat(next, lead)) continue;
    const instr = effectiveInstructions(state, lead);
    const thread: ChatThread = {
      id: newId("thread"),
      accountId: lead.accountId,
      profileUrl: lead.profileUrl,
      profileName: lead.name,
      sourceType: lead.quoteWhere ?? "comment",
      sourceText: lead.quotedComment,
      sourceUrl: lead.sourcePostUrl ?? "",
      shortlistNote: lead.category ?? "",
      ...(instr.topic ? { topic: instr.topic } : {}),
      ...(instr.endGoal ? { endGoal: instr.endGoal } : {}),
      ...(lead.commentUrl ? { commentUrl: lead.commentUrl } : {}),
      status: "not-started",
      createdAt: now,
    };
    next = { ...next, threads: [thread, ...next.threads] };
    threadIds.push(thread.id);
  }
  return { state: next, threadIds };
}

/** The lead behind a chat (same account + profile link). */
export function leadForThread(state: AppState, thread: ChatThread): Lead | undefined {
  return state.leads.find((l) => l.accountId === thread.accountId && sameUrl(l.profileUrl, thread.profileUrl));
}

/** Clickable Facebook profile link for a chat. The thread's own
 * link first; a thread that lost its link (an empty re-upsert wiped
 * it) falls back to its lead — matched by link, else by name in the
 * same account — so every chat has a clickable profile link. */
export function profileUrlForThread(state: AppState, thread: ChatThread): string {
  if (thread.profileUrl) return thread.profileUrl;
  const byLink = leadForThread(state, thread);
  if (byLink?.profileUrl) return byLink.profileUrl;
  const name = thread.profileName.trim().toLowerCase();
  if (!name) return "";
  return (
    state.leads.find(
      (l) => l.accountId === thread.accountId && l.name.trim().toLowerCase() === name,
    )?.profileUrl ?? ""
  );
}

/** "Not started" -> started by the chosen way. Adds the first message (Messenger)
 * or just flips the status (comment flow: the agent writes the comment). */
export function startNotStartedChats(
  state: AppState,
  threadIds: string[],
  way: "messenger" | "comment",
  newId: (prefix: string) => string,
  now: string,
): { state: AppState; started: { thread: ChatThread; messageId: string; lead: Lead | undefined }[]; preparing: number } {
  let next = state;
  const started: { thread: ChatThread; messageId: string; lead: Lead | undefined }[] = [];
  let preparing = 0;
  for (const id of threadIds) {
    const thread = next.threads.find((t) => t.id === id);
    if (!thread || thread.status !== "not-started") continue;
    const lead = leadForThread(next, thread);
    // a wrong lead is never started; without a stated need there is no first message
    if (thread.audit || lead?.audit || (way === "messenger" && lead?.firstMessageState === "none")) continue;
    if (way === "messenger" && !firstMessageReady(lead)) {
      // no message yet (or an old one): the AI writes it first; the chat stays "Not started"
      if (lead) {
        preparing += 1;
        next = requestLeadFirstMessage(next, lead.id);
      }
      continue;
    }
    const messageId = newId("msg");
    const { hold: _h, ...clean } = thread;
    const updated: ChatThread = { ...clean, status: "active", channel: way };
    next = { ...next, threads: next.threads.map((t) => (t.id === id ? updated : t)) };
    if (way === "messenger") {
      const text = lead!.firstMessage!.trim(); // exactly the text shown in the panel
      const msg: ChatMessage = {
        id: messageId,
        threadId: id,
        role: "agent",
        text,
        createdAt: now,
        delivery: "pending-messenger",
        origin: lead!.firstMessageEdited ? "hand" : "ai",
        ...(lead!.firstMessageVersion ? { promptVersion: lead!.firstMessageVersion } : {}),
      };
      next = { ...next, chatMessages: [msg, ...next.chatMessages] };
    }
    started.push({ thread: updated, messageId, lead });
  }
  return { state: next, started, preparing };
}

/** A Problem chat is reached through a comment instead: it becomes a comment-channel chat and the
 * unsent first message goes away (nothing was sent). */
export function switchToCommentChannel(state: AppState, threadId: string): AppState {
  return {
    ...state,
    threads: state.threads.map((t) => (t.id === threadId ? { ...t, status: "active" as const, channel: "comment" as const } : t)),
    chatMessages: state.chatMessages.filter(
      (m) => m.threadId !== threadId || m.role !== "agent" || m.delivery === "sent",
    ),
  };
}

/** Put a thread back to "Not started" (the agent could not start it): no message stays behind. */
export function revertToNotStarted(state: AppState, threadId: string): AppState {
  return {
    ...state,
    threads: state.threads.map((t) => {
      if (t.id !== threadId) return t;
      const { channel: _c, ...rest } = t;
      return { ...rest, status: "not-started" as const };
    }),
    chatMessages: state.chatMessages.filter((m) => m.threadId !== threadId || m.delivery === "sent"),
  };
}

export interface StartedLeadChat {
  thread: ChatThread;
  messageId: string;
  lead: Lead;
}

/** Create a chat thread (first message = the lead's own message,
 * delivery pending-messenger) for every eligible lead. Pure: the
 * store then hands the batch to the agent, which sends them one at
 * a time with human pauses inside the daily cap. */
export function createLeadChats(
  state: AppState,
  accountId: string,
  leads: Lead[],
  newId: (prefix: string) => string,
  now: string,
): { state: AppState; started: StartedLeadChat[]; failed: number } {
  let next = state;
  const started: StartedLeadChat[] = [];
  let failed = 0;
  for (const lead of leads) {
    const text = lead.firstMessage?.trim() ?? "";
    if (!text || forbiddenText(text)) {
      failed += 1;
      continue;
    }
    const messageId = newId("msg");
    const instr = effectiveInstructions(state, lead);
    const r = createChatThread(
      next,
      {
        id: newId("thread"),
        profileUrl: lead.profileUrl,
        profileName: lead.name,
        sourceType: lead.quoteWhere ?? "comment",
        sourceText: lead.quotedComment,
        sourceUrl: lead.sourcePostUrl ?? "",
        shortlistNote: lead.category ?? "",
        firstMessageDelivery: "pending-messenger",
        firstMessageText: text,
        firstMessageOrigin: lead.firstMessageEdited ? ("hand" as const) : ("ai" as const),
        ...(lead.firstMessageVersion ? { firstMessagePromptVersion: lead.firstMessageVersion } : {}),
        ...(instr.topic ? { topic: instr.topic } : {}),
        ...(instr.endGoal ? { endGoal: instr.endGoal } : {}),
      },
      accountId,
      messageId,
      now,
    );
    if (!r.ok) {
      failed += 1;
      continue;
    }
    next = r.value.state;
    started.push({ thread: r.value.thread, messageId, lead });
  }
  return { state: next, started, failed };
}

/** Remove a lead from Leads (a wrong pick). Only when no chat exists
 * with this person - a started chat lives on in the Inbox. */
export function removeLead(state: AppState, leadId: string): AppState {
  const lead = state.leads.find((l) => l.id === leadId);
  if (!lead || leadHasChat(state, lead)) return state;
  return { ...state, leads: state.leads.filter((l) => l.id !== leadId) };
}

/** Store the opening message for a lead. `ready` also covers a message
 * you edited yourself. A message the AI finishes later never
 * overwrites one you already edited (only "pending" leads accept it). */
export function setLeadFirstMessage(
  state: AppState,
  leadId: string,
  text: string,
  firstMessageState: "ready" | "fallback",
  onlyIfPending = false,
  meta: { version?: string; edited?: boolean } = {},
): AppState {
  const lead = state.leads.find((l) => l.id === leadId);
  if (!lead) return state;
  if (onlyIfPending && lead.firstMessageState !== "pending") return state;
  const clean = text.trim();
  if (!clean) return state;
  if (
    lead.firstMessage === clean &&
    lead.firstMessageState === firstMessageState &&
    !meta.edited &&
    !meta.version
  )
    return state;
  return {
    ...state,
    leads: state.leads.map((l) => {
      if (l.id !== leadId) return l;
      const { firstMessageVersion: _v, ...rest } = l;
      return {
        ...rest,
        firstMessage: clean,
        firstMessageState,
        ...(meta.version ? { firstMessageVersion: meta.version } : {}),
        // a hand edit sticks; an AI rewrite keeps whatever flag was there
        ...(meta.edited ? { firstMessageEdited: true } : l.firstMessageEdited ? { firstMessageEdited: true } : {}),
      };
    }),
  };
}

/** Ask for a fresh AI-written opening message for this lead. */
/** Their own words state no need: the lead gets no first message and needs attention. */
export function setNoFirstMessage(state: AppState, leadId: string, reason: string): AppState {
  return {
    ...state,
    leads: state.leads.map((l) => {
      if (l.id !== leadId || l.firstMessageState !== "pending") return l;
      const { firstMessage: old, firstMessageVersion: _v, firstMessageEdited: _e, ...rest } = l;
      return { ...rest, firstMessageState: "none" as const, noMessageReason: reason, ...(old ? { oldFirstMessage: old } : {}) };
    }),
  };
}

/** The AI could not write a message: there is none (try again, or type your own). */
export function setFirstMessageFailed(state: AppState, leadId: string, error: string): AppState {
  return {
    ...state,
    leads: state.leads.map((l) => {
      if (l.id !== leadId || l.firstMessageState !== "pending") return l;
      const { firstMessage: old, firstMessageVersion: _v, firstMessageEdited: _e, ...rest } = l;
      return { ...rest, firstMessageState: "fallback" as const, noMessageReason: error, ...(old ? { oldFirstMessage: old } : {}) };
    }),
  };
}

export function requestLeadFirstMessage(state: AppState, leadId: string): AppState {
  if (!state.leads.some((l) => l.id === leadId)) return state;
  return {
    ...state,
    // "Write with AI" is an explicit request: the message is no longer "hand edited".
    leads: state.leads.map((l) => {
      if (l.id !== leadId) return l;
      const { firstMessageEdited: _e, ...rest } = l;
      return { ...rest, firstMessageState: "pending" };
    }),
  };
}

export function setLeadStatus(
  state: AppState,
  leadId: string,
  status: LeadStatus,
  now: string,
): AppState {
  const lead = state.leads.find((l) => l.id === leadId);
  if (!lead) return state;
  const next = {
    ...state,
    leads: state.leads.map((l) => (l.id === leadId ? { ...l, status } : l)),
  };
  if (status === "shortlisted")
    return withActivity(
      next,
      activity(
        "lead-shortlisted",
        lead.accountId,
        `Shortlisted ${lead.name}`,
        `act-${leadId}-${now}`,
        now,
      ),
    );
  if (status === "rejected")
    return withActivity(
      next,
      activity(
        "lead-rejected",
        lead.accountId,
        `Rejected ${lead.name}`,
        `act-${leadId}-${now}`,
        now,
      ),
    );
  return next;
}

/* ---------------- Read helpers ---------------- */

export function accountStats(state: AppState, accountId: string) {
  const leads = state.leads.filter((l) => l.accountId === accountId);
  return {
    sources: state.sources.filter((s) => s.joinedByAccountId === accountId).length,
    posts: state.posts.filter((p) => p.accountId === accountId).length,
    leads: leads.length,
    shortlisted: leads.filter((l) => l.status === "shortlisted").length,
  };
}

export function totals(state: AppState) {
  return {
    accounts: state.accounts.length,
    sources: state.sources.length,
    posts: state.posts.length,
    leads: state.leads.length,
    shortlisted: state.leads.filter((l) => l.status === "shortlisted").length,
  };
}

// ---------------------------------------------------------------------------
// Configurations
// ---------------------------------------------------------------------------

type Partial2<T> = { [K in keyof T]?: T[K] extends object ? Partial<T[K]> : T[K] };

/** Fill any missing fields (e.g. from data saved by an older version) with defaults. */
export function mergeSettings(
  defaults: Settings,
  saved: Partial2<Settings> | null | undefined,
): Settings {
  if (!saved || typeof saved !== "object") return defaults;
  return {
    ...defaults,
    ...saved,
    criteria: { ...defaults.criteria, ...saved.criteria },
    leadRules: { ...defaults.leadRules, ...saved.leadRules },
    sourcing: { ...defaults.sourcing, ...saved.sourcing },
    database: { ...defaults.database, ...saved.database },
  } as Settings;
}

const isWhole = (n: number, min: number) => Number.isInteger(n) && n >= min;
const isHttpUrl = (v: string) => {
  try {
    const u = new URL(v);
    return u.protocol === "http:" || u.protocol === "https:";
  } catch {
    return false;
  }
};

/** Check configurations before saving. Text fields are trimmed. */
export function validateSettings(input: Settings): Result<Settings> {
  const s: Settings = {
    ...input,
    model: input.model.trim(),
    ollamaUrl: input.ollamaUrl.trim().replace(/\/+$/, ""),
    geminiApiKey: input.geminiApiKey.trim(),
    agentUrl: input.agentUrl.trim().replace(/\/+$/, ""),
    database: {
      ...input.database,
      supabaseUrl: input.database.supabaseUrl.trim().replace(/\/+$/, ""),
      supabaseKey: input.database.supabaseKey.trim(),
      connectionString: input.database.connectionString.trim(),
    },
  };
  if (!s.model) return { ok: false, error: "Enter a model name." };
  if (!isHttpUrl(s.ollamaUrl))
    return { ok: false, error: "Ollama server URL must start with http:// or https://." };
  if (!isHttpUrl(s.agentUrl))
    return { ok: false, error: "Chat agent URL must start with http:// or https://." };
  const { defaultLeadsCount, preferredMinAge, gentleMinAge } = s.leadRules;
  if (!isWhole(defaultLeadsCount, 1))
    return { ok: false, error: "Default leads count must be a whole number, 1 or more." };
  if (!isWhole(gentleMinAge, 1) || !isWhole(preferredMinAge, 1))
    return { ok: false, error: "Ages must be whole numbers, 1 or more." };
  if (gentleMinAge > preferredMinAge)
    return {
      ok: false,
      error: "The gentle age must be lower than or equal to the full-match age.",
    };
  for (const [key, label] of [
    ["newChatCap", "New chats per day"],
    ["commentCap", "Comments per day"],
    ["joinCap", "Joins / follows per day"],
  ] as const) {
    const v = s.outreach?.[key];
    if (v !== undefined && !isWhole(v, 0)) return { ok: false, error: `${label} must be a whole number, 0 or more.` };
  }
  if (!isWhole(s.sourcing.minComments, 0))
    return { ok: false, error: "Min comments must be a whole number, 0 or more." };
  if (!isWhole(s.sourcing.minMembers, 0))
    return { ok: false, error: "Min members must be a whole number, 0 or more." };
  if (
    s.database.kind === "supabase" &&
    s.database.supabaseUrl &&
    !s.database.supabaseUrl.startsWith("https://")
  )
    return { ok: false, error: "Supabase URL must start with https://." };
  if (
    s.database.kind === "connection-string" &&
    s.database.connectionString &&
    !/^postgres(ql)?:\/\//i.test(s.database.connectionString)
  )
    return { ok: false, error: "Connection string must start with postgres:// or postgresql://." };
  return { ok: true, value: s };
}

/** How the age rule treats a person: full match, gentle match, or reject. */
export function ageVerdict(
  age: number,
  rules: Settings["leadRules"],
): "match" | "gentle" | "reject" {
  if (age >= rules.preferredMinAge) return "match";
  if (age >= rules.gentleMinAge) return "gentle";
  return "reject";
}

/** Whether a group/page meets the sourcing rules for joining. */
export function meetsSourcingRules(
  stats: { comments: number; members: number },
  rules: Settings["sourcing"],
): boolean {
  return stats.comments >= rules.minComments && stats.members >= rules.minMembers;
}

// ---------------------------------------------------------------------------
// Inbox — DM chats with shortlisted candidates (v1: in-app only)
// ---------------------------------------------------------------------------

/** Default instructions for replies. There is NO first-message template: every first message is
 * written by the AI for that one person, or typed by you. */
export const DEFAULT_CHAT_SCRIPT: ChatScript = {
  tone: "Friendly and short. Warm, personal, never pushy. One idea per message — no long paragraphs.",
  rules: [
    "Answer what they actually said.",
    "Never promise guaranteed returns or a fixed profit.",
    "Never ask for money, passwords, or account access.",
    "If they say no or stop replying, thank them and stop — do not chase.",
    "Keep every message under 3 short sentences.",
  ].join("\n"),
  goal: "Understand what the person needs and help with exactly that. Share details only when they ask.",
};

/** Saved scripts from older versions: only tone / rules / goal survive; the retired template,
 * self-introduction and the old default goal are dropped. */
export function mergeChatScript(saved: Partial<ChatScript> | null | undefined): ChatScript {
  const pick = (k: keyof ChatScript) => {
    const v = saved?.[k];
    return typeof v === "string" && v.trim() && !OLD_DEFAULT_GOAL.test(v) && !/first message|exact comment or post first/i.test(v)
      ? v
      : DEFAULT_CHAT_SCRIPT[k];
  };
  return { tone: pick("tone"), rules: pick("rules"), goal: pick("goal") };
}
const OLD_DEFAULT_GOAL = /safe first step in investing/i;

/** A Facebook profile link: facebook.com host with a profile path. */
export function isFacebookProfileUrl(raw: string): boolean {
  const value = raw.trim();
  if (!value) return false;
  let parsed: URL;
  try {
    parsed = new URL(/:\/\//.test(value) ? value : `https://${value}`);
  } catch {
    return false;
  }
  if (!parsed.hostname.toLowerCase().endsWith("facebook.com")) return false;
  // A profile link has a path beyond "/": /someone, /profile.php?id=…,
  // /groups/… is a group, not a person — those are not chats.
  const path = parsed.pathname.replace(/\/+$/, "");
  if (!path || path === "/") return false;
  if (path.startsWith("/groups/") || path.startsWith("/events/") || path.startsWith("/pages/"))
    return false;
  return true;
}

export interface CreateThreadInput {
  id: string;
  profileUrl: string;
  profileName: string;
  sourceType: InboxSourceType;
  sourceText: string;
  sourceUrl: string;
  shortlistNote: string;
  /** Delivery of the composed first message. Default "in-app" (a draft
   * only); the store passes "pending-messenger" when it hands the
   * message to the chat agent. */
  firstMessageDelivery?: ChatDelivery;
  /** The first message (written by the AI for this person, or typed by you). Without one the
   * chat is created "Not started" and nothing can be sent. */
  firstMessageText?: string;
  firstMessageOrigin?: "ai" | "hand";
  firstMessagePromptVersion?: string;
  /** What the AI should talk about / the end goal of this chat. */
  topic?: string;
  endGoal?: string;
}

export interface CreateThreadResult {
  state: AppState;
  thread: ChatThread;
  firstMessage: ChatMessage | null;
}

/**
 * Create a chat thread. Validates the profile link (must look like
 * a Facebook profile URL) and blocks a second active thread for the
 * same profile — one conversation per person. The agent's first
 * message is composed from the script; its delivery is "in-app" by
 * default (a draft only) and "pending-messenger" when the store
 * hands it to the chat agent — the poll then reports "sent" or
 * "failed" against the same message id.
 */
export function createChatThread(
  state: AppState,
  input: CreateThreadInput,
  accountId: string,
  messageId: string,
  now: string,
): Result<CreateThreadResult> {
  if (!state.accounts.some((a) => a.id === accountId)) {
    return { ok: false, error: "Account not found." };
  }
  const profileUrl = input.profileUrl.trim();
  if (!isFacebookProfileUrl(profileUrl)) {
    return {
      ok: false,
      error: "Enter a Facebook profile link, e.g. https://www.facebook.com/someone",
    };
  }
  const profileName = input.profileName.trim();
  if (!profileName) return { ok: false, error: "Enter the person's name." };
  const sourceText = input.sourceText.trim();
  if (!sourceText) {
    return { ok: false, error: "Paste the comment or post this person was shortlisted from." };
  }
  const sourceUrl = input.sourceUrl.trim();
  if (sourceUrl) {
    let parsed: URL;
    try {
      parsed = new URL(/:\/\//.test(sourceUrl) ? sourceUrl : `https://${sourceUrl}`);
    } catch {
      return { ok: false, error: "The source link must be a valid URL." };
    }
    if (!parsed.hostname.toLowerCase().endsWith("facebook.com")) {
      return { ok: false, error: "The source link must be a facebook.com URL." };
    }
  }
  const existing = state.threads.find(
    (t) =>
      t.accountId === accountId &&
      sameUrl(t.profileUrl, profileUrl) &&
      (t.status === "active" || t.status === "not-started"),
  );
  if (existing) {
    return { ok: false, error: `There is already an active chat with ${existing.profileName}.` };
  }
  const thread: ChatThread = {
    id: input.id,
    accountId,
    profileUrl,
    profileName,
    sourceType: input.sourceType,
    sourceText,
    sourceUrl,
    shortlistNote: input.shortlistNote.trim(),
    ...(input.topic?.trim() ? { topic: input.topic.trim() } : {}),
    ...(input.endGoal?.trim() ? { endGoal: input.endGoal.trim() } : {}),
    status: input.firstMessageText?.trim() ? "active" : "not-started",
    createdAt: now,
  };
  const text = input.firstMessageText?.trim() ?? "";
  const firstMessage: ChatMessage | null = text
    ? {
        id: messageId,
        threadId: thread.id,
        role: "agent",
        text,
        createdAt: now,
        delivery: input.firstMessageDelivery ?? "in-app",
        origin: input.firstMessageOrigin ?? "hand",
        ...(input.firstMessagePromptVersion ? { promptVersion: input.firstMessagePromptVersion } : {}),
      }
    : null;
  const next: AppState = {
    ...state,
    threads: [thread, ...state.threads],
    chatMessages: firstMessage ? [firstMessage, ...state.chatMessages] : state.chatMessages,
  };
  return {
    ok: true,
    value: {
      state: withActivity(
        next,
        activity(
          "chat-started",
          accountId,
          `Started a chat with ${profileName}`,
          `act-${thread.id}`,
          now,
        ),
      ),
      thread,
      firstMessage,
    },
  };
}

/**
 * Append one message to a thread. Agent messages are stored with
 * delivery "in-app" unless the caller explicitly passes
 * "pending-messenger" — nothing in v1 may pass that: there is no
 * live Messenger delivery yet, and a message must never be shown as
 * sent to Facebook when it was not.
 */
export function addChatMessage(
  state: AppState,
  input: { threadId: string; role: ChatMessageRole; text: string; id: string; now: string },
): Result<AppState> {
  const thread = state.threads.find((t) => t.id === input.threadId);
  if (!thread) return { ok: false, error: "Chat not found." };
  const text = input.text.trim();
  if (!text) return { ok: false, error: "Message is empty." };
  const message: ChatMessage = {
    id: input.id,
    threadId: input.threadId,
    role: input.role,
    text,
    createdAt: input.now,
    delivery: "in-app",
    ...(input.role === "agent" ? { origin: "hand" as const } : {}),
  };
  const next: AppState = { ...state, chatMessages: [...state.chatMessages, message] };
  return {
    ok: true,
    value:
      input.role === "candidate"
        ? withActivity(
          next,
          activity(
            "chat-reply",
            thread.accountId,
            `${thread.profileName} replied`,
            `act-${input.id}`,
            input.now,
          ),
        )
        : next,
  };
}

export function setThreadStatus(
  state: AppState,
  threadId: string,
  status: ChatThreadStatus,
): AppState {
  const thread = state.threads.find((t) => t.id === threadId);
  if (!thread || thread.status === status) return state;
  const next: AppState = {
    ...state,
    threads: state.threads.map((t) => (t.id === threadId ? { ...t, status } : t)),
  };
  return syncLeadWithThread(next, thread, status);
}

/** A completed chat means its lead is Completed too (the final push
 * is done); reopening the chat puts a completed lead back to New. */
function syncLeadWithThread(state: AppState, thread: ChatThread, status: ChatThreadStatus): AppState {
  const same = (l: Lead) => l.accountId === thread.accountId && sameUrl(l.profileUrl, thread.profileUrl);
  if (status === "completed" && state.leads.some((l) => same(l) && l.status !== "completed")) {
    return { ...state, leads: state.leads.map((l) => (same(l) ? { ...l, status: "completed" as const } : l)) };
  }
  if (status !== "completed" && state.leads.some((l) => same(l) && l.status === "completed")) {
    return { ...state, leads: state.leads.map((l) => (same(l) && l.status === "completed" ? { ...l, status: "new" as const } : l)) };
  }
  return state;
}

/** Save what the AI should talk about in this chat and its end goal. */
export function setThreadInstructions(
  state: AppState,
  threadId: string,
  instructions: { topic: string; endGoal: string },
): AppState {
  const thread = state.threads.find((t) => t.id === threadId);
  if (!thread) return state;
  const topic = instructions.topic.trim();
  const endGoal = instructions.endGoal.trim();
  if ((thread.topic ?? "") === topic && (thread.endGoal ?? "") === endGoal) return state;
  return {
    ...state,
    threads: state.threads.map((t) => {
      if (t.id !== threadId) return t;
      const { topic: _t, endGoal: _e, ...rest } = t;
      return { ...rest, ...(topic ? { topic } : {}), ...(endGoal ? { endGoal } : {}) };
    }),
  };
}

/** Save instructions on a lead (copied to its chat when the chat starts). */
export function setLeadInstructions(
  state: AppState,
  leadId: string,
  instructions: { topic: string; endGoal: string },
): AppState {
  const lead = state.leads.find((l) => l.id === leadId);
  if (!lead) return state;
  const topic = instructions.topic.trim();
  const endGoal = instructions.endGoal.trim();
  if ((lead.chatTopic ?? "") === topic && (lead.chatEndGoal ?? "") === endGoal) return state;
  return {
    ...state,
    leads: state.leads.map((l) => {
      if (l.id !== leadId) return l;
      const { chatTopic: _t, chatEndGoal: _e, ...rest } = l;
      return { ...rest, ...(topic ? { chatTopic: topic } : {}), ...(endGoal ? { chatEndGoal: endGoal } : {}) };
    }),
  };
}

/**
 * Delete a chat thread from LeadHunter: the thread and ALL its
 * messages go. This is local-only — it never touches Facebook; a
 * message already sent on Messenger stays sent. Deleting frees the
 * profile: a New chat with the same person is allowed again (the
 * one-active-chat-per-profile rule only blocks threads that still
 * exist). The agent is told separately (POST /chat/forget) so it
 * drops the thread from its watch list and rows too.
 */
export function deleteChatThread(
  state: AppState,
  threadId: string,
  now: string,
): Result<AppState> {
  const thread = state.threads.find((t) => t.id === threadId);
  if (!thread) return { ok: false, error: "Chat not found." };
  const next: AppState = {
    ...state,
    threads: state.threads.filter((t) => t.id !== threadId),
    chatMessages: state.chatMessages.filter((m) => m.threadId !== threadId),
  };
  return {
    ok: true,
    value: withActivity(
      next,
      activity(
        "chat-deleted",
        thread.accountId,
        `Deleted the chat with ${thread.profileName} — removed it from LeadHunter only`,
        `act-del-${threadId}-${now}`,
        now,
      ),
    ),
  };
}

/** Validate and save the editable chat script. */
export function updateChatScript(state: AppState, script: ChatScript): Result<AppState> {
  const next: ChatScript = {
    tone: script.tone.trim(),
    rules: script.rules.trim(),
    goal: script.goal.trim(),
  };
  if (!next.goal)
    return {
      ok: false,
      error: "The goal cannot be empty — the agent needs to know what it is pushing for.",
    };
  return { ok: true, value: { ...state, chatScript: next } };
}

/** All messages of one thread, oldest first. */
export function messagesForThread(state: AppState, threadId: string): ChatMessage[] {
  return state.chatMessages
    .filter((m) => m.threadId === threadId)
    .sort((a, b) => a.createdAt.localeCompare(b.createdAt));
}

/**
 * The thread's first message, when it is still unsent — an in-app
 * draft the agent never received, or a send the agent reported as
 * failed. The retry action re-sends exactly this message: never a
 * later message, and never one already sent or in flight.
 */
export function firstUnsentMessage(state: AppState, threadId: string): ChatMessage | null {
  const first = messagesForThread(state, threadId)[0];
  if (!first || first.role !== "agent") return null;
  return first.delivery === "in-app" || first.delivery === "failed" ? first : null;
}

/** Threads for one account, newest first. */
export function threadsForAccount(state: AppState, accountId: string): ChatThread[] {
  return state.threads
    .filter((t) => t.accountId === accountId)
    .sort((a, b) => b.createdAt.localeCompare(a.createdAt));
}

/**
 * Stale accounts are known but no longer served by any agent (e.g.
 * Master): their data is kept, never deleted — but their chats are
 * hidden everywhere (Inbox, Dashboard, sidebar badge, live refresh).
 */
export function isStaleAccount(state: AppState, accountId: string): boolean {
  return (state.staleAccountIds ?? []).includes(accountId);
}

export function visibleThreads<T extends { accountId: string }>(state: AppState, threads: T[]): T[] {
  return threads.filter((t) => !isStaleAccount(state, t.accountId));
}

/**
 * Max outbound chat messages per day for an account, from its age.
 * Age uses the Facebook account's own created date when the user set
 * it, else the date the account was created in LeadHunter (the
 * conservative fallback). Bands match the agent (chat.py):
 * under 3 days 0 (warmup), days 3–7: 12, days 8–14: 25, day 15+: 45.
 */
export function dailyChatLimit(account: Account, now: string): number {
  const base = account.facebookCreatedAt || account.createdAt.slice(0, 10);
  const start = new Date(`${base}T00:00:00.000Z`).getTime();
  const today = new Date(`${now.slice(0, 10)}T00:00:00.000Z`).getTime();
  if (Number.isNaN(start) || Number.isNaN(today)) return 0;
  const ageDays = Math.max(0, Math.floor((today - start) / 86_400_000));
  if (ageDays < 3) return 0;
  if (ageDays <= 7) return 12;
  if (ageDays <= 14) return 25;
  return 45;
}

/** Update one message's delivery (what the agent reported). */
export function markMessageDelivery(
  state: AppState,
  messageId: string,
  delivery: ChatDelivery,
): Result<AppState> {
  const message = state.chatMessages.find((m) => m.id === messageId);
  if (!message) return { ok: false, error: "Message not found." };
  if (message.delivery === delivery) return { ok: true, value: state };
  return {
    ok: true,
    value: {
      ...state,
      chatMessages: state.chatMessages.map((m) =>
        m.id === messageId ? { ...m, delivery } : m,
      ),
    },
  };
}

/** One live thread as the chat agent reports it (GET /chat/threads). */
export interface LiveChatThread {
  threadId: string;
  status: string;
  messengerThreadUrl?: string | null;
  /** Reply queue on the agent: pending / drafting / ready (null = none waiting). */
  replyState?: string | null;
  waitingSince?: string | null;
  /** messenger = a DM; comment = reached through a public comment. */
  channel?: "messenger" | "comment";
  /** Sent, but its Messenger link is not visible yet (recovered in the background). */
  linkPending?: boolean;
  /** Timeline lines: "Commented on post 10:15", "Reply received" ... (shot = screenshot file of a problem). */
  events?: { id: string; kind: string; text: string; createdAt: string; shot?: string; url?: string; resolved?: boolean }[];
  /** Round 3: what is wrong with this chat ('' = nothing), a plain sentence, and browser-help state. */
  problem?: string;
  problemText?: string;
  assist?: boolean;
  /** Round 4: sent, but not visible in Messenger yet (checked again later, never resent by itself). */
  unverified?: boolean;
  /** Bogus messages the agent deleted: the app removes them too. */
  removedMessageIds?: string[];
  /** Round 5: a reply waiting for your approval, why the chat ended, and the audit flag. */
  review?: { draft: string; reason: string; intent: string; close: boolean } | null;
  outcome?: string;
  audit?: { reason: string } | null;
  /** Why a first message was not sent ('' = nothing held). */
  hold?: string;
  holdReason?: string;
  holdCode?: string;
  route?: string;
  strategy?: string;
  contactState?: string;
  lastContactError?: string;
  nextAttemptAt?: string;
  accountId?: string;
  profileName?: string;
  profileUrl?: string;
  sourceType?: string;
  sourceText?: string;
  topic?: string;
  endGoal?: string;
  createdAt?: string;
  lastError?: string | null;
  /** Friend request sent from this chat: '' | 'sent' | 'friends'. */
  friend?: string;
  /** Automatic friend-request position: queued | trying | sent | friends | failed | capped | waiting | off | blocked | unavailable. */
  friendStatus?: string;
  friendDetail?: string;
  accountRest?: string;
  /** The comment flow state of this chat (null for a plain Messenger chat). */
  comment?: {
    state: string;
    draft: string;
    postedText: string;
    review: boolean;
    commentUrl: string;
    postedUrl?: string;
    postUrl: string;
    lastError: string;
    commentedAt: string | null;
  } | null;
  messages: {
    id: string;
    role: ChatMessageRole;
    text: string;
    delivery: ChatDelivery;
    sentAt?: string | null;
    /** When the message was stored on the agent (a reply's real time). */
    createdAt?: string | null;
    sendStage?: string | null;
    sendStageSince?: string | null;
    sendStageDetail?: string | null;
  }[];
}

/**
 * How long a send has sat at its current stage ("45s", "2m 05s").
 * Null when the stage has no start time.
 */
export function formatStageAge(
  sinceIso: string | null | undefined,
  nowMs: number,
): string | null {
  if (!sinceIso) return null;
  const since = Date.parse(sinceIso);
  if (Number.isNaN(since)) return null;
  const secs = Math.max(0, Math.floor((nowMs - since) / 1000));
  if (secs < 60) return `${secs}s`;
  return `${Math.floor(secs / 60)}m ${String(secs % 60).padStart(2, "0")}s`;
}

const stageDisplay = (stage: string) =>
  stage.charAt(0).toUpperCase() + stage.slice(1);

/**
 * Honest per-message delivery label — never claims a send that did
 * not happen. A send in flight shows the agent's live stage plus
 * how long it has sat there ("Agent: Opening chat… · 45s"); a
 * failed send shows the agent's plain reason. "Sending to
 * Messenger…" is only the initial state before the first stage
 * arrives from the agent.
 */
export function sendStatusCaption(m: ChatMessage, nowMs: number): string {
  if (m.role === "candidate") {
    return m.delivery === "received" ? "Reply from Messenger" : "Reply recorded in-app";
  }
  switch (m.delivery) {
    case "sent":
      return "Sent to Messenger";
    case "failed":
      return m.sendStageDetail
        ? `Failed — ${m.sendStageDetail}`
        : "Failed to send to Messenger";
    case "pending-messenger": {
      if (m.sendStageDetail && /retry/i.test(m.sendStageDetail)) {
        return `Auto retrying — ${m.sendStageDetail}`;
      }
      if (m.sendStage) {
        const age = formatStageAge(m.sendStageSince, nowMs);
        return age
          ? `Agent: ${stageDisplay(m.sendStage)}… · ${age}`
          : `Agent: ${stageDisplay(m.sendStage)}…`;
      }
      return "Sending to Messenger…";
    }
    default:
      return "Agent draft · In-app only — not sent to Messenger";
  }
}

/**
 * Merge the agent's live thread states into the store. Messages are
 * matched by id: an existing message only ever changes its delivery
 * (pending → sent / failed) and its send-stage trail, and unknown
 * ids are appended — but only for threads that exist in this app (an
 * agent row the user deleted here is ignored). Returns the unchanged
 * state reference when nothing changed, so a quiet poll costs no
 * re-render.
 */
export function mergeLiveThreads(state: AppState, live: LiveChatThread[]): AppState {
  const JUNK = /^(messenger|all chats loaded\.?|notifications|see previous notifications|unread message:.*|messages and calls are secured.*|your contacts|meta ai|you unsent a message|reacted .*to your message)$/i;
  const gone = new Set(live.flatMap((t) => t.removedMessageIds ?? []));
  // The agent took an unsent message back (Stop, Cancel, or the pre-send check).
  for (const thread of live) {
    if (thread.status !== "not-started") continue;
    const mine = state.chatMessages.filter((m) => m.threadId === thread.threadId);
    if (!mine.some((m) => gone.has(m.id)) || mine.some((m) => m.delivery === "sent" || m.delivery === "received")) continue;
    if (state.threads.find((t) => t.id === thread.threadId)?.status === "not-started") continue;
    state = revertToNotStarted(state, thread.threadId);
  }
  if (gone.size > 0 && state.chatMessages.some((m) => gone.has(m.id)))
    state = { ...state, chatMessages: state.chatMessages.filter((m) => !gone.has(m.id)) };
  if (state.chatMessages.some((m) => m.role === "candidate" && JUNK.test(m.text.trim()))) state = { ...state, chatMessages: state.chatMessages.filter((m) => !(m.role === "candidate" && JUNK.test(m.text.trim()))) };
  // New inbound client adopted by the agent (they messaged first):
  // create the Inbox chat here so it is visible and handled like any
  // other client. Only agent-adopted inbound rows are created this
  // way - a deleted hunted chat is never resurrected.
  for (const thread of live) {
    if (thread.sourceType !== "inbound") continue;
    if (state.threads.some((t) => t.id === thread.threadId)) continue;
    state = {
      ...state,
      threads: [...state.threads, {
        id: thread.threadId,
        accountId: thread.accountId ?? "",
        profileUrl: thread.profileUrl ?? "",
        profileName: thread.profileName ?? "New client",
        sourceType: "inbound" as const,
        sourceText: thread.sourceText ?? "",
        sourceUrl: thread.messengerThreadUrl ?? "",
        shortlistNote: "Messaged first after viewing the profile",
        topic: thread.topic ?? "",
        endGoal: thread.endGoal ?? "",
        status: "active" as const,
        channel: "messenger" as const,
        createdAt: thread.createdAt || new Date().toISOString(),
      }],
    };
  }
  const byId = new Map(state.chatMessages.map((m) => [m.id, m]));
  let changed = false;
  const next = new Map<string, ChatMessage>();
  for (const m of state.chatMessages) next.set(m.id, m);
  for (const thread of live) {
    if (!state.threads.some((t) => t.id === thread.threadId)) continue;
    for (const lm of thread.messages) {
      if (gone.has(lm.id)) continue;
      const existing = byId.get(lm.id);
      if (existing) {
        // The agent always sends the stage keys (null when a message
        // was never staged, or after an agent restart cleared the
        // in-memory trail) — an explicit null clears a stale stage
        // instead of leaving it on screen with a growing age.
        const stageChanged =
          lm.sendStage !== undefined &&
          (existing.sendStage ?? null) !== (lm.sendStage ?? null);
        const sinceChanged =
          lm.sendStageSince !== undefined &&
          (existing.sendStageSince ?? null) !== (lm.sendStageSince ?? null);
        const detailChanged =
          lm.sendStageDetail !== undefined &&
          (existing.sendStageDetail ?? null) !== (lm.sendStageDetail ?? null);
        if (
          existing.delivery !== lm.delivery ||
          (lm.role === "agent" && !!lm.text && existing.text !== lm.text) ||
          stageChanged ||
          sinceChanged ||
          detailChanged
        ) {
          next.set(lm.id, {
            ...existing,
            text: lm.role === "agent" && lm.text ? lm.text : existing.text,
            delivery: lm.delivery,
            sendStage: lm.sendStage ?? null,
            sendStageSince: lm.sendStageSince ?? null,
            sendStageDetail: lm.sendStageDetail ?? null,
          });
          changed = true;
        }
        continue;
      }
      if (!lm.text.trim() || JUNK.test(lm.text.trim())) continue;
      next.set(lm.id, {
        id: lm.id,
        threadId: thread.threadId,
        role: lm.role,
        text: lm.text,
        createdAt: lm.createdAt || lm.sentAt || new Date().toISOString(),
        delivery: lm.delivery,
        sendStage: lm.sendStage ?? null,
        sendStageSince: lm.sendStageSince ?? null,
        sendStageDetail: lm.sendStageDetail ?? null,
      });
      changed = true;
    }
  }
  // The agent declares a chat Completed when the person did what your
  // end goal asks: the chat and its lead become Completed here too.
  let result: AppState = changed ? { ...state, chatMessages: [...next.values()] } : state;
  // The agent moved this client to another account (cross-account fallback): the Inbox must show the
  // account that now owns the chat, and the chat must appear under that account's filter.
  for (const thread of live) {
    const t = result.threads.find((x) => x.id === thread.threadId);
    if (t && thread.accountId && t.accountId !== thread.accountId && result.accounts.some((a) => a.id === thread.accountId)) {
      result = { ...result, threads: result.threads.map((x) => (x.id === t.id ? { ...x, accountId: thread.accountId as string } : x)) };
    }
  }
  // How the person is reached (a comment can turn into a Messenger chat when they write first).
  for (const thread of live) {
    const t = result.threads.find((x) => x.id === thread.threadId);
    if (t && thread.channel && t.channel !== thread.channel && t.status !== "not-started") {
      result = { ...result, threads: result.threads.map((x) => (x.id === t.id ? { ...x, channel: thread.channel as "messenger" | "comment" } : x)) };
    }
  }
  for (const thread of live) {
    const t = result.threads.find((x) => x.id === thread.threadId);
    if (t && thread.status === "completed" && t.status !== "completed") {
      result = setThreadStatus(result, t.id, "completed");
    }
  }
  // It did go out after all (Stop came too late): the chat is not "Not started".
  for (const thread of live) {
    const t = result.threads.find((x) => x.id === thread.threadId);
    if (t?.status === "not-started" && thread.status === "active" && thread.messages.some((m) => m.role === "agent" && m.delivery === "sent")) {
      result = { ...result, threads: result.threads.map((x) => (x.id === t.id ? { ...x, status: "active" as const } : x)) };
    }
  }
  // "Done - not a fit" (applied once: reopening the chat by hand stays your choice) and audit flags.
  for (const thread of live) {
    let t = result.threads.find((x) => x.id === thread.threadId);
    if (!t) continue;
    if (thread.outcome === "not-a-fit" && t.outcome !== "not-a-fit" && t.status !== "not-started") {
      result = setThreadStatus(result, t.id, "done");
      result = { ...result, threads: result.threads.map((x) => (x.id === thread.threadId ? { ...x, outcome: "not-a-fit" } : x)) };
      t = result.threads.find((x) => x.id === thread.threadId)!;
    }
    if (thread.hold !== undefined && (t.hold ?? "") !== thread.hold) {
      const hold = thread.hold;
      result = {
        ...result,
        threads: result.threads.map((x) => {
          if (x.id !== thread.threadId) return x;
          const { hold: _h, ...rest } = x;
          return hold ? { ...rest, hold } : rest;
        }),
      };
      t = result.threads.find((x) => x.id === thread.threadId)!;
    }
    if (thread.audit !== undefined && (t.audit?.reason ?? null) !== (thread.audit?.reason ?? null)) {
      const flag = thread.audit;
      result = {
        ...result,
        threads: result.threads.map((x) => {
          if (x.id !== thread.threadId) return x;
          const { audit: _a, ...rest } = x;
          return flag ? { ...rest, audit: { reason: flag.reason } } : rest;
        }),
      };
    }
  }
  return result;
}

// ---------------------------------------------------------------------
// Round 4: exact comment links for leads / chats saved without a comment id
// ---------------------------------------------------------------------
export const hasCommentId = (url: string | undefined | null): boolean => /[?&](reply_)?comment_id=\d+/.test(url ?? "");

export interface CommentLinkQuery {
  key: string;
  profileUrl: string;
  name: string;
  postUrl: string;
  postId: string;
  texts: string[];
}

/** Leads and chats that came from a comment but only know the post link. */
export function missingCommentLinks(state: AppState): CommentLinkQuery[] {
  const out: CommentLinkQuery[] = [];
  for (const l of state.leads) {
    if (l.quoteWhere === "post" || hasCommentId(l.commentUrl) || !l.sourcePostUrl) continue;
    out.push({
      key: `lead:${l.id}`,
      profileUrl: l.profileUrl,
      name: l.name,
      postUrl: l.sourcePostUrl,
      postId: l.sourcePostId ?? "",
      texts: [l.quotedComment ?? ""],
    });
  }
  for (const t of state.threads) {
    if (t.sourceType === "post" || hasCommentId(t.commentUrl) || !t.sourceUrl) continue;
    out.push({
      key: `thread:${t.id}`,
      profileUrl: t.profileUrl,
      name: t.profileName,
      postUrl: t.sourceUrl,
      postId: "",
      texts: [t.sourceText],
    });
  }
  return out;
}

/** Store the found links on the leads and chats (a chat also takes its lead's link). */
export function applyCommentLinks(state: AppState, links: { key: string; commentUrl: string; commentId: string }[]): AppState {
  const by = new Map(links.filter((l) => hasCommentId(l.commentUrl)).map((l) => [l.key, l]));
  if (by.size === 0) return state;
  const leads = state.leads.map((l) => {
    const f = by.get(`lead:${l.id}`);
    return f ? { ...l, commentUrl: f.commentUrl, commentId: f.commentId } : l;
  });
  const next = { ...state, leads };
  const threads = state.threads.map((t) => {
    if (hasCommentId(t.commentUrl)) return t;
    const url = by.get(`thread:${t.id}`)?.commentUrl ?? leadForThread(next, t)?.commentUrl;
    return hasCommentId(url) ? { ...t, commentUrl: url as string } : t;
  });
  return { ...next, threads };
}

// ---------------------------------------------------------------------
// Round 5: the audit of existing leads and chats
// ---------------------------------------------------------------------
const NOT_A_PERSON = new Set(
  "groups pages watch profile.php photo photos posts permalink.php story.php hashtag share reel reels events marketplace people friends stories gaming login help policies".split(" "),
);

/** Same key as the agent's person_ident (analysis_engine.py). */
export function personKey(url: string): string {
  const u = (url ?? "").trim();
  const m = u.match(/\/user\/(\d{5,})/) ?? (u.includes("profile.php") ? u.match(/[?&]id=(\d{5,})/) : null);
  if (m) return `id:${m[1]}`;
  const seg = u.match(/^https?:\/\/[^/]+\/([^/?#]+)/)?.[1];
  return seg && !NOT_A_PERSON.has(seg.toLowerCase()) ? `u:${seg.toLowerCase()}` : "";
}

export interface AuditPerson {
  personKey: string;
  name: string;
  state: "queued" | "ok" | "flagged" | "dismissed" | "error";
  reason: string;
  /** Your own decision ("good" / "not"): final. */
  manual?: string;
  /** A real piece of the person's own words. */
  quote: string;
  /** False = the quoted text we stored was written by someone else. */
  claimOk: boolean;
  claimedText: string;
}

/** Apply the agent's audit to leads and chats. Nothing is deleted: a message that must not be
 * used moves to oldFirstMessage, a wrong quote is replaced by the person's own words. */
export function applyAudit(state: AppState, people: AuditPerson[]): AppState {
  const by = new Map(people.map((p) => [p.personKey, p]));
  let changed = false;
  const leads = state.leads.map((l) => {
    const p = by.get(personKey(l.profileUrl));
    if (!p || p.state === "queued" || p.state === "error") return l;
    if (p.state === "flagged") {
      if (l.audit?.reason === p.reason && !l.firstMessage) return l;
      changed = true;
      const { firstMessage: old, firstMessageVersion: _v, firstMessageEdited: _e, noMessageReason: _n, ...rest } = l;
      return {
        ...rest,
        audit: { reason: p.reason },
        firstMessageState: "none" as const,
        ...(old ? { oldFirstMessage: old } : {}),
      };
    }
    let next = l;
    if (l.audit) {
      const { audit: _a, noMessageReason: _n, ...rest } = l;
      next = { ...rest, firstMessageState: "pending" };
      changed = true;
    }
    // the stored quote was someone else's: use their own words and rewrite the message
    if (!p.claimOk && p.quote && next.quotedComment === p.claimedText && next.quotedComment !== p.quote) {
      const { firstMessage: old, firstMessageVersion: _v, firstMessageEdited: _e, ...rest } = next;
      next = { ...rest, quotedComment: p.quote, firstMessageState: "pending", ...(old ? { oldFirstMessage: old } : {}) };
      changed = true;
    }
    return next;
  });
  const threads = state.threads.map((t) => {
    const p = by.get(personKey(t.profileUrl));
    if (!p || p.state === "queued" || p.state === "error") return t;
    if (p.state === "flagged") {
      if (t.audit?.reason === p.reason) return t;
      changed = true;
      return { ...t, audit: { reason: p.reason } };
    }
    let next = t;
    if (t.audit) {
      const { audit: _a, ...rest } = t;
      next = rest;
      changed = true;
    }
    if (!p.claimOk && p.quote && next.sourceText === p.claimedText && next.sourceText !== p.quote) {
      next = { ...next, sourceText: p.quote };
      changed = true;
    }
    return next;
  });
  return changed ? { ...state, leads, threads } : state;
}

/** Leads the agent has not audited yet. */
export function auditItems(state: AppState, known: Set<string>) {
  return state.leads
    .filter((l) => {
      const k = personKey(l.profileUrl);
      return !!k && !known.has(k) && !l.sheet; // your sheet already vouches for them
    })
    .map((l) => ({
      profileUrl: l.profileUrl,
      name: l.name,
      accountId: l.accountId,
      claimedText: l.quotedComment ?? "",
      where: l.quoteWhere ?? "comment",
      ...(l.query ? { criteria: l.query } : {}),
    }));
}
