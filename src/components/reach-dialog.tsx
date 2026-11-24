import { useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { useT } from "@/lib/i18n";
import { useStore } from "@/lib/store";

/**
 * "How should we reach them?" — the two ways to start a chat with leads that
 * are in the Inbox as "Not started". Nothing is sent until you pick one.
 */
export function ReachDialog({
  open,
  onClose,
  threadIds,
  title,
  /** Called when the chosen way started (Leads / Inbox use it to refresh). */
  onDone,
}: {
  open: boolean;
  onClose: () => void;
  threadIds: string[];
  title?: string;
  onDone?: () => void;
}) {
  const t = useT();
  const { startChats, state } = useStore();
  const [busy, setBusy] = useState(false);
  const review = state.settings.outreach?.commentReview ?? true;

  const go = async (way: "messenger" | "comment") => {
    if (busy || threadIds.length === 0) return;
    setBusy(true);
    try {
      const r = await startChats(threadIds, way);
      if (r.error) toast.error(r.error);
      else if (r.queued > 0)
        toast.success(
          way === "messenger"
            ? t("{n} first message(s) queued — they go out one by one.", { n: r.queued })
            : review
              ? t("{n} comment(s) are being drafted — approve them in the Inbox.", { n: r.queued })
              : t("{n} comment(s) queued — they are posted one by one.", { n: r.queued }),
        );
      const notes: string[] = [];
      if (r.notJoined) notes.push(t("{n} in groups that are not Joined (use Messenger)", { n: r.notJoined }));
      if (r.noLink) notes.push(t("{n} without a comment link (re-sync the source)", { n: r.noLink }));
      if (r.rejected - r.notJoined - r.noLink > 0) notes.push(t("{n} refused by the agent", { n: r.rejected - r.notJoined - r.noLink }));
      if (notes.length) toast(t("Skipped: {list}.", { list: notes.join(", ") }));
      onDone?.();
      onClose();
    } finally {
      setBusy(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={(o) => !o && !busy && onClose()}>
      <DialogContent className="max-w-lg">
        <DialogHeader>
          <DialogTitle>{title ?? t("How should we reach them?")}</DialogTitle>
          <DialogDescription>
            {t("{n} chat(s) are in the Inbox as Not started. Nothing has been sent. Pick one way:", { n: threadIds.length })}
          </DialogDescription>
        </DialogHeader>
        <div className="space-y-3">
          <button
            type="button"
            disabled={busy}
            onClick={() => void go("messenger")}
            className="w-full rounded-lg border p-3 text-left hover:border-primary hover:bg-accent disabled:opacity-60"
          >
            <p className="text-sm font-semibold">{t("Send first message")}</p>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {t("A Messenger message is sent, one by one with human pauses, inside the daily limits. The opener is rewritten with the current prompt first, unless you edited it.")}
            </p>
          </button>
          <button
            type="button"
            disabled={busy}
            onClick={() => void go("comment")}
            className="w-full rounded-lg border p-3 text-left hover:border-primary hover:bg-accent disabled:opacity-60"
          >
            <p className="text-sm font-semibold">{t("Let them message first")}</p>
            <p className="mt-0.5 text-xs text-muted-foreground">
              {review
                ? t("The agent drafts a short helpful comment under their comment or post. You approve each one, then it is posted. They write to you in Inbox. Needs a Joined group.")
                : t("The agent posts a short helpful comment under their comment or post by itself. They write to you in Inbox. Needs a Joined group.")}
            </p>
          </button>
        </div>
        <DialogFooter>
          <Button variant="ghost" disabled={busy} onClick={onClose}>
            {t("Decide later (stay Not started)")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
