import { describe, expect, it } from "vitest";

import { cleanFbLink, isProfileUrl } from "@/components/fb-link";

/** Priya Sharma (12 Dec): legacy comment link was her profile, so
 * "Check it on Facebook" opened only the profile, not the comment. */
describe("fb-link legacy profile fallback", () => {
  it("rejects profile-only links", () => {
    expect(isProfileUrl("https://www.facebook.com/profile.php?id=61596577853623")).toBe(true);
    expect(isProfileUrl("https://www.facebook.com/priya.sharma")).toBe(true);
    expect(cleanFbLink("https://www.facebook.com/profile.php?id=61596577853623")).toBe("");
  });

  it("keeps exact comment and post links", () => {
    const post = "https://www.facebook.com/groups/1/posts/99/";
    expect(isProfileUrl(post)).toBe(false);
    expect(cleanFbLink(post)).toBe(post);
    expect(cleanFbLink(`${post}?comment_id=123456`)).toBe(`${post}?comment_id=123456`);
    expect(cleanFbLink("")).toBe("");
  });
});
