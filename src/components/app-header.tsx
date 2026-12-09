import { Link, useNavigate, useRouterState } from "@tanstack/react-router";
import { Star } from "lucide-react";

import { AccountStatusBadge } from "@/components/badges";
import { AgentStatusBadge } from "@/components/agent-status-badge";
import { ThemeToggle } from "@/components/theme-toggle";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { SidebarTrigger } from "@/components/ui/sidebar";
import { LanguageSwitch } from "@/components/language-switch";
import { useT } from "@/lib/i18n";
import { useStore } from "@/lib/store";

export function AppHeader() {
  const { state, activeAccount, setActiveAccount, setWorkingAsAll } = useStore();
  const t = useT();
  const navigate = useNavigate();
  const pathname = useRouterState({ select: (r) => r.location.pathname });
  const workingAsAll = state.workingAsAll === true || pathname === "/all-accounts";
  const selectorAccounts = state.accounts.filter((a) =>
    !(state.staleAccountIds ?? []).includes(a.id));

  return (
    <header className="sticky top-0 z-20 flex h-14 items-center gap-3 border-b bg-card/90 px-3 backdrop-blur sm:px-5">
      <SidebarTrigger />
      <div className="h-5 w-px bg-border" />
      <div className="flex min-w-0 flex-1 items-center gap-2">
        <span className="hidden text-xs font-semibold uppercase tracking-wider text-muted-foreground lg:inline">
          {t("Working as")}
        </span>
        <Select
          value={workingAsAll ? "__all__" : state.activeAccountId}
          onValueChange={(id) => {
            if (id === "__all__") {
              setWorkingAsAll(true);
              void navigate({ to: "/all-accounts" });
              return;
            }
            setActiveAccount(id);
            if (pathname === "/all-accounts") void navigate({ to: "/agents" });
          }}
        >
          <SelectTrigger className="h-9 w-[210px] min-w-0 max-w-full bg-card font-semibold" aria-label={t("Active account")}>
            <SelectValue placeholder={t("Pick account")} />
          </SelectTrigger>
          <SelectContent>
            {selectorAccounts.length > 0 && (
              <SelectItem value="__all__">{t("Working as all")}</SelectItem>
            )}
            {selectorAccounts.map((a) => (
              <SelectItem key={a.id} value={a.id}>
                <span className="flex items-center gap-2">
                  {a.name}
                  {a.id === state.defaultAccountId && <Star className="size-3 fill-current text-primary" />}
                </span>
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
        {workingAsAll ? (
          <span className="hidden text-xs text-muted-foreground 2xl:inline">
            {selectorAccounts.length} {t("accounts")}
          </span>
        ) : activeAccount && (
          <span className="hidden items-center gap-2 2xl:flex">
            <AccountStatusBadge status={activeAccount.status} />
            <span className="text-xs text-muted-foreground">{t("as {name}", { name: activeAccount.facebookName })}</span>
          </span>
        )}
      </div>
      <AgentStatusBadge allAccounts={workingAsAll} />
      <Link to="/accounts" className="hidden text-xs font-semibold text-primary hover:underline md:inline">
        {t("Manage accounts")}
      </Link>
      <LanguageSwitch />
      <ThemeToggle />
    </header>
  );
}
