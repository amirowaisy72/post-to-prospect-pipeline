import { Copy, FileSpreadsheet, Save } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { sheetConfig, sheetRows, sheetSave } from "@/lib/chat-client";
import { tAgent, useT } from "@/lib/i18n";
import { guessPushMap } from "@/lib/sheet";
import { useStore } from "@/lib/store";
import type { SheetPushMap } from "@/lib/types";

/** Connect the owner's Google Sheet through a small script inside that sheet. */
export function SheetSettings({ agentUrl }: { agentUrl: string }) {
  const t = useT();
  const { state, updateSettings } = useStore();
  const [url, setUrl] = useState("");
  const [script, setScript] = useState("");
  const [options, setOptions] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const push = state.settings.sheetPush ?? { completed: "", notFit: "", noResponse: "" };

  useEffect(() => {
    void sheetConfig(agentUrl).then((r) => {
      if (r.ok && r.value.script) {
        setUrl(r.value.url);
        setScript(r.value.script);
      }
    });
  }, [agentUrl]);

  const copy = async () => {
    await navigator.clipboard.writeText(script);
    toast.success(t("Script copied"));
  };
  const connect = async () => {
    setBusy(true);
    const saved = await sheetSave(agentUrl, url);
    const r = saved.ok && url.trim() ? await sheetRows(agentUrl) : null;
    setBusy(false);
    if (!saved.ok) return void toast.error(tAgent(saved.error));
    if (!r) return void toast.success(t("Saved"));
    if (!r.ok) return void toast.error(tAgent(r.error));
    setOptions(r.value.options.push);
    if (!state.settings.sheetPush) updateSettings({ ...state.settings, sheetPush: guessPushMap(r.value.options.push) });
    toast.success(t("Sheet connected: tab “{tab}”, {n} people.", { tab: r.value.tab, n: r.value.rows.length }));
  };
  const choose = (k: keyof SheetPushMap, v: string) => updateSettings({ ...state.settings, sheetPush: { ...push, [k]: v } });
  const ends: [keyof SheetPushMap, string][] = [
    ["completed", t("Chat completed (end goal reached)")],
    ["notFit", t("They said no / not a fit")],
    ["noResponse", t("No response")],
  ];

  return (
    <Card className="h-fit shadow-card">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <FileSpreadsheet className="size-4" /> {t("Google Sheet")}
        </CardTitle>
        <CardDescription>{t("Optional. Take leads from your own sheet and keep its status columns up to date.")}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <ol className="list-decimal space-y-1 pl-5 text-xs text-muted-foreground">
          <li>{t("Open your sheet, then Extensions > Apps Script.")}</li>
          <li>{t("Delete what is there, paste the copied script and press Save.")}</li>
          <li>{t("Deploy > New deployment > Web app. Execute as: Me. Who has access: Anyone. Allow the permissions.")}</li>
          <li>{t("Copy the web app link, paste it below and press Connect.")}</li>
        </ol>
        <Button variant="outline" onClick={() => void copy()} disabled={!script}>
          <Copy /> {t("Copy the script")}
        </Button>
        <div className="space-y-1.5">
          <Label htmlFor="cfg-sheet-url">{t("Web app link")}</Label>
          <Input id="cfg-sheet-url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://script.google.com/macros/s/…/exec" className="font-mono text-sm" />
        </div>
        <Button onClick={() => void connect()} disabled={busy}>
          <Save /> {busy ? t("Connecting…") : t("Connect")}
        </Button>
        <div className="space-y-2">
          <p className="text-sm font-medium">{t("Last column (Push): which choice to set")}</p>
          {ends.map(([k, label]) => (
            <label key={k} className="flex items-center justify-between gap-2 text-sm">
              <span>{label}</span>
              <select className="h-9 w-44 rounded-md border bg-background px-2 text-sm" value={push[k]} onChange={(e) => choose(k, e.target.value)}>
                <option value="">{t("Leave it as it is")}</option>
                {[...new Set([...options, push[k]].filter(Boolean))].map((o) => (
                  <option key={o} value={o}>
                    {o}
                  </option>
                ))}
              </select>
            </label>
          ))}
          <p className="text-xs text-muted-foreground">{t("Press Connect to load the choices from your sheet.")}</p>
        </div>
        <p className="rounded-md bg-warning-soft px-3 py-2 text-xs text-foreground">
          {t("Keep the web app link and the script private: together they can read and write this sheet.")}
        </p>
      </CardContent>
    </Card>
  );
}
