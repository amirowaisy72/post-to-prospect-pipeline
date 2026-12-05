import { createFileRoute } from "@tanstack/react-router";
import { Bot, BrainCircuit, Database, Eye, EyeOff, Filter, RotateCcw, Save, Send, ShieldCheck } from "lucide-react";
import { useEffect, useState, type ReactNode } from "react";
import { toast } from "sonner";

import { PageHeader } from "@/components/page-header";
import { ModelPicker } from "@/components/model-picker";
import { FriendSettings } from "@/components/friend-settings";
import { SheetSettings } from "@/components/sheet-settings";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue } from "@/components/ui/select";
import { Switch } from "@/components/ui/switch";
import { Textarea } from "@/components/ui/textarea";
import { createDefaultSettings, DEFAULT_AGENT_URL, DEFAULT_CRITERIA, DEFAULT_OLLAMA_URL } from "@/lib/seed";
import { outreachSettings } from "@/lib/leadhunter-service";
import { useStore } from "@/lib/store";
import { aiRoles, telegramConfig, telegramSave, telegramTest, type AiRoles } from "@/lib/chat-client";
import type { AiProvider, DatabaseKind, Settings } from "@/lib/types";
import { translate as tr } from "@/lib/i18n";

const META = "AI model, Gemini key, Ollama server, lead rules, sourcing rules and database connection for LeadHunter.";

export const Route = createFileRoute("/configurations")({
  head: () => ({
    meta: [
      { title: "Configurations — LeadHunter" },
      { name: "description", content: META },
      { property: "og:title", content: "Configurations — LeadHunter" },
      { property: "og:description", content: META },
      { property: "og:type", content: "website" },
      { name: "twitter:card", content: "summary_large_image" },
    ],
  }),
  component: ConfigurationsPage,
});

function SecretInput({ id, value, onChange, placeholder }: { id: string; value: string; onChange: (v: string) => void; placeholder?: string }) {
  const [show, setShow] = useState(false);
  return (
    <div className="relative">
      <Input
        id={id}
        type={show ? "text" : "password"}
        autoComplete="off"
        value={value}
        onChange={(e) => onChange(e.target.value)}
        placeholder={placeholder}
        className="pr-10 font-mono text-sm"
      />
      <button
        type="button"
        onClick={() => setShow((s) => !s)}
        className="absolute right-2 top-1/2 -translate-y-1/2 text-muted-foreground hover:text-foreground"
        aria-label={show ? "Hide value" : "Show value"}
      >
        {show ? <EyeOff className="size-4" /> : <Eye className="size-4" />}
      </button>
    </div>
  );
}

function NumberField({
  id,
  label,
  value,
  onChange,
  min = 0,
  hint,
}: {
  id: string;
  label: string;
  value: number;
  onChange: (n: number) => void;
  min?: number;
  hint?: ReactNode;
}) {
  return (
    <div className="space-y-1.5">
      <Label htmlFor={id}>{label}</Label>
      <Input
        id={id}
        type="number"
        inputMode="numeric"
        min={min}
        step={1}
        value={Number.isNaN(value) ? "" : value}
        onChange={(e) => onChange(e.target.value === "" ? Number.NaN : Number(e.target.value))}
        className="tabular"
      />
      {hint && <p className="text-xs text-muted-foreground">{hint}</p>}
    </div>
  );
}

function Section({ icon, title, description, action, children }: { icon: ReactNode; title: string; description: string; action?: ReactNode; children: ReactNode }) {
  return (
    <Card className="h-fit shadow-card">
      <CardHeader className="flex flex-row items-start justify-between gap-3 space-y-0">
        <div className="flex items-start gap-3">
          <span className="mt-0.5 grid size-8 shrink-0 place-items-center rounded-md bg-primary/10 text-primary">{icon}</span>
          <div>
            <CardTitle className="text-base">{title}</CardTitle>
            <CardDescription>{description}</CardDescription>
          </div>
        </div>
        {action}
      </CardHeader>
      <CardContent className="space-y-4">{children}</CardContent>
    </Card>
  );
}


/** Telegram report: when a lead is Completed, its details + the whole chat go to a Telegram group.
 * The token is kept by the agent (never shown in full again); this form talks to the agent directly. */
