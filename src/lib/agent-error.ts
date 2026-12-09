export const AGENT_DOWN = "The agent is not running — start run-agent.bat.";
export const CHAT_AGENT_DOWN = "Chat agent is not running — start it with run-agent.bat.";
export const AGENT_BUSY =
  "The agent is busy and did not answer this request — work may already be running. Check Agents/Data Sourcing before retrying.";

export const isAgentDownError = (error: string) =>
  error === AGENT_DOWN || error === CHAT_AGENT_DOWN;

/** One dropped request while work is running is not proof the
 * agent is down. Probe /health before using an agent-down message. */
export async function agentDownOrBusy(base: string, down = AGENT_DOWN): Promise<string> {
  try {
    const health = await fetch(`${base.replace(/\/+$/, "")}/health`, {
      signal: AbortSignal.timeout(3000),
    });
    if (health.ok) return AGENT_BUSY;
  } catch {
    /* genuinely unreachable */
  }
  return down;
}
