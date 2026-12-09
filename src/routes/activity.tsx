import { createFileRoute, Link } from "@tanstack/react-router";
import { ChevronLeft, ChevronRight } from "lucide-react";
import { useCallback, useEffect, useState } from "react";

import { PageHeader } from "@/components/page-header";
import { Button } from "@/components/ui/button";
import { Card, CardContent } from "@/components/ui/card";
import { isAgentDownError } from "@/lib/agent-error";
import { dashboardEvents, type DashboardEvent } from "@/lib/chat-client";
import { fmtAgo } from "@/lib/format";
import { useT } from "@/lib/i18n";
import { useStore } from "@/lib/store";

export const Route = createFileRoute("/activity")({
  head: () => ({
    meta: [
      { title: "Activity — LeadHunter" },
      { name: "description", content: "Every recent event, 25 per page." },
    ],
  }),
  component: ActivityPage,
});

function ActivityPage() {
  const { state } = useStore();
  const t = useT();
  const agentUrl = state.settings.agentUrl;
  const [page, setPage] = useState(1);
  const [data, setData] = useState<{ events: DashboardEvent[]; pages: number; total: number } | null>(null);
  const [offline, setOffline] = useState(false);

  const load = useCallback(async () => {
    const r = await dashboardEvents(agentUrl, page);
    if (r.ok) {
      setData(r.value);
      setOffline(false);
      if (r.value.page !== page) setPage(r.value.page);
    } else setOffline(isAgentDownError(r.error));
  }, [agentUrl, page]);
  useEffect(() => {
    void load();
  }, [load]);

  return (
    <>
      <PageHeader
        title={t("Activity")}
        description={t("Every recent event from sourcing, analysis and chats — 25 per page.")}
        actions={
          <Button asChild variant="outline" size="sm">
            <Link to="/">
              <ChevronLeft /> {t("Dashboard")}
            </Link>
          </Button>
        }
      />
      {offline && (
        <p className="mb-3 rounded-md border border-destructive/40 bg-destructive/5 px-3 py-2 text-sm text-destructive">
          {t("The agent is not running — start run-agent.bat.")}
        </p>
      )}
      <Card className="shadow-card">
        <CardContent className="p-4">
          {!data || data.events.length === 0 ? (
            <p className="text-sm text-muted-foreground">{t("Nothing yet — activity appears here as you work.")}</p>
          ) : (
            <ol className="space-y-3">
              {data.events.map((e, i) => (
                <li key={`${e.at}-${i}`} className="flex items-baseline justify-between gap-3 border-b pb-2 last:border-0">
                  <Link to={e.to as "/"} className="text-sm font-medium hover:text-primary hover:underline">
                    {e.text}
                  </Link>
                  {e.at && <span className="shrink-0 text-xs text-muted-foreground">{fmtAgo(e.at)}</span>}
                </li>
              ))}
            </ol>
          )}
          {data && data.pages > 1 && (
            <div className="mt-4 flex items-center justify-between">
              <Button variant="outline" size="sm" disabled={page <= 1} onClick={() => setPage((p) => Math.max(1, p - 1))}>
                <ChevronLeft /> {t("Previous")}
              </Button>
              <span className="text-xs text-muted-foreground">
                {t("Page {page} of {pages}", { page, pages: data.pages })}
              </span>
              <Button variant="outline" size="sm" disabled={page >= data.pages} onClick={() => setPage((p) => p + 1)}>
                {t("Next")} <ChevronRight />
              </Button>
            </div>
          )}
        </CardContent>
      </Card>
    </>
  );
}