function TelegramSection({ agentUrl }: { agentUrl: string }) {
  const [loaded, setLoaded] = useState(false);
  const [hasToken, setHasToken] = useState(false);
  const [tokenMasked, setTokenMasked] = useState("");
  const [token, setToken] = useState("");
  const [chatId, setChatId] = useState("");
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState("");

  useEffect(() => {
    void telegramConfig(agentUrl).then((r) => {
      if (r.ok) {
        setHasToken(r.value.hasToken);
        setTokenMasked(r.value.tokenMasked);
        setChatId(r.value.chatId);
        setEnabled(r.value.enabled);
      }
      setLoaded(true);
    });
  }, [agentUrl]);

  const save = async () => {
    setBusy("save");
    const r = await telegramSave(agentUrl, { token, chatId, enabled });
    setBusy("");
    if (!r.ok) return void toast.error(r.error);
    setHasToken(r.value.hasToken);
    setTokenMasked(r.value.tokenMasked);
    setToken("");
    toast.success(tr("Telegram settings saved"));
  };
  const test = async () => {
    setBusy("test");
    const r = await telegramTest(agentUrl, { token, chatId });
    setBusy("");
    if (!r.ok) return void toast.error(r.error);
    toast.success(tr("Test message sent - check your Telegram group"));
  };

  return (
    <Section
      icon={<Send className="size-4" />}
      title={tr("Telegram reports")}
      description={tr("When a lead is Completed, the agent sends its details and the whole chat to your Telegram group.")}
    >
      <div className="flex items-center justify-between gap-3 rounded-md border px-3 py-2">
        <Label htmlFor="cfg-tg-on">{tr("Send a report for every completed lead")}</Label>
        <Switch id="cfg-tg-on" checked={enabled} onCheckedChange={setEnabled} disabled={!loaded} />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="cfg-tg-token">{tr("Bot token (from BotFather)")}</Label>
        <SecretInput id="cfg-tg-token" value={token} onChange={setToken} placeholder={hasToken ? `${tokenMasked} — ${tr("saved; type a new one to replace it")}` : "123456789:AAxxxxxxxxxxxxxxxxxxxxxxxx"} />
      </div>
      <div className="space-y-1.5">
        <Label htmlFor="cfg-tg-chat">{tr("Group chat id")}</Label>
        <Input id="cfg-tg-chat" value={chatId} onChange={(e) => setChatId(e.target.value)} placeholder="-1001234567890" className="font-mono text-sm" />
      </div>
      <ol className="list-decimal space-y-1 pl-5 text-xs text-muted-foreground">
        <li>{tr("In Telegram open @BotFather, send /newbot and copy the token it gives you.")}</li>
        <li>{tr("Add your bot to the group (as a member; make it an admin if the group has restrictions).")}</li>
        <li>{tr("Send any message in the group, then open https://api.telegram.org/bot<TOKEN>/getUpdates in a browser and copy the number after \"chat\":{\"id\": (a group id starts with -100).")}</li>
      </ol>
      <div className="flex flex-wrap gap-2">
        <Button onClick={() => void save()} disabled={busy !== ""}>
          <Save /> {busy === "save" ? tr("Saving…") : tr("Save Telegram settings")}
        </Button>
        <Button variant="outline" onClick={() => void test()} disabled={busy !== "" || (!token && !hasToken) || !chatId}>
          <Send /> {busy === "test" ? tr("Sending…") : tr("Send test message")}
        </Button>
      </div>
      <p className="rounded-md bg-warning-soft px-3 py-2 text-xs text-foreground">
        {tr("The report contains the person's name, details they wrote and the full chat. Only add the bot to a private group of your own team. The token is kept on this PC by the agent.")}
      </p>
    </Section>
  );
}

