import { Loader2, RefreshCw, Zap } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { aiModels, aiTest } from "@/lib/chat-client";
import { translate as tr } from "@/lib/i18n";

interface Props {
    provider: string;
    model: string;
    geminiKey: string;
    ollamaUrl: string;
    agentUrl: string;
    onChange: (m: string) => void;
    label?: string;
    /** When given, "" is a choice with this text ("Automatic …"). */
    autoLabel?: string;
}

export function ModelPicker(p: Props) {
    const [models, setModels] = useState<string[]>([]);
    const [busy, setBusy] = useState<"" | "list" | "test">("");
    const [msg, setMsg] = useState<{ ok: boolean; text: string } | null>(null);
    const body = { provider: p.provider, geminiKey: p.geminiKey.trim(), ollamaUrl: p.ollamaUrl.trim() };

    const load = async () => {
        setBusy("list");
        setMsg(null);
        const r = await aiModels(p.agentUrl, body);
        setBusy("");
        if (!r.ok) return setMsg({ ok: false, text: r.error });
        setModels(r.value.models);
        if (r.value.models.length === 0) setMsg({ ok: false, text: "No model found." });
    };

    const test = async () => {
        setBusy("test");
        setMsg(null);
        const r = await aiTest(p.agentUrl, { ...body, model: p.model });
        setBusy("");
        setMsg(
            r.ok
                ? { ok: true, text: `Working ✓ (${r.value.seconds}s) — reply: ${r.value.reply}` }
                : { ok: false, text: r.error },
        );
    };

    useEffect(() => {
        void load();
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [p.provider]);

    const options = !p.model || models.includes(p.model) ? models : [p.model, ...models];

    return (
        <div className="space-y-2">
            <div className="text-sm font-medium">{p.label ?? tr("Model (choose from the list)")}</div>
            <div className="flex gap-2">
                <Select value={p.autoLabel ? p.model || "auto" : p.model} onValueChange={(v) => p.onChange(v === "auto" && p.autoLabel ? "" : v)}>
                    <SelectTrigger aria-label={p.label ?? tr("Model")} className="font-mono text-sm">
                        <SelectValue placeholder={tr("Choose a model…")} />
                    </SelectTrigger>
                    <SelectContent>
                        {p.autoLabel && <SelectItem value="auto" className="text-sm">{p.autoLabel}</SelectItem>}
                        {options.map((m) => (
                            <SelectItem key={m} value={m} className="font-mono text-sm">{m}</SelectItem>
                        ))}
                    </SelectContent>
                </Select>
                <Button type="button" variant="outline" onClick={load} disabled={busy !== ""}>
                    {busy === "list" ? <Loader2 className="animate-spin" /> : <RefreshCw />} {tr("Refresh")}
                </Button>
                <Button type="button" variant="outline" onClick={test} disabled={busy !== "" || !p.model}>
                    {busy === "test" ? <Loader2 className="animate-spin" /> : <Zap />} {tr("Test")}
                </Button>
            </div>
            {msg && (
                <p className={msg.ok ? "text-xs text-emerald-500" : "text-xs text-destructive"}>{msg.text}</p>
            )}
        </div>
    );
}