import { UserPlus } from "lucide-react";
import { useEffect, useState } from "react";
import { toast } from "sonner";

import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Switch } from "@/components/ui/switch";
import { friendSettings, friendSettingsSave, type FriendAuto } from "@/lib/chat-client";
import { tAgent, useT } from "@/lib/i18n";

/** Automatic friend requests (the agent keeps the daily limits itself). */
export function FriendSettings({ agentUrl }: { agentUrl: string }) {
  const t = useT();
  const [value, setValue] = useState<FriendAuto | null>(null);

  useEffect(() => {
    void friendSettings(agentUrl).then((r) => {
      if (r.ok && typeof r.value.send === "boolean") setValue(r.value);
    });
  }, [agentUrl]);

  const change = async (b: Partial<FriendAuto>) => {
    const r = await friendSettingsSave(agentUrl, b);
    if (!r.ok) return void toast.error(tAgent(r.error));
    setValue(r.value);
    toast.success(t("Saved"));
  };
  const rows: [keyof FriendAuto, string][] = [
    ["send", t("Send a friend request to every client we contacted")],
    ["accept", t("Accept friend requests from people in our chats")],
  ];

  return (
    <Card className="h-fit shadow-card">
      <CardHeader>
        <CardTitle className="flex items-center gap-2 text-base">
          <UserPlus className="size-4" />
          {t("Friend requests")}
        </CardTitle>
        <CardDescription>{t("One at a time with pauses, at most 20 a day, to keep the Facebook account safe.")}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {!value && <p className="text-sm text-muted-foreground">{t("Start the agent to change these.")}</p>}
        {value &&
          rows.map(([key, label]) => (
            <label key={key} className="flex items-center gap-3 text-sm">
              <Switch checked={value[key]} onCheckedChange={(on) => void change({ [key]: on })} />
              <span>{label}</span>
            </label>
          ))}
      </CardContent>
    </Card>
  );
}
