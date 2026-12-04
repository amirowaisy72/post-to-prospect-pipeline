import { FileSpreadsheet, UserPlus } from "lucide-react";
import { useMemo, useState } from "react";
import { toast } from "sonner";

import { ReachDialog } from "@/components/reach-dialog";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { friendRequest, sheetRows } from "@/lib/chat-client";
import { tAgent, useT } from "@/lib/i18n";
import { friendDone, isImported, sheetQueue, type SheetData } from "@/lib/sheet";
import { useStore } from "@/lib/store";

/** Optional: take leads from your Google Sheet and work through them in the sheet's order.
 * Nothing is sent without your click. */
export function SheetPanel() {
  const t = useT();
  const { state, importSheetLeads, sheetChat, skipSheetLead, markFriend, sheetError } = useStore();
  const [data, setData] = useState<SheetData | null>(null);
  const [picked, setPicked] = useState<Set<number>>(new Set());
  const [busy, setBusy] = useState<"" | "load" | "friend">("");
  const [reach, setReach] = useState<{ id: string; name: string } | null>(null);
  const queue = useMemo(() => sheetQueue(state, state.activeAccountId), [state]);
  const next = queue[0];

  const load = async (tab = "") => {
    setBusy("load");
    const r = await sheetRows(state.settings.agentUrl, tab);
    setBusy("");
    if (!r.ok) return void toast.error(tAgent(r.error));
    setData(r.value);
    setPicked(new Set(r.value.rows.filter((x) => !isImported(state, x.profile)).map((x) => x.row)));
  };
  const add = () => {
    if (!data) return;
    const r = importSheetLeads(data.tab, data.rows.filter((x) => picked.has(x.row)));
    toast.success(t("{n} lead(s) added from the sheet.", { n: r.added }));
    if (r.badLink) toast(t("Skipped: {list}.", { list: t("{n} without a usable profile link", { n: r.badLink }) }));
    setData(null);
  };
  const toggle = (row: number) =>
    setPicked((prev) => {
      const s = new Set(prev);
      if (!s.delete(row)) s.add(row);
      return s;
    });

  // Step 1: friend request (once). Step 2: you choose how to reach the person.
  const work = async () => {
    if (!next) return;
    const already = friendDone(state, next);
    const threadId = sheetChat(next.id);
    if (!threadId) return void toast.error(t("This person has no usable profile link."));
    if (!already) {
      setBusy("friend");
      const r = await friendRequest(state.settings.agentUrl, {
        threadId,
        profileUrl: next.profileUrl,
        profileName: next.name,
        accountId: next.accountId,
      });
      setBusy("");
      // limit reached or agent down: stop here, try again later
      if (!r.ok) return void toast.error(tAgent(r.error));
      if (r.value.state === "failed") toast.error(tAgent(r.value.detail));
      else {
        markFriend(threadId, r.value.state === "friends" ? "friends" : "sent");
        toast.success(tAgent(r.value.detail));
      }
    }
    setReach({ id: threadId, name: next.name });
  };

  return (
    <Card className="mb-4 shadow-card">
      <CardHeader className="flex flex-row flex-wrap items-start justify-between gap-3 space-y-0 pb-3">
        <div>
          <CardTitle className="text-base">{t("Google Sheet (optional)")}</CardTitle>
          <CardDescription>{t("Take leads from your sheet, then work through them in order. Connect the sheet in Configurations first.")}</CardDescription>
        </div>
        <Button variant="outline" onClick={() => void load()} disabled={!state.activeAccountId || busy !== ""}>
          <FileSpreadsheet /> {busy === "load" ? t("Reading the sheet…") : t("Add from Google Sheet")}
        </Button>
      </CardHeader>
      {(next || sheetError) && (
        <CardContent className="space-y-2">
          {next && (
            <div className="flex flex-wrap items-center gap-2 text-sm">
              <span>
                {t("Next from the sheet:")} <span className="font-semibold">{next.name}</span>{" "}
                <span className="text-muted-foreground">({t("{n} waiting", { n: queue.length })})</span>
              </span>
              <Button size="sm" onClick={() => void work()} disabled={busy !== ""}>
                <UserPlus />
                {busy === "friend" ? t("Sending…") : friendDone(state, next) ? t("Choose how to reach them") : t("Send friend request, then choose")}
              </Button>
              <Button size="sm" variant="ghost" disabled={busy !== ""} onClick={() => skipSheetLead(next.id)}>
                {t("Skip this person")}
              </Button>
            </div>
          )}
          {sheetError && (
            <p className="text-xs text-destructive" role="alert">
              {t("The sheet could not be updated: {error}", { error: tAgent(sheetError) })}
            </p>
          )}
        </CardContent>
      )}

      <Dialog open={data !== null} onOpenChange={(o) => !o && setData(null)}>
        <DialogContent className="max-w-2xl">
          <DialogHeader>
            <DialogTitle>{t("Add from Google Sheet")}</DialogTitle>
            <DialogDescription>{t("Tick the people to add to Leads. Nothing is sent.")}</DialogDescription>
          </DialogHeader>
          {data && (
            <>
              <select
                aria-label={t("Sheet tab")}
                className="h-9 rounded-md border bg-background px-2 text-sm"
                value={data.tab}
                onChange={(e) => void load(e.target.value)}
              >
                {data.tabs.map((x) => (
                  <option key={x} value={x}>
                    {x}
                  </option>
                ))}
              </select>
              <ul className="max-h-[50vh] space-y-1 overflow-y-auto text-sm">
                {data.rows.map((r) => {
                  const have = isImported(state, r.profile);
                  return (
                    <li key={r.row}>
                      <label className="flex items-start gap-2 rounded-md border p-2">
                        <input type="checkbox" className="mt-1" disabled={have} checked={!have && picked.has(r.row)} onChange={() => toggle(r.row)} />
                        <span className="min-w-0">
                          <span className="font-medium">{r.name}</span>
                          {r.city && <span className="text-muted-foreground"> · {r.city}</span>}
                          {have && <span className="text-muted-foreground"> · {t("already in Leads")}</span>}
                          <span className="line-clamp-2 text-xs text-muted-foreground">{r.comment || r.why}</span>
                        </span>
                      </label>
                    </li>
                  );
                })}
                {data.rows.length === 0 && <li className="text-muted-foreground">{t("No rows with a profile link on this tab.")}</li>}
              </ul>
            </>
          )}
          <DialogFooter>
            <Button variant="ghost" onClick={() => setData(null)}>
              {t("Cancel")}
            </Button>
            <Button onClick={add} disabled={!data || !data.rows.some((x) => picked.has(x.row) && !isImported(state, x.profile))}>
              {t("Add to Leads")}
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      <ReachDialog
        open={reach !== null}
        threadIds={reach ? [reach.id] : []}
        {...(reach ? { title: t("How should we reach {name}?", { name: reach.name }) } : {})}
        onClose={() => setReach(null)}
      />
    </Card>
  );
}
