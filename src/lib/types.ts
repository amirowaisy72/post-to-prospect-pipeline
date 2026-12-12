// LeadHunter domain types. These mirror the future REST API payloads.

export type AccountStatus = "active" | "paused" | "blocked";

export interface Account {
  id: string;
  name: string;
  facebookName: string;
  status: AccountStatus;
  createdAt: string;
  /** When the Facebook account itself was created (YYYY-MM-DD).
   * Drives the daily chat cap (see dailyChatLimit). Null = unknown,
   * then the app account's createdAt is used (conservative). */
  facebookCreatedAt: string | null;
}

export type SourceType = "group" | "page" | "profile";
/** requested = join request sent, waiting for an admin; following = a page we follow;
 * questions = the group asks join questions and needs YOUR answers. */
export type SourceStatus = "joined" | "not-joined" | "requested" | "following" | "questions";

export interface Source {
  id: string;
  name: string;
  type: SourceType;
  /** Empty for sources added by number (the API will fill in real links later). */
  url: string;
  /** How many groups/pages this entry stands for; null for single linked sources. */
  quantity?: number | null;
  memberCount: number;
  status: SourceStatus;
  joinedByAccountId: string | null;
  lastScrapedAt: string | null;
}

export interface Person {
  name: string;
  url: string;
}

export interface Reply {
  author: Person;
  text: string;
  postedAt: string | null;
  postedAtLabel: string;
}

export interface Comment {
  author: Person;
  text: string;
  /** Exact time when Facebook exposes it (timestamp tooltip), else the relative label computed against collection time (approximate). */
  postedAt: string | null;
  /** The visible relative label as shown, e.g. "5d". Always kept, even when postedAt is exact. */
  postedAtLabel: string;
  replies: Reply[];
}

export interface PostData {
  id: string;
  sourceId: string;
  accountId: string;
  postUrl: string;
  author: Person;
  text: string;
  comments: Comment[];
  collectedAt: string;
  /** Last time a Sync re-visited this post and merged new activity (null = never synced). */
  lastSyncedAt: string | null;
}

export type LeadPriority = "rich-beginner" | "rich-experienced" | "other";
export type LeadStatus = "new" | "shortlisted" | "rejected" | "completed";

export interface Lead {
  /** Taken from the Google Sheet: where it is there, and whether you skipped it in the queue. */
  sheet?: { tab: string; profile: string; row: number; skipped?: boolean };
  /** What was already written back into that sheet. */
  sheetDone?: { friend?: string; chat?: string; push?: string };
  id: string;
  name: string;
  profileUrl: string;
  priority: LeadPriority;
  /** Category tag from the analysis training (e.g. "beginner"). */
  category?: string;
  reason: string;
  quotedComment: string;
  sourcePostUrl?: string;
  sourcePostTitle?: string;
  sourcePostId: string;
  accountId: string;
  status: LeadStatus;
  /** Where the quote came from: the person's own post or a comment. */
  quoteWhere?: "post" | "comment" | "reaction" | "member" | "reply";
  /** Short context (the post the comment was under) for the first message. */
  contextText?: string;
  /** Instructions copied to the chat when it starts (what to talk about / end goal). */
  chatTopic?: string;
  chatEndGoal?: string;
  /** The opening message that travels with this lead (editable). */
  firstMessage?: string;
  /** pending = the local AI is still writing it; ready = written by
   * the AI or edited by you; fallback = the AI was unavailable and a
   * plain template was used (you can regenerate). */
  /** "none" = no message is written: their own words state no need, or the audit flagged them.
   * "fallback" = the AI could not write one (the text stays empty - there is no template). */
  /** The analysis query that found this person (the audit uses the same verdict). */
  firstMessageState?: "pending" | "ready" | "fallback" | "none";
  query?: string;
  /** Why there is no first message. */
  noMessageReason?: string;
  /** A stored opening message that must not be used any more (kept, never sent). */
  oldFirstMessage?: string;
  /** "Wrong lead (auto-audit)": not a seeker, or their need is not what you offer. */
  audit?: { reason: string };
  /** Prompt version the AI used for firstMessage. A different (older)
   * version means the message is regenerated just before the chat starts. */
  firstMessageVersion?: string;
  /** You edited the message by hand: it is never regenerated or overwritten. */
  firstMessageEdited?: boolean;
  /** Exact link to the comment/post this person was found in ('' = re-sync to get it). */
  /** Facebook id of the exact comment / reply this lead came from. */
  commentId?: string;
  commentUrl?: string;
}

