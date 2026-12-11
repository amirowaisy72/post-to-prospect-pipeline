import { Link, useRouterState } from "@tanstack/react-router";
import {
  Bot,
  BrainCircuit,
  Crosshair,
  Database,
  Inbox,
  LayoutDashboard,
  Server,
  Settings,
  Users,
  UsersRound,
  UserSearch,
} from "lucide-react";

import {
  Sidebar,
  SidebarContent,
  SidebarFooter,
  SidebarGroup,
  SidebarGroupContent,
  SidebarGroupLabel,
  SidebarHeader,
  SidebarMenu,
  SidebarMenuBadge,
  SidebarMenuButton,
  SidebarMenuItem,
} from "@/components/ui/sidebar";
import { useT } from "@/lib/i18n";
import { isOpenLead, visibleThreads } from "@/lib/leadhunter-service";
import { useActiveAccountData, useStore } from "@/lib/store";

const workflow = [
  { title: "Dashboard", url: "/", icon: LayoutDashboard },
  { title: "Accounts", url: "/accounts", icon: Users },
  { title: "All accounts", url: "/all-accounts", icon: UsersRound },
  { title: "Data Sourcing", url: "/data-sourcing", icon: Database },
  { title: "AI Analysis", url: "/analysis", icon: BrainCircuit },
  { title: "Leads", url: "/leads", icon: UserSearch },
  { title: "Inbox", url: "/inbox", icon: Inbox },
  { title: "Agent Control", url: "/agent-control", icon: Bot },
  { title: "Agents", url: "/agents", icon: Server },
] as const;

export function AppSidebar() {
  const pathname = useRouterState({ select: (r) => r.location.pathname });
  const t = useT();
  const { state, setWorkingAsAll } = useStore();
  const { leads, threads } = useActiveAccountData();
  // Only leads whose chat has not started yet. Working as all counts
  // every account's leads, matching the Leads page list.
  const badgeLeads = state.workingAsAll ? state.leads : leads;
  const newLeads = badgeLeads.filter((l) => isOpenLead(state, l)).length;
  const badgeThreads = visibleThreads(state, state.workingAsAll ? state.threads : threads);
  // Actual Inbox count, exactly like the "All" count inside Inbox:
  // every chat (active, not started, completed), all accounts when
  // Working as all, only the selected account otherwise. Stale
  // accounts' chats (Master) are hidden, never deleted.
  const inboxChats = badgeThreads.length;

  return (
    <Sidebar collapsible="icon">
      <SidebarHeader className="border-b border-sidebar-border">
        <Link to="/" className="flex items-center gap-2.5 px-1.5 py-1.5">
          <span className="grid size-8 shrink-0 place-items-center rounded-md bg-sidebar-primary text-sidebar-primary-foreground">
            <Crosshair className="size-4" strokeWidth={2.5} />
          </span>
          <span className="flex flex-col leading-tight group-data-[collapsible=icon]:hidden">
            <span className="text-sm font-extrabold tracking-tight text-sidebar-accent-foreground">
              LeadHunter
            </span>
            <span className="text-[11px] text-sidebar-muted">{t("Source · Analyse · Chat")}</span>
          </span>
        </Link>
      </SidebarHeader>
      <SidebarContent>
        <SidebarGroup>
          <SidebarGroupLabel className="text-sidebar-muted">{t("Workflow")}</SidebarGroupLabel>
          <SidebarGroupContent>
            <SidebarMenu>
              {workflow.map((item) => (
                <SidebarMenuItem key={item.url}>
                  <SidebarMenuButton asChild isActive={pathname === item.url} tooltip={t(item.title)}>
                    <Link to={item.url} onClick={() => { if (item.url === "/all-accounts") setWorkingAsAll(true); }}>
                      <item.icon />
                      <span>{t(item.title)}</span>
                    </Link>
                  </SidebarMenuButton>
                  {item.url === "/leads" && newLeads > 0 && (
                    <SidebarMenuBadge>{newLeads}</SidebarMenuBadge>
                  )}
                  {item.url === "/inbox" && inboxChats > 0 && (
                    <SidebarMenuBadge>{inboxChats}</SidebarMenuBadge>
                  )}
                </SidebarMenuItem>
              ))}
            </SidebarMenu>
          </SidebarGroupContent>
        </SidebarGroup>
      </SidebarContent>
      <SidebarFooter className="border-t border-sidebar-border">
        <SidebarMenu>
          <SidebarMenuItem>
            <SidebarMenuButton
              asChild
              isActive={pathname === "/configurations"}
              tooltip={t("Configurations")}
            >
              <Link to="/configurations">
                <Settings />
                <span>{t("Configurations")}</span>
              </Link>
            </SidebarMenuButton>
          </SidebarMenuItem>
        </SidebarMenu>
      </SidebarFooter>
    </Sidebar>
  );
}
