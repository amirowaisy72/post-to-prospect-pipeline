import { ExternalLink, KeyRound, LifeBuoy, RefreshCw } from "lucide-react";
import { useEffect, useState } from "react";

import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { useStore } from "@/lib/store";
import { translate as tr } from "@/lib/i18n";

interface HelpRequest {
    kind: "pin" | "login" | "checkpoint" | "stuck";
    message: string;
    since: string;
}

/**
 * A COMPACT banner, shown only for things that only a human can do:
 * the Messenger PIN, a Facebook login, a captcha / security checkpoint.
 * Everything else the agent fixes by itself. The agent notices on its
 * own when you have fixed it and carries on — no "I fixed it" click.
 * It never tries to get around a PIN, captcha or checkpoint.
 */
export function AgentHelpCard() {
    const { state } = useStore();
    const base = state.settings.agentUrl.replace(/\/+$/, "");
    const accountId = state.activeAccountId;
    const [help, setHelp] = useState<HelpRequest | null>(null);
    const [pin, setPin] = useState("");
    const [busy, setBusy] = useState<string | null>(null);
    const [note, setNote] = useState<string | null>(null);

    const refresh = async () => {
        try {
            const res = await fetch(`${base}/agent/help`);
            if (!res.ok) return;
            const data = (await res.json()) as { help?: HelpRequest | null } | null;
            setHelp(data?.help ?? null);
        } catch {
            /* agent offline — the page already says so */
        }
    };

    useEffect(() => {
        void refresh();
        const timer = window.setInterval(() => void refresh(), 4000);
        return () => window.clearInterval(timer);
        // eslint-disable-next-line react-hooks/exhaustive-deps
    }, [base]);

    const post = async (key: string, path: string, body: Record<string, unknown>) => {
        if (busy) return;
        setBusy(key);
        setNote(null);
        try {
            const res = await fetch(`${base}${path}`, {
                method: "POST",
                headers: { "Content-Type": "application/json" },
                body: JSON.stringify(body),
            });
            const data = (await res.json().catch(() => null)) as { detail?: string } | null;
            setNote(typeof data?.detail === "string" ? data.detail : null);
            if (res.ok && key === "pin") setPin("");
        } catch {
            setNote(tr("Could not reach the agent — check the run-agent.bat window."));
        } finally {
            setBusy(null);
            void refresh();
        }
    };

    if (!help) return null;
    const isPin = help.kind === "pin";
    const title = isPin
        ? tr("Messenger needs its PIN")
        : help.kind === "checkpoint"
            ? tr("Facebook asks for a security check")
            : tr("Facebook needs you to sign in");

    return (
        <div className="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1.5 rounded-lg border border-primary/40 bg-accent/60 px-3 py-2 text-sm" role="status">
            {isPin ? <KeyRound className="size-4 shrink-0" /> : <LifeBuoy className="size-4 shrink-0" />}
            <span className="font-semibold">{title}</span>
            <span className="min-w-0 flex-1 truncate text-xs text-muted-foreground" title={help.message}>
                {tr("Only you can do this. The agent continues by itself as soon as it is done.")}
            </span>
            {isPin && (
                <>
                    <Input
                        type="password"
                        inputMode="numeric"
                        autoComplete="off"
                        maxLength={8}
                        placeholder={tr("Messenger PIN")}
                        aria-label={tr("Messenger PIN")}
                        value={pin}
                        onChange={(e) => setPin(e.target.value.replace(/\D/g, ""))}
                        className="h-8 w-32 font-mono"
                    />
                    <Button size="sm" onClick={() => post("pin", "/agent/help/pin", { pin })} disabled={busy !== null || pin.length < 4}>
                        {busy === "pin" ? tr("Sending…") : tr("Send PIN")}
                    </Button>
                </>
            )}
            {!isPin && (
                <Button
                    size="sm"
                    variant="outline"
                    onClick={() => post("open", "/agent/help/open-window", { accountId })}
                    disabled={busy !== null}
                >
                    <ExternalLink /> {busy === "open" ? tr("Opening…") : tr("Open the window")}
                </Button>
            )}
            <Button
                size="sm"
                variant="ghost"
                title={tr("The agent checks every few seconds by itself")}
                onClick={() => post("check", "/agent/help/check", {})}
                disabled={busy !== null}
            >
                <RefreshCw /> {busy === "check" ? tr("Checking…") : tr("Check now")}
            </Button>
            {note && <span className="w-full text-xs text-muted-foreground">{note}</span>}
        </div>
    );
}
