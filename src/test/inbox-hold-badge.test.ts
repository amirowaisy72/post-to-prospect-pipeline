import { describe, expect, it } from "vitest";

import {
  classifyHoldText,
  commentBadgeFor,
  holdBadgeFor,
  messengerBadgeFor,
  proofLabelForEvent,
} from "@/routes/inbox";

/** Deep fix part C: every hold names its reason; "sending" only
 * when something is actually sending. */
describe("inbox hold badges", () => {
  it("classifies each named hold reason from plain text", () => {
    expect(classifyHoldText("waiting: friend request goes before any outreach")).toBe("gate");
    expect(
      classifyHoldText(
        "the message does not belong to this person's own words - it must be written again",
      ),
    ).toBe("gate");
    expect(classifyHoldText("daily friend-request cap reached for this account")).toBe("cap");
    expect(classifyHoldText("Daily comment cap reached (10) - will continue tomorrow")).toBe("cap");
    expect(classifyHoldText("Needs your review")).toBe("review");
    expect(classifyHoldText("AI contact strategy is Messenger for this client")).toBe(
      "route-messenger",
    );
    expect(classifyHoldText("contact route is not comment for this client")).toBe(
      "route-messenger",
    );
    expect(
      classifyHoldText("Friend request sent but not accepted yet - waiting for acceptance"),
    ).toBe("wait-acceptance");
    expect(classifyHoldText("Already contacted by another account.")).toBe("wrong-account");
    expect(classifyHoldText("comment is pending - waiting for group admin approval")).toBe(
      "pending-approval",
    );
    expect(classifyHoldText("Sent (not verified yet)")).toBe("verifying");
    expect(classifyHoldText("waiting: comment contact already started")).toBe("queued");
  });

  it("comment badge: queued/held is never 'sending'", () => {
    expect(
      commentBadgeFor({ channel: "comment", comment: { state: "queued", lastError: "" } })?.label,
    ).toBe("Comment: queued");
    expect(
      commentBadgeFor({
        channel: "comment",
        comment: {
          state: "approved",
          lastError: "waiting: friend request goes before any outreach",
        },
      })?.label,
    ).toBe("Comment held: send gate");
    expect(
      commentBadgeFor({
        channel: "comment",
        comment: {
          state: "queued",
          lastError: "waiting: daily comment cap reached for this account",
        },
      })?.label,
    ).toBe("Comment held: daily cap");
    expect(
      commentBadgeFor({ channel: "comment", comment: { state: "pending", lastError: "" } })?.label,
    ).toBe("Comment: pending approval");
    expect(
      commentBadgeFor({ channel: "comment", comment: { state: "review", lastError: "" } })?.label,
    ).toBe("Comment: waiting approval");
    expect(
      commentBadgeFor({ channel: "comment", comment: null, friendStatus: "sent" })?.label,
    ).toBe("Comment: waiting for friend acceptance");
    // Only a real posting stage may claim sending.
    expect(
      commentBadgeFor({ channel: "comment", comment: { state: "posting", lastError: "" } })?.label,
    ).toBe("Comment: sending");
    expect(commentBadgeFor({ channel: "messenger", comment: null })).toBeNull();
  });

  it("messenger badge: pending without a stage is queued, not sending", () => {
    expect(
      messengerBadgeFor({ lastMessage: { delivery: "pending-messenger", sendStage: null } })?.label,
    ).toBe("Messenger: queued");
    expect(
      messengerBadgeFor({ lastMessage: { delivery: "pending-messenger", sendStage: "queued" } })
        ?.label,
    ).toBe("Messenger: queued");
    expect(
      messengerBadgeFor({
        lastMessage: { delivery: "pending-messenger", sendStage: "opening chat" },
      })?.label,
    ).toBe("Messenger: sending");
    expect(
      messengerBadgeFor({
        lastMessage: { delivery: "pending-messenger", sendStage: "verifying sent" },
      })?.label,
    ).toBe("Messenger: verifying sent");
    expect(
      messengerBadgeFor({
        hold: "daily limit reached (45 messages today)",
        lastMessage: { delivery: "pending-messenger", sendStage: null },
      })?.label,
    ).toBe("Messenger held: daily cap");
  });

  it("overall hold badge names review, wrong account, cap, verifying", () => {
    expect(holdBadgeFor({ review: { reason: "check this reply" } })?.label).toBe(
      "Held: needs your review",
    );
    expect(
      holdBadgeFor({ duplicateReview: { pointReached: "Account BT1 already tried this person" } })
        ?.label,
    ).toBe("Held: wrong account");
    expect(
      holdBadgeFor({ accountId: "acc-2", activeAccountId: "acc-1", workingAsAll: false })?.label,
    ).toBe("Held: wrong account");
    expect(
      holdBadgeFor({ accountId: "acc-2", activeAccountId: "acc-1", workingAsAll: true }),
    ).toBeNull();
    expect(
      holdBadgeFor({ friendStatus: "capped", friendDetail: "Friend request: daily limit, queued" })
        ?.label,
    ).toBe("Held: daily cap");
    expect(holdBadgeFor({ unverified: true })?.label).toBe("Held: verifying sent");
    expect(holdBadgeFor({ hold: "waiting for acceptance" })?.label).toBe(
      "Held: waiting for friend acceptance",
    );
    expect(holdBadgeFor({})).toBeNull();
  });

  it("structured backend fields win when present", () => {
    expect(holdBadgeFor({ holdCode: "gate", hold: "something else" })?.reason).toBe("gate");
    expect(holdBadgeFor({ waitingFor: "friend-acceptance" })?.reason).toBe("wait-acceptance");
    expect(holdBadgeFor({ accountMismatch: true })?.reason).toBe("wrong-account");
    expect(
      commentBadgeFor({
        channel: "comment",
        holdCode: "cap",
        comment: { state: "queued", lastError: "" },
      })?.label,
    ).toBe("Comment held: daily cap");
  });

  it("proof thumbnails are labelled by event kind", () => {
    expect(proofLabelForEvent("friend")).toBe("Proof screenshot");
    expect(proofLabelForEvent("comment")).toBe("Proof screenshot");
    expect(proofLabelForEvent("sent")).toBe("Proof screenshot");
    expect(proofLabelForEvent("problem")).toBe("Screenshot of the problem");
    expect(proofLabelForEvent("check")).toBeNull();
  });
});
