import { describe, expect, it } from "vitest";

import { jobProgress } from "@/components/sourcing-shared";
import { translateAgentText } from "@/lib/i18n-agent";
import type { AgentJob } from "@/lib/sourcing-client";

const job = (o: Partial<AgentJob>): AgentJob => ({
  id: "j", kind: "sync", sourceId: null, postId: null, status: "running", postsProcessed: 0, newPosts: 0,
  startedAt: null, finishedAt: null, error: null, message: null, ...o,
});

describe("agent texts in Chinese mode", () => {
  it("translates the sentences the agent writes", () => {
    expect(translateAgentText("First message sent on Messenger", "zh")).toContain("Messenger");
    expect(translateAgentText("First message sent on Messenger", "zh")).not.toBe("First message sent on Messenger");
    expect(translateAgentText("Could not open the right chat with Maalik Saad. The agent tried 3 ways and did not type anything.", "zh")).toContain("Maalik Saad");
    expect(translateAgentText("Daily comment cap reached (15) - will continue tomorrow", "zh")).toContain("15");
    expect(translateAgentText("This person cannot be messaged (privacy settings, or not available on Messenger).", "zh")).toContain("无法");
  });
  it("English stays as it is, unknown lines are never blank", () => {
    expect(translateAgentText("First message sent on Messenger", "en")).toBe("First message sent on Messenger");
    expect(translateAgentText("something new the agent says", "zh")).toBe("something new the agent says");
    expect(translateAgentText("", "zh")).toBe("");
  });
});

describe("real progress of Sync All / Scrap", () => {
  it("shows posts and comments done, not only 'Syncing posts'", () => {
    expect(jobProgress(job({ kind: "sync", postsProcessed: 5, postsTotal: 23, commentsDone: 312 }))).toBe("5 / 23 posts · 312 comments");
    expect(jobProgress(job({ kind: "scrape", postsProcessed: 2, postsTotal: 20 }))).toBe("2 / 20 posts");
    expect(jobProgress(job({ kind: "sync", status: "queued" }))).toBe("");
  });
});
