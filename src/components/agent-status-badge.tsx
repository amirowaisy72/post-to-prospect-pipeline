import { useEffect, useRef, useState } from "react";

import { useStore } from "@/lib/store";

interface Act {
    state: "idle" | "busy" | "unknown";
    detail: string;
    watching: boolean;
    watchingAccounts?: string[];
    busyAccounts?: string[];
    busyAccountId?: string;
    unreachableAccounts?: string[];
    agentsOnline?: number;
    agentsTotal?: number;
    online?: boolean;
    staleAccount?: boolean;
}

export function AgentStatusBadge({ allAccounts = false }: { allAccounts?: boolean }) {
    const { state } = useStore();
    const base = state.settings.agentUrl.replace(/\/+$/, "");
    const accountId = allAccounts ? "" : state.activeAccountId;
    const [act, setAct] = useState<Act | null>(null);
    const [problem, setProblem] = useState<string>("");
    const seq = useRef(0);
    const timeouts = useRef(0);

    useEffect(() => {
        setAct(null);
        setProblem("");
        timeouts.current = 0;
        let stop = false;
        const tick = async () => {
            const mine = ++seq.current;
            const controller = new AbortController();
            const timer = window.setTimeout(() => controller.abort(), 4000);
            try {
                const q = accountId ? `?accountId=${encodeURIComponent(accountId)}` : "";
                const r = await fetch(`${base}/agent/activity${q}`, {
                    signal: controller.signal,
                });
                const d = (await r.json().catch(() => null)) as
                    | (Act & { detail?: string })
                    | null;
                if (stop || mine !== seq.current) return;
                if (!r.ok || !d || typeof d.state !== "string") {
                    setAct(null);
                    setProblem(
                        d && typeof d.detail === "string"
                            ? d.detail
                            : "Agent not answering",
                    );
                    return;
                }
                timeouts.current = 0;
                setAct(d);
                setProblem("");
            } catch (err) {
                if (stop || mine !== seq.current) return;
                const timedOut =
                    err instanceof DOMException && err.name === "AbortError";
                // A timeout is not proof the agent is offline; keep
                // the last known state and say it is checking.
                if (timedOut) {
                    timeouts.current += 1;
                    setProblem("Checking agent…");
                    if (timeouts.current >= 3) setAct(null);
                } else {
                    timeouts.current += 1;
                    setProblem(
                        timeouts.current >= 3 ? "Agent offline" : "Checking agent…",
                    );
                    if (timeouts.current >= 3) setAct(null);
                }
            } finally {
                window.clearTimeout(timer);
            }
        };
        void tick();
        const id = window.setInterval(tick, 5000);
        return () => {
            stop = true;
            seq.current += 1;
            window.clearInterval(id);
        };
    }, [base, accountId]);

    const visibleIds = new Set(state.accounts
        .filter((a) => !(state.staleAccountIds ?? []).includes(a.id))
        .map((a) => a.id));
    const nameFor = (id?: string) => {
        if (!id || !visibleIds.has(id)) return "";
        const a = state.accounts.find((x) => x.id === id);
        return a ? a.name : "";
    };

    let dot = "bg-muted-foreground";
    let label = problem || "Checking agent…";
    if (act) {
        const unreachable = (act.unreachableAccounts ?? [])
            .filter((id) => visibleIds.has(id));
        if (act.state === "busy") {
            dot = "bg-amber-500 animate-pulse";
            const busyIds = act.busyAccounts?.length
                ? act.busyAccounts
                : act.busyAccountId
                  ? [act.busyAccountId]
                  : [];
            const who = [...new Set(busyIds.map((id) => nameFor(id)).filter(Boolean))].join(" + ");
            const detail = (act.detail ?? "")
                .split(" · ")
                .filter((part) => !/^acc-[a-z0-9]+:/i.test(part)
                    || visibleIds.has(part.split(":")[0]!))
                .map((part) => {
                    const match = part.match(/^(acc-[a-z0-9]+):\s*(.*)$/i);
                    return match ? `${nameFor(match[1])}: ${match[2]}` : part;
                })
                .join(" · ");
            label = `Agents busy${who ? ` · ${who}` : ""}${detail ? ` · ${detail}` : ""}`;
        } else if (unreachable.length > 0 && (act.agentsOnline ?? 0) === 0) {
            dot = "bg-red-500";
            label = `${nameFor(unreachable[0]) || "Agent"} not answering`;
        } else if (act.watching) {
            dot = "bg-green-500";
            const total = Math.min(act.agentsTotal ?? 0, visibleIds.size || act.agentsTotal || 0);
            const watching = (act.watchingAccounts ?? [])
                .filter((id) => visibleIds.has(id)).length;
            const online = Math.min(act.agentsOnline ?? total, total);
            label =
                (allAccounts || act.staleAccount) && total > 1
                    ? `Agents online ${online}/${total} · idle · watching chats ${watching}/${total}`
                    : "Agent online · idle · watching chats";
            if (unreachable.length > 0)
                label += ` · ${unreachable.length} not answering`;
        } else {
            dot = "bg-green-500";
            const total = Math.min(act.agentsTotal ?? 0, visibleIds.size || act.agentsTotal || 0);
            const online = Math.min(act.agentsOnline ?? total, total);
            label =
                (allAccounts || act.staleAccount) && total > 1
                    ? `Agents online ${online}/${total} · idle · not watching chats`
                    : "Agent online · idle · not watching chats";
            if (act.detail) label += ` · ${act.detail}`;
            if (unreachable.length > 0)
                label += ` · ${unreachable.length} not answering`;
        }
        if (problem === "Checking agent…") label += " · checking…";
    } else if (problem === "Agent offline") {
        dot = "bg-red-500";
    }
    return (
        <div className="flex items-center gap-2 rounded-full border px-3 py-1 text-xs font-medium">
            <span className={`h-2 w-2 rounded-full ${dot}`} />
            <span className="max-w-[260px] truncate">{label}</span>
        </div>
    );
}