export type AiProvider = "ollama" | "gemini";

/** Which dropdown choice of the Google Sheet's last column means what ("" = leave it). */
export interface SheetPushMap {
  completed: string;
  notFit: string;
  noResponse: string;
}

export interface LeadCriteria {
  richBeginner: string;
  richExperienced: string;
  reject: string;
}

export interface LeadRules {
  /** How many leads to aim for in one analysis run. */
  defaultLeadsCount: number;
  /** People this age or older are a full match. */
  preferredMinAge: number;
  /** From this age up to preferredMinAge - 1 is a gentle match; younger is rejected. */
  gentleMinAge: number;
}

export interface SourcingRules {
  /** Minimum comments a group/page should show before joining it. */
  minComments: number;
  /** Minimum members a group/page should have before joining it. */
  minMembers: number;
}

export type DatabaseKind = "supabase" | "connection-string";

export interface DatabaseConfig {
  kind: DatabaseKind;
  supabaseUrl: string;
  supabaseKey: string;
  connectionString: string;
}

export interface OutreachSettings {
  /** New Messenger chats per day (Facebook's message-request limit is lower than ours). */
  newChatCap?: number;
  /** Public comments per day (comment flow). */
  commentCap?: number;
  /** Comment flow: the AI drafts, you approve each comment with one click. */
  commentReview?: boolean;
  /** Group joins / page follows per day. */
  joinCap?: number;
}

export interface Settings {
  provider: AiProvider;
  model: string;
  ollamaUrl: string;
  geminiApiKey: string;
  /** Stage 2: the stronger local model that re-checks the best candidates ("" = automatic). */
  verifyModel?: string;
  /** The local model that writes first messages and replies ("" = automatic). */
  writeModel?: string;
  /** Every AI reply waits for your one-click approval (default ON). */
  reviewReplies?: boolean;
  /** Local chat agent (run-agent.bat) the Inbox talks to. */
  agentUrl: string;
  /** Outreach limits (optional; see outreachSettings() for defaults). */
  outreach?: OutreachSettings;
  criteria: LeadCriteria;
  leadRules: LeadRules;
  sourcing: SourcingRules;
  database: DatabaseConfig;
  sheetPush?: SheetPushMap;
}

export type ActivityType =
  | "account-created"
  | "account-deleted"
  | "source-added"
  | "source-collected"
  | "source-deleted"
  | "source-joined"
  | "post-collected"
  | "analysis-finished"
  | "lead-shortlisted"
  | "lead-rejected"
  | "source-scraped"
  | "source-synced"
  | "chat-started"
  | "chat-reply"
  | "chat-deleted";

export interface Activity {
  id: string;
  type: ActivityType;
  accountId: string;
  message: string;
  at: string;
}

/* ---------------- Inbox (DM chats with shortlisted candidates) ---------------- */

/** Which kind of Facebook activity the person was shortlisted from. */
export type InboxSourceType = "comment" | "post" | "reaction" | "member" | "reply" | "inbound";

/** active = the agent chats; done = you closed it; completed = the end
 * goal was reached (the AI never writes to it again). */
export type ChatThreadStatus = "not-started" | "active" | "done" | "completed";

