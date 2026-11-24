/**
 * The Dashboard funnel. One definition for cards AND funnel:
 *   Sourced  = distinct people seen in collected posts
 *   Analysed = distinct people the AI checked
 *   Matched  = distinct people an analysis matched
 *   Added to Leads = distinct people you added as leads
 *   In Inbox = distinct people whose chat STARTED (message sent / comment posted)
 *   Replied  = of those, people who wrote back
 *   Completed = of those, chats that reached the end goal
 *
 * Every later stage is a subset of the earlier one, so a stage is never
 * larger than the one before it and "percent of the previous stage" can
 * never exceed 100. When a later stage is larger than a raw earlier count
 * (e.g. a chat you started by hand), the earlier stage is raised to it:
 * those people certainly reached the earlier stage too.
 */
export interface FunnelRaw {
  sourced: number | null | undefined;
  analysed: number | null | undefined;
  matched: number | null | undefined;
  added: number | null | undefined;
  inInbox: number | null | undefined;
  replied: number | null | undefined;
  completed: number | null | undefined;
}

export interface FunnelStage {
  key: keyof FunnelRaw;
  label: string;
  hint: string;
  /** null while the agent has not answered. */
  value: number | null;
  /** Percent of the previous stage, 0..100 (null for the first stage or an empty previous one). */
  pct: number | null;
}

const STAGES: { key: keyof FunnelRaw; label: string; hint: string }[] = [
  { key: "sourced", label: "Sourced", hint: "people seen in collected posts" },
  { key: "analysed", label: "Analysed", hint: "checked by the AI" },
  { key: "matched", label: "Matched", hint: "found by an analysis" },
  { key: "added", label: "Added to Leads", hint: "you added them" },
  { key: "inInbox", label: "In Inbox", hint: "chat started (message sent or comment posted)" },
  { key: "replied", label: "Replied", hint: "wrote back" },
  { key: "completed", label: "Completed", hint: "end goal reached" },
];

export function buildFunnel(raw: FunnelRaw): FunnelStage[] {
  const offline = raw.sourced == null && raw.analysed == null && raw.inInbox == null;
  const nums = STAGES.map((s) => Math.max(0, Math.floor(raw[s.key] ?? 0)));
  // a later stage is a subset of the earlier one: raise earlier stages from the back
  for (let i = nums.length - 2; i >= 0; i--) nums[i] = Math.max(nums[i] ?? 0, nums[i + 1] ?? 0);
  return STAGES.map((s, i) => {
    const value = nums[i] ?? 0;
    const prev = i > 0 ? (nums[i - 1] ?? 0) : null;
    return {
      key: s.key,
      label: s.label,
      hint: s.hint,
      value: offline && i < 3 ? null : value,
      pct: prev ? Math.min(100, Math.round((value / prev) * 100)) : null,
    };
  });
}