function ConfigurationsPage() {
  const { state, updateSettings } = useStore();
  const [form, setForm] = useState<Settings>(state.settings);
  useEffect(() => setForm(state.settings), [state.settings]);

  const dirty = JSON.stringify(form) !== JSON.stringify(state.settings);
  const set = <K extends keyof Settings>(k: K, v: Settings[K]) => setForm((f) => ({ ...f, [k]: v }));
  const patch = <K extends "criteria" | "leadRules" | "sourcing" | "database" | "outreach">(k: K, v: Partial<NonNullable<Settings[K]>>) =>
    setForm((f) => ({ ...f, [k]: { ...(f[k] ?? {}), ...v } }));
  const outreach = outreachSettings(form);
  // which model really does which job (and a plain note when one is missing)
  const [roles, setRoles] = useState<AiRoles | null>(null);
  useEffect(() => {
    void aiRoles(form.agentUrl, {
      analysisModel: form.provider === "ollama" ? form.model : "",
      verifyModel: form.verifyModel ?? "",
      writeModel: form.writeModel ?? "",
      ollamaUrl: form.ollamaUrl,
    }).then((r) => setRoles(r.ok && typeof r.value?.writeModel === "string" ? r.value : null));
  }, [form.agentUrl, form.provider, form.model, form.verifyModel, form.writeModel, form.ollamaUrl]);

  const { preferredMinAge, gentleMinAge } = form.leadRules;
  const agesValid = Number.isInteger(preferredMinAge) && Number.isInteger(gentleMinAge) && gentleMinAge <= preferredMinAge;

  return (
    <>
      <PageHeader
        title={tr("Configurations")}
        description={tr("Everything LeadHunter needs to run: AI model, lead rules, sourcing rules and database. Saved in this browser only.")}
        actions={
          <>
            {dirty && <span className="text-xs font-medium text-warning">{tr("Unsaved changes")}</span>}
            <Button variant="outline" onClick={() => setForm(state.settings)} disabled={!dirty}>
              {tr("Discard")}
            </Button>
            <Button onClick={() => updateSettings(form)} disabled={!dirty}>
              <Save /> {tr("Save configurations")}
            </Button>
          </>
        }
      />

      <div className="grid gap-6 lg:grid-cols-2">
        <Section icon={<BrainCircuit className="size-4" />} title={tr("AI / Model")} description={tr("Default provider and model on the AI Analysis page.")}>
          <div className="space-y-1.5">
            <Label>{tr("Provider")}</Label>
            <Select value={form.provider} onValueChange={(v) => set("provider", v as AiProvider)}>
              <SelectTrigger aria-label={tr("Provider")}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="gemini">{tr("Gemini")}</SelectItem>
                <SelectItem value="ollama">{tr("Ollama (Local)")}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          <div className="space-y-1.5">
            <ModelPicker label={tr("Analysis model")} provider={form.provider} model={form.model} geminiKey={form.geminiApiKey} ollamaUrl={form.ollamaUrl} agentUrl={form.agentUrl} onChange={(m) => set("model", m)} />
            <Label htmlFor="cfg-model">{tr("Or type the model name yourself")}</Label>
            <Input
              id="cfg-model"
              value={form.model}
              onChange={(e) => set("model", e.target.value)}
              placeholder={form.provider === "ollama" ? "llama3.1:8b" : "gemini-3.8-flash"}
              className="font-mono text-sm"
            />
            <p className="text-xs text-muted-foreground">
              {tr("For example")} <span className="font-mono">{tr("gemini-3.8-flash")}</span> {tr("for Gemini, or")} <span className="font-mono">{tr("llama3.1:8b")}</span> {tr("for Ollama.")}
            </p>
          </div>
          <div className="space-y-1.5">
            <ModelPicker label={tr("Verification model")} autoLabel={tr("Automatic (llama3.1:8b if installed)")} provider="ollama" model={form.verifyModel ?? ""} geminiKey="" ollamaUrl={form.ollamaUrl} agentUrl={form.agentUrl} onChange={(m) => set("verifyModel", m)} />
            <p className="text-xs text-muted-foreground">{tr("Re-checks only the best candidates of the Analysis model. Slower, stricter.")}</p>
            {roles?.verifyNote && <p className="text-xs text-warning">{roles.verifyNote}</p>}
          </div>
          <div className="space-y-1.5">
            <ModelPicker label={tr("Writing model")} autoLabel={tr("Automatic (llama3.1:8b if installed)")} provider="ollama" model={form.writeModel ?? ""} geminiKey="" ollamaUrl={form.ollamaUrl} agentUrl={form.agentUrl} onChange={(m) => set("writeModel", m)} />
            <p className="text-xs text-muted-foreground">{tr("Writes first messages and replies.")}</p>
            {roles?.writeNote && <p className="text-xs text-warning">{roles.writeNote}</p>}
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="cfg-key">{tr("Gemini API key")}</Label>
            <SecretInput id="cfg-key" value={form.geminiApiKey} onChange={(v) => set("geminiApiKey", v)} placeholder={tr("AIza…")} />
          </div>
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <Label htmlFor="cfg-ollama">{tr("Ollama server URL")}</Label>
              {form.ollamaUrl !== DEFAULT_OLLAMA_URL && (
                <button type="button" className="text-xs font-semibold text-primary hover:underline" onClick={() => set("ollamaUrl", DEFAULT_OLLAMA_URL)}>
                  {tr("Use default")}
                </button>
              )}
            </div>
            <Input id="cfg-ollama" value={form.ollamaUrl} onChange={(e) => set("ollamaUrl", e.target.value)} placeholder={DEFAULT_OLLAMA_URL} className="font-mono text-sm" />
          </div>
        </Section>

        <Section icon={<Bot className="size-4" />} title={tr("Chat agent")} description={tr("Local agent that delivers Inbox chats to Messenger (run-agent.bat).")}>
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-1 size-4"
              checked={form.reviewReplies ?? true}
              onChange={(e) => set("reviewReplies", e.target.checked)}
            />
            <span>
              <span className="font-medium">{tr("Review replies before sending")}</span>
              <span className="block text-xs text-muted-foreground">
                {tr("ON: every AI reply is a draft you approve with one click. OFF: only clear, on-topic replies go out by themselves; the rest still waits for you.")}
              </span>
            </span>
          </label>
          <div className="space-y-1.5">
            <div className="flex items-center justify-between">
              <Label htmlFor="cfg-agent">{tr("Agent URL")}</Label>
              {form.agentUrl !== DEFAULT_AGENT_URL && (
                <button type="button" className="text-xs font-semibold text-primary hover:underline" onClick={() => set("agentUrl", DEFAULT_AGENT_URL)}>
                  {tr("Use default")}
                </button>
              )}
            </div>
            <Input id="cfg-agent" value={form.agentUrl} onChange={(e) => set("agentUrl", e.target.value)} placeholder={DEFAULT_AGENT_URL} className="font-mono text-sm" />
            <p className="text-xs text-muted-foreground">
              {tr("The agent runs on this PC only (localhost). Start it with run-agent.bat — the Inbox then sends first messages and watches Messenger for replies. The Gemini key above is sent to the agent per request and is never stored by it.")}
            </p>
          </div>
        </Section>

        <Section
          icon={<ShieldCheck className="size-4" />}
          title={tr("Lead rules")}
          description={tr("What the AI looks for when judging comments.")}
          action={
            <Button
              variant="ghost"
              size="sm"
              onClick={() => {
                const d = createDefaultSettings();
                setForm((f) => ({ ...f, criteria: { ...DEFAULT_CRITERIA }, leadRules: d.leadRules }));
              }}
            >
              <RotateCcw /> {tr("Defaults")}
            </Button>
          }
        >
          {(
            [
              ["richBeginner", "Rich Beginner definition", "bg-success"],
              ["richExperienced", "Rich Experienced definition", "bg-info"],
              ["reject", "Reject list", "bg-danger"],
            ] as const
          ).map(([key, label, dot]) => (
            <div key={key} className="space-y-1.5">
              <Label htmlFor={`crit-${key}`} className="flex items-center gap-2">
                <span className={`size-2 rounded-full ${dot}`} />
                {label}
              </Label>
              <Textarea id={`crit-${key}`} rows={3} value={form.criteria[key]} onChange={(e) => patch("criteria", { [key]: e.target.value })} />
            </div>
          ))}

          <NumberField
            id="cfg-leads"
            label={tr("Default leads count")}
            min={1}
            value={form.leadRules.defaultLeadsCount}
            onChange={(n) => patch("leadRules", { defaultLeadsCount: n })}
            hint="How many leads you want from one run."
          />

          <div className="rounded-md border bg-muted/40 p-3">
            <p className="mb-3 text-sm font-semibold text-foreground">{tr("Age rule")}</p>
            <div className="grid gap-3 sm:grid-cols-2">
              <NumberField id="cfg-age-pref" label={tr("Full match from age")} min={1} value={preferredMinAge} onChange={(n) => patch("leadRules", { preferredMinAge: n })} />
              <NumberField id="cfg-age-gentle" label={tr("Gentle match from age")} min={1} value={gentleMinAge} onChange={(n) => patch("leadRules", { gentleMinAge: n })} />
            </div>
            <ul className="mt-3 space-y-1 text-xs">
              {agesValid ? (
                <>
                  <li className="flex items-center gap-2 text-foreground"><span className="size-2 rounded-full bg-success" /> {preferredMinAge}{tr("+ : lead")}</li>
                  {gentleMinAge < preferredMinAge && (
                    <li className="flex items-center gap-2 text-foreground">
                      <span className="size-2 rounded-full bg-warning" /> {gentleMinAge}–{preferredMinAge - 1} {tr(": approach gently")}
                    </li>
                  )}
                  <li className="flex items-center gap-2 text-foreground"><span className="size-2 rounded-full bg-danger" /> {tr("Under")} {gentleMinAge} {tr(": reject")}</li>
                </>
              ) : (
                <li className="text-danger">{tr("The gentle age must be lower than or equal to the full-match age.")}</li>
              )}
            </ul>
          </div>
        </Section>

        <Section icon={<Filter className="size-4" />} title={tr("Sourcing rules")} description={tr("A group or page must meet these before an account joins it.")}>
          <div className="grid gap-4 sm:grid-cols-2">
            <NumberField id="cfg-min-comments" label={tr("Min comments")} value={form.sourcing.minComments} onChange={(n) => patch("sourcing", { minComments: n })} hint="Per post, before joining." />
            <NumberField id="cfg-min-members" label={tr("Min members")} value={form.sourcing.minMembers} onChange={(n) => patch("sourcing", { minMembers: n })} hint="Group or page size." />
          </div>
        </Section>

        <Section
          icon={<ShieldCheck className="size-4" />}
          title={tr("Outreach limits")}
          description={tr("Daily limits that keep the account well under Facebook's own limits. The agent also adds human pauses between actions and never tries to get around a limit.")}
        >
          <div className="grid gap-4 sm:grid-cols-3">
            <NumberField
              id="cfg-new-chats"
              label={tr("New chats per day")}
              value={outreach.newChatCap}
              onChange={(n) => patch("outreach", { newChatCap: n })}
              hint={tr("First messages to people who are not your friends. When Facebook shows its message request limit, new chats pause by themselves and continue later.")}
            />
            <NumberField
              id="cfg-comments"
              label={tr("Comments per day")}
              value={outreach.commentCap}
              onChange={(n) => patch("outreach", { commentCap: n })}
              hint={tr("Comments posted by the “Let them message first” way.")}
            />
            <NumberField
              id="cfg-joins"
              label={tr("Joins / follows per day")}
              value={outreach.joinCap}
              onChange={(n) => patch("outreach", { joinCap: n })}
            />
          </div>
          <label className="flex items-start gap-2 text-sm">
            <input
              type="checkbox"
              className="mt-1 size-4"
              checked={outreach.commentReview}
              onChange={(e) => patch("outreach", { commentReview: e.target.checked })}
            />
            <span>
              <span className="font-medium">{tr("Review mode for comments")}</span>
              <span className="block text-xs text-muted-foreground">
                {tr("ON: the AI drafts each comment and you approve it with one click. OFF: comments are posted automatically. Keep it ON for your first run.")}
              </span>
            </span>
          </label>
        </Section>

        <TelegramSection agentUrl={form.agentUrl} />

        <FriendSettings agentUrl={state.settings.agentUrl} />

        <SheetSettings agentUrl={state.settings.agentUrl} />

        <Section icon={<Database className="size-4" />} title={tr("Database")} description={tr("Central database for the backend phase. Not connected yet.")}>
          <div className="space-y-1.5">
            <Label>{tr("Connection type")}</Label>
            <Select value={form.database.kind} onValueChange={(v) => patch("database", { kind: v as DatabaseKind })}>
              <SelectTrigger aria-label={tr("Connection type")}><SelectValue /></SelectTrigger>
              <SelectContent>
                <SelectItem value="supabase">{tr("Supabase URL + key")}</SelectItem>
                <SelectItem value="connection-string">{tr("Database connection string")}</SelectItem>
              </SelectContent>
            </Select>
          </div>
          {form.database.kind === "supabase" ? (
            <>
              <div className="space-y-1.5">
                <Label htmlFor="cfg-sb-url">{tr("Supabase URL")}</Label>
                <Input id="cfg-sb-url" value={form.database.supabaseUrl} onChange={(e) => patch("database", { supabaseUrl: e.target.value })} placeholder={tr("https://xyzcompany.supabase.co")} className="font-mono text-sm" />
              </div>
              <div className="space-y-1.5">
                <Label htmlFor="cfg-sb-key">{tr("Supabase key")}</Label>
                <SecretInput id="cfg-sb-key" value={form.database.supabaseKey} onChange={(v) => patch("database", { supabaseKey: v })} placeholder={tr("eyJhbGciOi… or sb_publishable_…")} />
              </div>
            </>
          ) : (
            <div className="space-y-1.5">
              <Label htmlFor="cfg-db-url">{tr("Connection string")}</Label>
              <SecretInput id="cfg-db-url" value={form.database.connectionString} onChange={(v) => patch("database", { connectionString: v })} placeholder={tr("postgresql://user:password@host:5432/db")} />
            </div>
          )}
          <p className="rounded-md bg-warning-soft px-3 py-2 text-xs text-foreground">
            {tr("Keys here are kept in this browser only. Use the public (anon / publishable) key — never a service role key or admin password.")}
          </p>
        </Section>
      </div>
    </>
  );
}