export interface ChatThread {
  id: string;
  accountId: string;
  /** Facebook profile link of the candidate. */
  profileUrl: string;
  profileName: string;
  sourceType: InboxSourceType;
  /** The comment/post text the person was shortlisted from. */
  sourceText: string;
  /** Link to the comment/post the person was shortlisted from. */
  sourceUrl: string;
  /** Optional note about why this person was shortlisted. */
  shortlistNote: string;
  /** Your instruction: what the AI should talk about in this chat. */
  topic?: string;
  /** Your instruction: the end goal. When the person does it, the chat is Completed. */
  endGoal?: string;
  status: ChatThreadStatus;
  createdAt: string;
  /** How this person is reached: a Messenger DM or a public comment. Set when the chat starts. */
  channel?: "messenger" | "comment";
  /** Exact link to the comment the person was found from ('' = old record, re-sync). */
  commentUrl?: string;
  /** "Wrong lead (auto-audit)": nothing automatic is sent to this chat. */
  audit?: { reason: string };
  /** Why the first message was not sent ("Needs your review"). */
  hold?: string;
  /** Duplicate review: another account already tried this person.
   * Never a rejection — Inbox shows which account and how far it
   * got, with a Continue button to take over after review. */
  duplicateReview?: {
    duplicateOf: string;
    accountId: string;
    profileName: string;
    stage: string;
    friendStatus: string;
    strategy: string;
    contactState: string;
    /** Plain words: "Account BT1 already tried this person — Friend request sent · comment contact started". */
    pointReached: string;
    lastEvent?: string;
  };
  /** "not-a-fit" = closed after they said no / were not a fit. */
  outcome?: string;
  /** A friend request was sent to this person from LeadHunter. */
  friend?: "sent" | "friends";
}

export type ChatMessageRole = "agent" | "candidate" | "system";

/**
 * How a message relates to Facebook Messenger.
 * "in-app" = a draft stored in LeadHunter only, never sent.
 * "pending-messenger" = handed to the chat agent, delivery unknown yet.
 * "sent" = the agent confirmed it in Messenger after a reload.
 * "failed" = the agent could not send it.
 * "received" = a reply the agent read from Messenger.
 */
export type ChatDelivery =
  | "in-app"
  | "pending-messenger"
  | "sent"
  | "failed"
  | "received";

export interface ChatMessage {
  /** Who wrote an outgoing message: the AI (with its prompt version) or you. */
  origin?: "ai" | "hand";
  promptVersion?: string;
  id: string;
  threadId: string;
  role: ChatMessageRole;
  text: string;
  createdAt: string;
  delivery: ChatDelivery;
  /** Live send stage from the agent (first-message send only):
   * which step the send sits at, when it entered it, and the plain
   * failure reason. Null until the send starts. */
  sendStage?: string | null;
  sendStageSince?: string | null;
  sendStageDetail?: string | null;
}

/** The editable chat script the agent follows in every thread. */
export interface ChatScript {
  /** Tone and style rules for every reply. */
  tone: string;
  /** Hard rules the agent must never break. */
  rules: string;
  /** The end goal of every conversation. */
  goal: string;
}

export interface AppState {
  accounts: Account[];
  sources: Source[];
  posts: PostData[];
  leads: Lead[];
  activity: Activity[];
  settings: Settings;
  activeAccountId: string;
  defaultAccountId: string;
  /** Working-as-all mode: persists across tabs/reload until one account is chosen. */
  workingAsAll?: boolean;
  /** Browser-local accounts the agent no longer serves/maps. Their
   * records and data are retained, but they are hidden from the
   * Working-as selector until mapped/served again. */
  staleAccountIds?: string[];
  /** Local account ids present at first agent reconciliation. New
   * accounts created later are not marked stale merely because they
   * have not been mapped yet. */
  agentKnownAccountIds?: string[];
  threads: ChatThread[];
  chatMessages: ChatMessage[];
  chatScript: ChatScript;
  /** Default chat instructions (Leads > Chat settings). Applied to NEW
   * chats pushed from Leads; a lead's own instructions win. */
  chatDefaults?: ChatInstructions;
}

export interface ChatInstructions {
  /** What to talk about. */
  topic: string;
  /** The end goal of the chat. */
  endGoal: string;
}
