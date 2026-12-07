import { randomUUID } from 'node:crypto';
import type { ExtensionAPI, ExtensionContext } from '@earendil-works/pi-coding-agent';
import { type SendHook, unixHook } from './rpc.ts';

export default function evolis(pi: ExtensionAPI): void {
  const path = process.env.EVOLIS_PI_SOCKET;
  if (path) register(pi, unixHook(path));
}

export function register(pi: ExtensionAPI, send: SendHook): void {
  let turn: { context: { session_id: string; turn_id: string }; checked: boolean } | undefined;
  let continued = false;

  pi.on('agent_start', () => {
    turn = undefined;
  });
  // Pi emits agent_start again within the same activity when it continues.
  pi.on('agent_settled', () => {
    turn = undefined;
    continued = false;
  });
  pi.on('session_start', () => {
    turn = undefined;
    continued = false;
  });
  pi.on('turn_start', (_, ctx) => {
    turn = { context: { session_id: ctx.sessionManager.getSessionId(), turn_id: randomUUID() }, checked: false };
  });

  async function observe(ctx: ExtensionContext, hook: 'pre_tool_call' | 'post_tool_call',
    call: { toolCallId: string; toolName: string }): Promise<void> {
    if (!turn || turn.context.session_id !== ctx.sessionManager.getSessionId()) return;
    try {
      await send({ ...turn.context, hook, observe_only: true, call_id: call.toolCallId, tool_name: call.toolName });
    } catch {
      // Observations are best effort and may never change the tool path.
    }
  }

  pi.on('tool_call', (event, ctx) => observe(ctx, 'pre_tool_call', event));
  pi.on('tool_result', (event, ctx) => observe(ctx, 'post_tool_call', event));
  pi.on('agent_before_settle', async (event, ctx) => {
    const active = turn;
    if (!active || active.checked || active.context.session_id !== ctx.sessionManager.getSessionId() || continued ||
        event.continue || !event.context.canContinue || event.outcome !== 'completed') return;
    active.checked = true;
    try {
      const decision = await send({ ...active.context, hook: 'post_llm_call', observe_only: false });
      if (decision.decision !== 'prompt' || active !== turn || active.context.session_id !== ctx.sessionManager.getSessionId()) return;
      // Bound fixture continuation to one additional provider request per agent run.
      continued = true;
      return { continue: true, entries: [...event.entries, {
        type: 'custom_message', customType: 'evolis-continuation', content: decision.prompt, display: true,
      }] };
    } catch {
      const message = 'Evolis continuation unavailable; no automatic continuation was requested.';
      if (ctx.hasUI) ctx.ui.notify(message, 'warning');
      else process.stderr.write(`${message}\n`);
    }
  });
}
