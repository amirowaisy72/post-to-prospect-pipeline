/**
 * Chinese for the sentences the AGENT writes (timeline lines, problem texts, send-stage details).
 * The agent only speaks English; the app translates them here, with the same fallback rule as the
 * rest of the UI: no match -> the English text is shown (never blank). Patterns may capture a
 * name / number / time as $1, $2 ...
 */
export const AGENT_ZH: [RegExp, string][] = [
  [/^First message sent on Messenger$/i, "已通过 Messenger 发送第一条消息"],
  [/^First message was already in the chat - marked Sent \(nothing re-sent\)$/i, "第一条消息已在聊天中——标记为已发送（未重复发送）"],
  [/^Chat link found$/i, "已找到聊天链接"],
  [/^Chat link not visible yet - will be recovered in the background$/i, "聊天链接暂时不可见——将在后台找回"],
  [/^Facebook message request limit - new chats paused(, will resume automatically)?$/i, "Facebook 消息请求限制——新聊天已暂停（稍后自动恢复）"],
  [/^Problem \((.*)\) - trying again automatically$/i, "出现问题（$1）——正在自动重试"],
  [/^Retry started by you$/i, "你已发起重试"],
  [/^Browser opened for you - open this person's chat by hand, then press I'm in the chat$/i, "已为你打开浏览器——请手动打开此人的聊天，然后点击“我已在聊天中”"],
  [/^Chat found by you - saved, the agent sends the message now$/i, "已保存你找到的聊天——代理现在发送消息"],
  [/^Queued for a comment on their (post|comment)$/i, "已排队：在对方的$1下评论"],
  [/^Comment approved - will be posted$/i, "评论已批准——即将发布"],
  [/^Draft rejected - a new draft will be written$/i, "草稿已拒绝——将重新起草"],
  [/^Daily comment cap reached \((\d+)\) - will continue tomorrow$/i, "已达每日评论上限（$1）——明天继续"],
  [/^They messaged first \((.*)\) - normal chat started$/i, "对方先发来消息（$1）——已开始正常聊天"],
  [/^Checked Inbox, Requests and Spam: nothing$/i, "已检查收件箱、请求和垃圾箱：没有新消息"],
  [/^Reply received from (.*?): (.*)$/i, "收到 $1 的回复：$2"],
  [/^Reaction on our comment \((.*)\)$/i, "我们的评论收到了回应（$1）"],
  [/^One polite follow-up comment posted (.*)$/i, "已发布一条礼貌的跟进评论 $1"],
  [/^No response after a few days$/i, "几天后仍无回复"],
  [/^Commented on (.*)$/i, "已评论 $1"],
  [/^Sent \(not verified yet\) - it is checked again later and never sent twice$/i, "已发送（尚未核实）——稍后会再次检查，绝不会发送两次"],
  [/^Sent message confirmed in Messenger$/i, "已在 Messenger 中确认消息已发送"],
  // Round 5: audit, intent and review texts
  [/^Wrong lead \(auto-audit\): (.*)$/i, "错误线索（自动审核）：$1"],
  [/^Done - not a fit: (.*)$/i, "已结束——不合适：$1"],
  [/^Draft reply discarded by you$/i, "你已丢弃回复草稿"],
  [/^You marked this person as a good lead - the audit flag is removed$/i, "你已将此人标记为优质线索——审核标记已移除"],
  [/^Review replies before sending is ON(.*)$/i, "“发送前审核回复”已开启$1"],
  [/^(.*) - a short goodbye without pitch or link; the chat is then Done$/i, "$1——简短告别，不含推销和链接；之后聊天结束"],
  [/^The intent is not clear(.*)$/i, "意图不明确$1"],
  [/^They have a doubt or objection(.*)$/i, "对方有疑虑或异议$1"],
  [/^The reply may not answer their last message(.*)$/i, "回复可能没有回应对方的最后一条消息$1"],
  [/^It holds a link \/ contact although they have not asked for it(.*)$/i, "对方尚未索要，回复却包含链接/联系方式$1"],
  [/^It repeats (.*)$/i, "回复内容重复：$1"],
  // Round 6: cancel, stop and the pre-send check
  [/^Cancelled - nothing was sent$/i, "已取消——未发送任何内容"],
  [/^Needs your review: (.*)$/i, "需要你审核：$1"],
  [/^Chatting was stopped - approve it again(.*)$/i, "聊天曾被停止——请重新批准$1"],
  [/^This is the old template message, which is never used$/i, "这是旧模板消息，永远不会使用"],
  [/^This is an audit reason, not a message$/i, "这是审核原因，不是消息"],
  // problems
  [/^The message may already be sent\. Check Messenger first\. It was not sent again\.$/i, "消息可能已经发送。请先查看 Messenger。不会再次发送。"],
  [/^This person cannot be messaged \(privacy settings, or not available on Messenger\)\.?$/i, "无法向此人发送消息（隐私设置，或对方在 Messenger 上不可用）。"],
  [/^Could not open the right chat with (.*)\. The agent tried 3 ways and did not type anything\.$/i, "无法打开与 $1 的正确聊天。代理尝试了 3 种方式，没有输入任何内容。"],
  [/^Could not open the right chat\. The agent tried 3 ways and did not type anything\.$/i, "无法打开正确的聊天。代理尝试了 3 种方式，没有输入任何内容。"],
  [/^Facebook did not load\. The agent tried again several times\.$/i, "Facebook 未能加载。代理已多次重试。"],
  [/^Facebook's message request limit was reached\. New chats are paused\.$/i, "已达到 Facebook 的消息请求限制。新聊天已暂停。"],
  [/^The daily limit was reached \(today's sending limit\)\. Nothing was sent\.$/i, "已达今日发送上限。未发送任何内容。"],
  [/^The message may have been sent but could not be verified\. It was not sent twice\.$/i, "消息可能已发送，但无法验证。不会重复发送。"],
  [/^The chat opened but Facebook showed no message box\.$/i, "聊天已打开，但 Facebook 没有显示输入框。"],
  // send-stage details
  [/^waiting for you \(see the banner\)$/i, "等待你处理（见横幅）"],
  [/^waiting: you are using the browser window$/i, "等待中：你正在使用浏览器窗口"],
  [/^retry (\d+) in (\d+)s \((.*)\)$/i, "第 $1 次重试，$2 秒后（$3）"],
  [/^new chats paused until (.*)$/i, "新聊天已暂停，直到 $1"],
  [/^daily new-chat cap \((\d+)\) reached - continues tomorrow$/i, "已达每日新聊天上限（$1）——明天继续"],
  [/^stopped - nothing was sent$/i, "已停止——未发送任何内容"],
];

export function translateAgentText(text: string, lang: "en" | "zh"): string {
  if (lang !== "zh" || !text) return text;
  const times = /^(.*?) \(tried (\d+) times\)$/.exec(text.trim());
  if (times) return `${translateAgentText(times[1] ?? "", lang)}（已尝试 ${times[2]} 次）`;
  const t = text.trim();
  for (const [re, zh] of AGENT_ZH) {
    const m = re.exec(t);
    if (m) return zh.replace(/\$(\d)/g, (_x, i: string) => m[Number(i)] ?? "");
  }
  return text;
}
