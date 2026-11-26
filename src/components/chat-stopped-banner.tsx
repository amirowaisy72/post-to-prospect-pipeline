import { PauseCircle } from "lucide-react";
import { useState } from "react";

import { Button } from "@/components/ui/button";
import { useT } from "@/lib/i18n";
import { useStore } from "@/lib/store";

/** Clearly visible while "Stop all chatting" is on: nothing is sent until you resume. */
export function ChatStoppedBanner() {
  const { chatStopped, resumeChatting } = useStore();
  const t = useT();
  const [busy, setBusy] = useState(false);
  if (!chatStopped) return null;
  return (
    <div className="flex flex-wrap items-center justify-between gap-2 border-y border-warning/50 bg-warning/10 px-4 py-2 text-sm" role="status">
      <p className="flex items-center gap-2">
        <PauseCircle className="size-4 shrink-0 text-warning" aria-hidden="true" />
        <span>
          <strong>{t("Chatting is stopped")}</strong> — {t("nothing is sent or replied until you resume.")}
        </span>
      </p>
      <Button
        size="sm"
        disabled={busy}
        onClick={() => {
          setBusy(true);
          void resumeChatting().finally(() => setBusy(false));
        }}
      >
        {t("Resume chatting")}
      </Button>
    </div>
  );
}
