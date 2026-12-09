import { createFileRoute } from "@tanstack/react-router";
import { Plus, Star, Trash2 } from "lucide-react";
import { Fragment, useState } from "react";

import { AccountStatusBadge } from "@/components/badges";
import { PageHeader } from "@/components/page-header";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from "@/components/ui/table";
import { accountStats, deleteAccountCounts } from "@/lib/leadhunter-service";
import { fmtDate } from "@/lib/format";
import { useStore } from "@/lib/store";
import type { AccountStatus } from "@/lib/types";
import { translate as tr } from "@/lib/i18n";

export const Route = createFileRoute("/accounts")({
  head: () => ({
    meta: [
      { title: "Accounts — LeadHunter" },
      { name: "description", content: "Create and manage the Facebook accounts LeadHunter works with." },
      { property: "og:title", content: "Accounts — LeadHunter" },
      { property: "og:description", content: "Create and manage the Facebook accounts LeadHunter works with." },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: AccountsPage,
});

function AccountsPage() {
  const { state, createAccount, setAccountStatus, setDefaultAccount, setActiveAccount, setFacebookCreatedAt: saveFacebookCreatedAt, deleteAccount } = useStore();
  const [name, setName] = useState("");
  const [facebookName, setFacebookName] = useState("");
  const [facebookCreatedAt, setFacebookCreatedAt] = useState("");
  // Which existing account's Facebook created date is being edited.
  const [editingAccountId, setEditingAccountId] = useState<string | null>(null);
  const [editingDate, setEditingDate] = useState("");
  // Account waiting for delete confirmation, and the one deleting now.
  const [confirmDeleteId, setConfirmDeleteId] = useState<string | null>(null);
  const [deletingId, setDeletingId] = useState<string | null>(null);
  const confirmAccount = state.accounts.find((a) => a.id === confirmDeleteId);
  const confirmCounts = confirmAccount
    ? deleteAccountCounts(state, confirmAccount.id)
    : null;

  const doDelete = async () => {
    if (!confirmAccount || deletingId) return;
    setDeletingId(confirmAccount.id);
    try {
      if (await deleteAccount(confirmAccount.id)) setConfirmDeleteId(null);
    } finally {
      setDeletingId(null);
    }
  };

  const submit = (e: React.FormEvent) => {
    e.preventDefault();
    if (createAccount({ name, facebookName, facebookCreatedAt: facebookCreatedAt || null })) {
      setName("");
      setFacebookName("");
      setFacebookCreatedAt("");
    }
  };

  return (
    <>
      <PageHeader
        title={tr("Accounts")}
        description={tr("Each account owns its own sources, collected posts and leads. Switch accounts from the top bar.")}
      />

      <div className="grid gap-6 lg:grid-cols-3">
        <Card className="h-fit shadow-card">
          <CardHeader>
            <CardTitle className="text-base">{tr("New account")}</CardTitle>
            <CardDescription>{tr("Add as many as you need.")}</CardDescription>
          </CardHeader>
          <CardContent>
            <form onSubmit={submit} className="space-y-4">
              <div className="space-y-1.5">
                <Label htmlFor="acc-name">{tr("Account name")}</Label>
                <Input id="acc-name" value={name} onChange={(e) => setName(e.target.value)} placeholder={tr("e.g. Sara — Outreach")} />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="acc-fb">{tr("Facebook profile name")}</Label>
                <Input id="acc-fb" value={facebookName} onChange={(e) => setFacebookName(e.target.value)} placeholder={tr("e.g. Sara Malik")} />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="acc-fb-created">{tr("Facebook account created")}</Label>
                <Input id="acc-fb-created" type="date" value={facebookCreatedAt} onChange={(e) => setFacebookCreatedAt(e.target.value)} />
                <p className="text-xs text-muted-foreground">
                  {tr("When the Facebook account itself was created — sets the daily chat limit (under 3 days: none, week 1: 12/day, week 2: 25/day, then 45/day). Leave blank to use the date this account was added here.")}
                </p>
              </div>
              <p className="text-xs text-muted-foreground">
                {tr("After creating, link this account's BitBrowser profile in Agent Control → BitBrowser; its agent then starts automatically.")}
              </p>
              <Button type="submit" className="w-full" disabled={!name.trim() || !facebookName.trim()}>
                <Plus /> {tr("Create account")}
              </Button>
            </form>
          </CardContent>
        </Card>

        <Card className="shadow-card lg:col-span-2">
          <CardHeader>
            <CardTitle className="text-base">{tr("All accounts (")}{state.accounts.length})</CardTitle>
          </CardHeader>
          <CardContent className="px-0">
            <Table>
              <TableHeader>
                <TableRow>
                  <TableHead className="pl-6">{tr("Account")}</TableHead>
                  <TableHead>{tr("Status")}</TableHead>
                  <TableHead className="text-right">{tr("Sources")}</TableHead>
                  <TableHead className="text-right">{tr("Posts")}</TableHead>
                  <TableHead className="text-right">{tr("Leads")}</TableHead>
                  <TableHead className="pr-6 text-right">{tr("Actions")}</TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {state.accounts.length === 0 ? (
                  <TableRow>
                    <TableCell colSpan={6} className="pl-6 py-6 text-sm text-muted-foreground">
                      {tr("No accounts yet — create your first account on the left.")}
                    </TableCell>
                  </TableRow>
                ) : (
                  state.accounts.map((a) => {
                  const s = accountStats(state, a.id);
                  const isDefault = a.id === state.defaultAccountId;
                  const isActive = a.id === state.activeAccountId;
                  const editing = editingAccountId === a.id;
                  return (
                    <Fragment key={a.id}>
                    <TableRow className={isActive ? "bg-accent/50" : undefined}>
                      <TableCell className="pl-6">
                        <div className="flex items-center gap-1.5 font-semibold text-foreground">
                          {a.name}
                          {isDefault && (
                            <span className="inline-flex items-center gap-0.5 text-xs font-semibold text-primary">
                              <Star className="size-3 fill-current" /> {tr("Default")}
                            </span>
                          )}
                        </div>
                        <div className="text-xs text-muted-foreground">
                          {a.facebookName} {tr("· since")} {fmtDate(a.createdAt).split(",")[0]}
                          {a.facebookCreatedAt ? ` · FB since ${a.facebookCreatedAt}` : ""}
                        </div>
                      </TableCell>
                      <TableCell>
                        <div className="flex items-center gap-2">
                          <AccountStatusBadge status={a.status} />
                          <Select value={a.status} onValueChange={(v) => setAccountStatus(a.id, v as AccountStatus)}>
                            <SelectTrigger className="h-7 w-[92px] text-xs" aria-label={`Change status of ${a.name}`}>
                              <SelectValue />
                            </SelectTrigger>
                            <SelectContent>
                              <SelectItem value="active">{tr("Active")}</SelectItem>
                              <SelectItem value="paused">{tr("Paused")}</SelectItem>
                              <SelectItem value="blocked">{tr("Blocked")}</SelectItem>
                            </SelectContent>
                          </Select>
                        </div>
                      </TableCell>
                      <TableCell className="text-right tabular">{s.sources}</TableCell>
                      <TableCell className="text-right tabular">{s.posts}</TableCell>
                      <TableCell className="text-right tabular">{s.leads}</TableCell>
                      <TableCell className="pr-6">
                        <div className="flex justify-end gap-1.5">
                          <Button
                            size="sm"
                            variant="ghost"
                            aria-label={`Edit Facebook created date for ${a.name}`}
                            onClick={() => {
                              setEditingAccountId(a.id);
                              setEditingDate(a.facebookCreatedAt ?? "");
                            }}
                          >
                            {tr("Edit date")}
                          </Button>
                          <Button size="sm" variant={isActive ? "secondary" : "outline"} disabled={isActive} onClick={() => setActiveAccount(a.id)}>
                            {isActive ? "Active" : "Switch"}
                          </Button>
                          <Button size="sm" variant="ghost" disabled={isDefault} onClick={() => setDefaultAccount(a.id)}>
                            {tr("Set default")}
                          </Button>
                          <Button
                            size="sm"
                            variant="ghost"
                            className="text-destructive hover:text-destructive"
                            aria-label={`${tr("Delete")} ${a.name}`}
                            disabled={deletingId !== null}
                            onClick={() => setConfirmDeleteId(a.id)}
                          >
                            <Trash2 className="size-3.5" /> {tr("Delete")}
                          </Button>
                        </div>
                      </TableCell>
                    </TableRow>
                    {editing && (
                      <TableRow>
                        <TableCell colSpan={6} className="bg-accent/30 pl-6">
                          <div className="flex flex-wrap items-end gap-3 py-1">
                            <div className="space-y-1.5">
                              <Label htmlFor={`edit-fb-created-${a.id}`}>{tr("Facebook account created")}</Label>
                              <Input
                                id={`edit-fb-created-${a.id}`}
                                type="date"
                                value={editingDate}
                                onChange={(e) => setEditingDate(e.target.value)}
                                className="w-[180px]"
                              />
                            </div>
                            <Button
                              size="sm"
                              onClick={() => {
                                if (saveFacebookCreatedAt(a.id, editingDate || null)) {
                                  setEditingAccountId(null);
                                }
                              }}
                            >
                              {tr("Save date")}
                            </Button>
                            <Button size="sm" variant="ghost" onClick={() => setEditingAccountId(null)}>
                              {tr("Cancel")}
                            </Button>
                            <p className="w-full text-xs text-muted-foreground">
                              {tr("Sets the daily chat limit (under 3 days: none, week 1: 12/day, week 2: 25/day, then 45/day).")}
                            </p>
                          </div>
                        </TableCell>
                      </TableRow>
                    )}
                    </Fragment>
                  );
                  })
                )}
              </TableBody>
            </Table>
          </CardContent>
        </Card>
      </div>

      <AlertDialog
        open={confirmAccount !== undefined}
        onOpenChange={(open) => {
          if (!open && !deletingId) setConfirmDeleteId(null);
        }}
      >
        <AlertDialogContent>
          <AlertDialogHeader>
            <AlertDialogTitle>
              {tr("Delete {name}?", { name: confirmAccount?.name ?? "" })}
            </AlertDialogTitle>
            <AlertDialogDescription>
              {confirmCounts &&
                tr(
                  "This removes {sources} sources, {posts} posts, {leads} leads and {chats} chats from LeadHunter. The Facebook account itself and its BitBrowser profile are NOT deleted. This cannot be undone.",
                  confirmCounts,
                )}
            </AlertDialogDescription>
          </AlertDialogHeader>
          <AlertDialogFooter>
            <AlertDialogCancel disabled={deletingId !== null}>
              {tr("Cancel")}
            </AlertDialogCancel>
            <AlertDialogAction
              disabled={deletingId !== null}
              onClick={(e) => {
                e.preventDefault();
                void doDelete();
              }}
            >
              {deletingId ? tr("Deleting…") : tr("Delete account")}
            </AlertDialogAction>
          </AlertDialogFooter>
        </AlertDialogContent>
      </AlertDialog>
    </>
  );
}
