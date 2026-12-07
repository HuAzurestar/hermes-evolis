import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { chmod, mkdtemp, rm } from 'node:fs/promises';
import { createServer, type Socket } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { createInterface } from 'node:readline';
import { test, type TestContext } from 'node:test';
import type { ExtensionAPI } from '@earendil-works/pi-coding-agent';
import { register } from '../src/index.ts';
import { type Hook, unixHook } from '../src/rpc.ts';

const authority: Hook = {
  session_id: 'test-session', turn_id: 'test-turn', hook: 'post_llm_call', observe_only: false,
};
const prompt = { decision: 'prompt', prompt: 'Continue the fixture task' } as const;

async function fixture(t: TestContext, reply: (socket: Socket) => void) {
  const root = await mkdtemp(join(tmpdir(), 'pi-'));
  const path = join(root, 's');
  const frames: unknown[] = [];
  const server = createServer((socket) => {
    const lines = createInterface({ input: socket });
    lines.on('line', (line) => {
      const request: unknown = JSON.parse(line);
      frames.push(request);
      if (frames.length === 1) {
        socket.write('{"jsonrpc":"2.0","id":1,');
        socket.write('"result":{"version":1}}\n');
      } else {
        reply(socket);
      }
    });
  });
  t.after(async () => {
    if (server.listening) {
      server.close();
      await once(server, 'close');
    }
    await rm(root, { force: true, recursive: true });
  });
  server.listen(path);
  await once(server, 'listening');
  await chmod(path, 0o600);
  return { path, frames };
}

await test('negotiates v1 and correlates the authorized decision over Unix IPC', async (t) => {
  const { path, frames } = await fixture(t, (socket) => {
    socket.write(`${JSON.stringify({ jsonrpc: '2.0', id: 2, result: prompt })}\n`);
  });
  assert.deepEqual(await unixHook(path)(authority), prompt);
  assert.deepEqual(frames, [
    { jsonrpc: '2.0', id: 1, method: 'handshake', params: { versions: [1] } },
    { jsonrpc: '2.0', id: 2, method: 'hook.event', params: authority },
  ]);
});

for (const [name, response, observeOnly] of [
  ['an unsolicited decision on an observation', { jsonrpc: '2.0', id: 2, result: prompt }, true],
  ['a mismatched response ID', { jsonrpc: '2.0', id: 3, result: prompt }, false],
  ['a denied hook', { jsonrpc: '2.0', id: 2, error: { code: -32004, message: 'Tool not allowed' } }, false],
] as const) {
  await test(`rejects ${name} without replay`, async (t) => {
    const { path, frames } = await fixture(t, (socket) => socket.write(`${JSON.stringify(response)}\n`));
    await assert.rejects(unixHook(path)({ ...authority, observe_only: observeOnly }), /invalid decision/);
    assert.equal(frames.length, 2);
  });
}

await test('rejects a stalled peer within the exchange deadline', async (t) => {
  const { path, frames } = await fixture(t, (socket) => socket.write('{"jsonrpc":"2.0"'));
  await assert.rejects(unixHook(path)(authority), /invalid decision/);
  assert.equal(frames.length, 2);
});

await test('projects tool metadata and injects only one approved continuation', async () => {
  type Handler = (event: unknown, context: unknown) => unknown;
  const handlers = new Map<string, Handler>();
  const hooks: Hook[] = [];
  const pi = { on: (name: string, handler: Handler) => handlers.set(name, handler) };
  register(pi as unknown as ExtensionAPI, (hook) => {
    hooks.push(hook);
    return Promise.resolve(hook.observe_only ? { decision: 'pass' } : prompt);
  });
  const context = { sessionManager: { getSessionId: () => 'test-session' }, hasUI: false };
  const emit = (name: string, fields: object = {}) => {
    const handler = handlers.get(name);
    assert.ok(handler, name);
    return handler(fields, context);
  };
  emit('agent_start');
  emit('turn_start');
  const tool = { toolName: 'example', toolCallId: 'parent/1', parentToolCallId: 'parent', input: { secret: 'sentinel' } };
  await emit('tool_call', tool);
  await emit('tool_result', { ...tool, content: ['sentinel'] });
  const entry = { type: 'custom', customType: 'other-extension', data: 'keep' };
  const boundary = { outcome: 'completed', context: { canContinue: true }, continue: false, entries: [entry] };
  assert.equal(await emit('agent_before_settle', { ...boundary, outcome: 'aborted' }), undefined);
  assert.deepEqual(await emit('agent_before_settle', boundary), {
    continue: true, entries: [entry, { type: 'custom_message', customType: 'evolis-continuation', content: prompt.prompt, display: true }],
  });
  emit('agent_start');
  emit('turn_start');
  assert.equal(await emit('agent_before_settle', boundary), undefined);
  const turn_id = hooks[0]?.turn_id;
  assert.ok(turn_id);
  const metadata = { session_id: 'test-session', turn_id, call_id: 'parent/1', tool_name: 'example', observe_only: true };
  assert.deepEqual(hooks, [
    { ...metadata, hook: 'pre_tool_call' }, { ...metadata, hook: 'post_tool_call' }, { ...authority, turn_id },
  ]);
  emit('agent_settled');
  emit('agent_start');
  emit('turn_start');
  assert.ok(await emit('agent_before_settle', boundary));
});

await test('pinned Pi boots the opt-in extension in RPC mode without a model call', async () => {
  const root = await mkdtemp(join(tmpdir(), 'pi-'));
  try {
    const env = { PATH: process.env.PATH, HOME: root, PI_CODING_AGENT_DIR: root, EVOLIS_PI_SOCKET: join(root, 's') };
    const child = spawn('pi', ['--mode', 'rpc', '--no-session', '--no-mcp', '-e', 'src/index.ts'], {
      cwd: process.cwd(), env, signal: AbortSignal.timeout(15_000),
    });
    let errors = '';
    child.stderr.setEncoding('utf8').on('data', (data: string) => { errors += data; });
    const output: string[] = [];
    const lines = createInterface({ input: child.stdout });
    lines.on('line', (line) => output.push(line));
    child.stdin.end('{"id":"state","type":"get_state"}\n');
    assert.deepEqual(await once(child, 'close'), [0, null], errors);
    assert.doesNotMatch(errors, /extension.*(?:error|fail)|failed to load/i);
    assert.ok(output.some((line) => /"id":"state"/.test(line) && /"success":true/.test(line)), output.join('\n'));
  } finally {
    await rm(root, { force: true, recursive: true });
  }
});
