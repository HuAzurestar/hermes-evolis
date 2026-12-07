import { lstat } from 'node:fs/promises';
import { createConnection } from 'node:net';
import { dirname, isAbsolute } from 'node:path';

const limit = 1_048_576;
const timeout = 1_000;
const unavailable = 'Evolis RPC unavailable or returned an invalid decision';

interface Context {
  session_id: string;
  turn_id: string;
  observe_only: boolean;
}

export type Hook = Context & (
  | { hook: 'post_llm_call' }
  | { hook: 'pre_tool_call' | 'post_tool_call'; call_id: string; tool_name: string }
);

export type Decision = { decision: 'pass' } | { decision: 'prompt'; prompt: string };
export type SendHook = (event: Hook) => Promise<Decision>;

function object(value: unknown): Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) throw new Error(unavailable);
  return value as Record<string, unknown>;
}

function response(frame: Buffer, id: number): Record<string, unknown> {
  const text = new TextDecoder('utf-8', { fatal: true, ignoreBOM: true }).decode(frame);
  if (text.startsWith('\uFEFF') || text.includes('\r')) throw new Error(unavailable);
  const decoded: unknown = JSON.parse(text);
  const envelope = object(decoded);
  if (Object.keys(envelope).length !== 3 || envelope.jsonrpc !== '2.0' || envelope.id !== id) {
    throw new Error(unavailable);
  }
  return object(envelope.result);
}

async function verifyEndpoint(path: string): Promise<void> {
  if (!isAbsolute(path)) throw new Error(unavailable);
  const [parent, socket] = await Promise.all([lstat(dirname(path)), lstat(path)]);
  const uid = process.getuid?.();
  if (uid === undefined || !parent.isDirectory() || parent.uid !== uid || (parent.mode & 0o077) !== 0 ||
      !socket.isSocket() || socket.uid !== uid || (socket.mode & 0o777) !== 0o600) {
    throw new Error(unavailable);
  }
}

export function unixHook(path: string): SendHook {
  return async (event) => {
    try {
      await verifyEndpoint(path);
      return await exchange(path, event);
    } catch {
      // No peer payload, paths, credentials, or raw transport errors in the host UI.
      throw new Error(unavailable);
    }
  };
}

function exchange(path: string, event: Hook): Promise<Decision> {
  return new Promise((resolve, reject) => {
    const socket = createConnection({ path });
    const timer = setTimeout(fail, timeout);
    let id = 1;
    let bytes = 0;
    let chunks: Buffer[] = [];
    function dispose() {
      clearTimeout(timer);
      socket.destroy();
    }
    function fail() {
      dispose();
      reject(new Error(unavailable));
    }
    function send(method: string, params: object) {
      const request = `${JSON.stringify({ jsonrpc: '2.0', id, method, params })}\n`;
      if (Buffer.byteLength(request) > limit) {
        fail();
        return;
      }
      socket.write(request);
    }
    socket.once('connect', () => { send('handshake', { versions: [1] }); });
    socket.on('error', fail);
    socket.once('close', fail);
    socket.on('data', (chunk: Buffer) => {
      const boundary = chunk.indexOf(10);
      bytes += chunk.length;
      if (bytes > limit || (boundary !== -1 && boundary !== chunk.length - 1)) {
        fail();
        return;
      }
      chunks.push(boundary === -1 ? chunk : chunk.subarray(0, boundary));
      if (boundary === -1) return;
      try {
        const result = response(Buffer.concat(chunks), id);
        if (id === 1) {
          if (result.version !== 1 || Object.keys(result).length !== 1) {
            fail();
            return;
          }
          id = 2;
          bytes = 0;
          chunks = [];
          send('hook.event', event);
          return;
        }
        const decision = readDecision(result, event.observe_only);
        dispose();
        resolve(decision);
      } catch {
        fail();
      }
    });
  });
}

function readDecision(result: Record<string, unknown>, observeOnly: boolean): Decision {
  if (result.decision === 'pass' && Object.keys(result).length === 1) return { decision: 'pass' };
  if (!observeOnly && result.decision === 'prompt' && Object.keys(result).length === 2 &&
      typeof result.prompt === 'string' && result.prompt.trim()) {
    return { decision: 'prompt', prompt: result.prompt };
  }
  // v1 resume carries an ID, not a verified local resume grant; do not consume it here.
  throw new Error(unavailable);
}
