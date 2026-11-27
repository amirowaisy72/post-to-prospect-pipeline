import { FbLink } from "@/components/fb-link";
import { ExternalLink, Sparkles } from "lucide-react";
import { useEffect, useState } from "react";

import { PriorityBadge } from "@/components/badges";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Textarea } from "@/components/ui/textarea";
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet";
import { fmtDate } from "@/lib/format";
import { sameUrl } from "@/lib/leadhunter-service";
import { useT } from "@/lib/i18n";
import { useStore } from "@/lib/store";

export function LeadDetailSheet({ leadId, onClose }: { leadId: string | null; onClose: () => void }) {
  const t = useT();
  const { state, editLeadFirstMessage, regenerateLeadFirstMessage, updateLeadInstructions } = useStore();
  const lead = state.leads.find((l) => l.id === leadId);
  const [msg, setMsg] = useState("");
  const [topic, setTopic] = useState("");
  const [goal, setGoal] = useState("");
  // Follow the stored message (it arrives from the local AI after the lead is added).
  useEffect(() => setMsg(lead?.firstMessage ?? ""), [lead?.id, lead?.firstMessage]);
  useEffect(() => {
    setTopic(lead?.chatTopic ?? "");
    setGoal(lead?.chatEndGoal ?? "");
  }, [lead?.id, lead?.chatTopic, lead?.chatEndGoal]);
  const hasThread = !!lead && state.threads.some((t) => t.accountId === lead.accountId && sameUrl(t.profileUrl, lead.profileUrl));
  const post = lead && state.posts.find((p) => p.id === lead.sourcePostId);
  const source = post && state.sources.find((s) => s.id === post.sourceId);

  return (
    <Sheet open={!!lead} onOpenChange={(o) => !o && onClose()}>
      <SheetContent className="w-full overflow-y-auto sm:max-w-md">
        {lead && (
          <>
            <SheetHeader>
              <SheetTitle className="text-xl">{lead.name}</SheetTitle>
              <SheetDescription asChild>
                <a href={lead.profileUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 font-mono text-xs hover:text-primary">
                  {lead.profileUrl.replace(/^https?:\/\//, "")} <ExternalLink className="size-3" />
                </a>
              </SheetDescription>
            </SheetHeader>
            <div className="mt-4 flex gap-2">
              <PriorityBadge priority={lead.priority} />
              {lead.category && <Badge variant="info">{lead.category}</Badge>}
            </div>

            {lead.audit && (
              <p className="mt-4 rounded-md border border-destructive/40 bg-destructive/5 p-3 text-sm" role="status">
                <strong>{t("Wrong lead (auto-audit)")}</strong> — {lead.audit.reason}
              </p>
            )}

            <section className="mt-6">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Why this is a lead")}</h3>
              <p className="mt-1.5 text-sm text-foreground">{lead.reason}</p>
            </section>

            <section className="mt-6">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Quoted comment")}</h3>
              <blockquote className="mt-1.5 rounded-md border-l-2 border-primary bg-muted/60 p-3 text-sm italic text-foreground">
                “{lead.quotedComment}”
              </blockquote>
              <FbLink className="mt-1.5" url={lead.commentUrl} fallbackUrl={lead.sourcePostUrl} label={t("Open the comment")} stop={false} />
            </section>

            <section className="mt-6">
              <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("First message")}</h3>
              {lead.firstMessageState === "pending" ? (
                <p className="mt-1.5 text-sm text-muted-foreground">{t("The local AI is writing the opening message… (the agent must be running; it continues by itself.)")}</p>
              ) : lead.firstMessageState === "none" ? (
                <>
                  <p className="mt-1.5 text-sm text-muted-foreground">{lead.noMessageReason || t("No first message")}</p>
                  {!lead.audit && (
                    <Button size="sm" variant="outline" className="mt-2" onClick={() => regenerateLeadFirstMessage(lead.id)}>
                      <Sparkles /> {t("Write with AI")}
                    </Button>
                  )}
                </>
              ) : (
                <>
                  <Textarea
                    aria-label={t("First message")}
                    className="mt-1.5"
                    rows={4}
                    value={msg}
                    disabled={hasThread}
                    onChange={(e) => setMsg(e.target.value)}
                    placeholder={t("No opening message yet — press Write with AI.")}
                  />
                  {lead.firstMessageState === "fallback" && (
                    <p className="mt-1 text-xs text-muted-foreground">
                      {t("The AI was not available, so this is a plain template. Edit it or press Write with AI again.")}
                    </p>
                  )}
                  {hasThread ? (
                    <p className="mt-1 text-xs text-muted-foreground">{t("A chat already started with this person — see Inbox.")}</p>
                  ) : (
                    <div className="mt-2 flex gap-2">
                      <Button size="sm" disabled={!msg.trim() || msg.trim() === (lead.firstMessage ?? "")} onClick={() => editLeadFirstMessage(lead.id, msg)}>
                        {t("Save message")}
                      </Button>
                      <Button size="sm" variant="outline" onClick={() => regenerateLeadFirstMessage(lead.id)}>
                        <Sparkles /> {t("Write with AI")}
                      </Button>
                    </div>
                  )}
                </>
              )}
            </section>

            {!hasThread && (
              <section className="mt-6">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Chat instructions")}</h3>
                <p className="mt-1 text-xs text-muted-foreground">
                  {t("Optional. The AI follows this script and works toward this end goal once the chat starts.")}
                </p>
                <Textarea aria-label={t("What to talk about")} className="mt-1.5" rows={6} maxLength={1500} value={topic} onChange={(e) => setTopic(e.target.value)} placeholder={state.chatDefaults?.topic ? `${t("Default")}: ${state.chatDefaults.topic}` : t("Script for this person (intro, tone, steps, rules)")} />
                <Textarea aria-label={t("End goal")} className="mt-1.5" rows={2} value={goal} onChange={(e) => setGoal(e.target.value)} placeholder={state.chatDefaults?.endGoal ? `${t("Default")}: ${state.chatDefaults.endGoal}` : t("End goal (e.g. they join my WhatsApp group)")} />
                <Button
                  size="sm"
                  className="mt-2"
                  disabled={topic.trim() === (lead.chatTopic ?? "") && goal.trim() === (lead.chatEndGoal ?? "")}
                  onClick={() => updateLeadInstructions(lead.id, { topic, endGoal: goal })}
                >
                  {t("Save instructions")}
                </Button>
              </section>
            )}

            {!post && lead.sourcePostUrl && (
              <section className="mt-6">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Source post")}</h3>
                <a href={lead.sourcePostUrl} target="_blank" rel="noreferrer" className="mt-1.5 inline-flex items-center gap-1 text-sm hover:text-primary">
                  {lead.sourcePostTitle || t("Open post")} <ExternalLink className="size-3" />
                </a>
              </section>
            )}
            {post && (
              <section className="mt-6">
                <h3 className="text-xs font-semibold uppercase tracking-wider text-muted-foreground">{t("Source post")}</h3>
                <div className="mt-1.5 rounded-md border p-3 text-sm">
                  <p className="font-semibold text-foreground">{post.author.name}{source && <span className="font-normal text-muted-foreground"> {t("in {name}", { name: source.name })}</span>}</p>
                  <p className="mt-1 line-clamp-4 text-muted-foreground">{post.text}</p>
                  <div className="mt-2 flex items-center justify-between text-xs text-muted-foreground">
                    <span>{t("Collected {date}", { date: fmtDate(post.collectedAt) })}</span>
                    <a href={post.postUrl} target="_blank" rel="noreferrer" className="inline-flex items-center gap-1 hover:text-primary">
                      {t("Open")} <ExternalLink className="size-3" />
                    </a>
                  </div>
                </div>
              </section>
            )}

          </>
        )}
      </SheetContent>
    </Sheet>
  );
}
