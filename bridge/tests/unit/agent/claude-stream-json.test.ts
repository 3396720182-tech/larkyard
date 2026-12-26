import { chmod, mkdtemp, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { afterEach, describe, expect, it } from 'vitest';
import { ClaudeAdapter } from '../../../src/agent/claude/adapter.js';
import { translateEvent } from '../../../src/agent/claude/stream-json.js';
import type { AgentEvent } from '../../../src/agent/types.js';
import { initialState, reduce } from '../../../src/card/run-state.js';
import { renderText } from '../../../src/card/text-renderer.js';
import { renderCard } from '../../../src/card/run-renderer.js';

describe('Claude stream-json translator', () => {
  it('translates system init metadata', () => {
    expect([
      ...translateEvent({
        type: 'system',
        subtype: 'init',
        session_id: 'sess-1',
        cwd: '/repo',
        model: 'sonnet',
      }),
    ]).toEqual([
      { type: 'system', sessionId: 'sess-1', cwd: '/repo', model: 'sonnet' },
    ]);
    expect([...translateEvent({ type: 'system', subtype: 'init', session_id: 'sess-1' })][0]).not.toHaveProperty('threadId');
  });

  it('translates assistant text, thinking, and tool_use blocks in order', () => {
    expect([
      ...translateEvent({
        type: 'assistant',
        message: {
          content: [
            { type: 'text', text: 'hello' },
            { type: 'thinking', thinking: 'checking' },
            { type: 'tool_use', id: 'tool-1', name: 'Bash', input: { command: 'pwd' } },
          ],
        },
      }),
    ]).toEqual([
      { type: 'text', delta: 'hello' },
      { type: 'thinking', delta: 'checking' },
      { type: 'tool_use', id: 'tool-1', name: 'Bash', input: { command: 'pwd' } },
    ]);
  });

  it('translates user tool_result blocks including structured output and errors', () => {
    expect([
      ...translateEvent({
        type: 'user',
        message: {
          content: [
            { type: 'tool_result', tool_use_id: 'tool-1', content: 'ok' },
            {
              type: 'tool_result',
              tool_use_id: 'tool-2',
              content: [{ type: 'text', text: 'bad' }],
              is_error: true,
            },
          ],
        },
      }),
    ]).toEqual([
      { type: 'tool_result', id: 'tool-1', output: 'ok', isError: false },
      {
        type: 'tool_result',
        id: 'tool-2',
        output: JSON.stringify([{ type: 'text', text: 'bad' }]),
        isError: true,
      },
    ]);
  });

  it('translates result usage before done', () => {
    expect([
      ...translateEvent({
        type: 'result',
        session_id: 'sess-2',
        usage: { input_tokens: 12, output_tokens: 34, cache_read_input_tokens: 5 },
        total_cost_usd: 0.1234,
      }),
    ]).toEqual([
      { type: 'usage', inputTokens: 12, outputTokens: 34, cachedInputTokens: 5, costUsd: 0.1234 },
      { type: 'done', sessionId: 'sess-2', terminationReason: 'normal' },
    ]);
    expect([...translateEvent({ type: 'result', session_id: 'sess-2' })][0]).not.toHaveProperty('threadId');
  });

  it('translates HTTP 401 and 503 retries, without forwarding provider details', () => {
    const retry = { type: 'system', subtype: 'api_retry', error: 'provider detail' };
    expect([...translateEvent({ ...retry, error_status: 401 })]).toEqual([{ type: 'auth_retry' }]);
    expect([...translateEvent({ ...retry, error_status: 503 })]).toEqual([{ type: 'service_retry' }]);
    expect([...translateEvent({ ...retry, error_status: 404 })]).toEqual([]);
  });

  it.each([
    [401, 'authentication_failed', '认证失败'],
    [404, 'model_not_found', '模型'],
  ] as const)('reports HTTP %i once even if the result subtype is success', (status, error, reason) => {
    const events = [
      ...translateEvent({
        type: 'assistant', error, api_error_status: status,
        message: { content: [{ type: 'text', text: 'provider detail' }] },
      }),
      ...translateEvent({
        type: 'result', subtype: 'success', is_error: true, api_error_status: status,
        result: 'provider detail', usage: { input_tokens: 4 },
      }),
    ];
    expect(events.map(e => e.type)).toEqual(['usage', 'error']);
    const state = events.reduce(reduce, initialState);
    expect(state.terminal).toBe('error');
    for (const rendered of [renderText(state), JSON.stringify(renderCard(state))]) {
      expect(rendered.split(String(status))).toHaveLength(2);
      expect(rendered).toContain(reason);
      expect(rendered).not.toContain('provider detail');
    }
  });

  it('keeps a non-HTTP result error distinct from a failed tool call', () => {
    expect([...translateEvent({ type: 'result', is_error: true, errors: ['session missing'] })]).toEqual([
      { type: 'error', message: 'session missing', terminationReason: 'failed' },
    ]);
  });

  it('redacts diagnostic details in other failed results', () => {
    const [event] = translateEvent({ type: 'result', is_error: true, result: 'denied token=fixture' });
    expect(event).toMatchObject({ type: 'error', message: 'denied token=[REDACTED]' });
  });

  it('ignores unknown, empty, and incomplete raw events', () => {
    expect([...translateEvent(null)]).toEqual([]);
    expect([...translateEvent({ type: 'assistant', message: { content: [{ type: 'text', text: '' }] } })]).toEqual([]);
    expect([...translateEvent({ type: 'assistant', message: { content: [{ type: 'tool_use', id: 't' }] } })]).toEqual([]);
    expect([...translateEvent({ type: 'system', subtype: 'other' })]).toEqual([]);
  });
});

describe('Claude stream-json reader behavior', () => {
  let cleanup: (() => Promise<void>) | undefined;

  const retry = (status: number) => ({ type: 'system', subtype: 'api_retry', error_status: status });
  const auth = retry(401);
  const answer = { type: 'assistant', message: { content: [{ type: 'text', text: 'answer' }] } };
  async function read(lines: object[], initialAuthRetries?: number) {
    const binary = await createFakeBinary(
      [...lines, answer, { type: 'result', is_error: false }].map(e => JSON.stringify(e)), 0, '',
    );
    cleanup = binary.cleanup;
    const run = new ClaudeAdapter({ binary: binary.path }).run({
      runId: 'auth', prompt: 'hi', cwd: tmpdir(), initialAuthRetries,
    });
    return collect(run.events);
  }

  it('stops before retrying a third consecutive 401 during startup', async () => {
    const events = await read([auth, auth, auth], 2);
    expect(events).toEqual([
      { type: 'auth_retry' }, { type: 'auth_retry' },
      { type: 'error', message: expect.stringContaining('401'), terminationReason: 'failed' },
    ]);
  });

  it.each([
    { name: 'recovery on the second retry', lines: [auth, auth], limit: 2 },
    { name: 'a different error between retries', lines: [auth, auth, retry(503), auth], limit: 2 },
    { name: 'a non-IM run', lines: [auth, auth, auth], limit: undefined },
    { name: 'existing text', lines: [answer, auth, auth, auth], limit: 2 },
    { name: 'thinking', lines: [
      { type: 'assistant', message: { content: [{ type: 'thinking', thinking: 'working' }] } },
      auth, auth, auth,
    ], limit: 2 },
    { name: 'a tool call', lines: [
      { type: 'assistant', message: { content: [{ type: 'tool_use', id: 't', name: 'Read' }] } },
      auth, auth, auth,
    ], limit: 2 },
  ])('keeps Claude running for $name', async ({ lines, limit }) => {
    const events = await read(lines, limit);
    expect(events.at(-1)).toMatchObject({ type: 'done' });
  });

  afterEach(async () => {
    await cleanup?.();
    cleanup = undefined;
  });

  it('skips non-JSON stdout lines and reports non-zero stderr detail without redacting visible paths', async () => {
    const stderr = 'fatal stderr at /Users/example/work/repo/file.ts';
    const binary = await createFakeBinary([
      'not json',
      JSON.stringify({ type: 'assistant', message: { content: [{ type: 'text', text: 'kept' }] } }),
    ], 7, stderr);
    cleanup = binary.cleanup;

    const run = new ClaudeAdapter({ binary: binary.path }).run({
      runId: 'run-reader',
      prompt: 'hi',
      cwd: tmpdir(),
    });
    const events = await collect(run.events);

    expect(events).toEqual([
      { type: 'text', delta: 'kept' },
      {
        type: 'error',
        message: `claude exited with code 7: ${stderr}`,
        terminationReason: 'failed',
      },
    ]);
  });
});

async function collect(events: AsyncIterable<AgentEvent>): Promise<AgentEvent[]> {
  const out: AgentEvent[] = [];
  for await (const event of events) out.push(event);
  return out;
}

async function createFakeBinary(lines: string[], exitCode: number, stderr: string): Promise<{
  path: string;
  cleanup(): Promise<void>;
}> {
  const dir = await mkdtemp(join(tmpdir(), 'claude-stream-json-test-'));
  const path = join(dir, 'fake-claude.mjs');
  await writeFile(
    path,
    [
      '#!/usr/bin/env node',
      `const lines = ${JSON.stringify(lines)};`,
      'for (const line of lines) console.log(line);',
      `process.stderr.write(${JSON.stringify(stderr)});`,
      `process.exit(${exitCode});`,
    ].join('\n'),
    'utf8',
  );
  await chmod(path, 0o755);
  return {
    path,
    cleanup: async () => {
      const { rm } = await import('node:fs/promises');
      await rm(dir, { recursive: true, force: true });
    },
  };
}
