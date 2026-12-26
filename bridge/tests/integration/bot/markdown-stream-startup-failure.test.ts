import type { NormalizedMessage } from '@larksuite/channel';
import { realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { afterAll, afterEach, beforeAll, describe, expect, it, vi } from 'vitest';
import type { AgentEvent } from '../../../src/agent/types.js';
import type { FakeAgentEvents } from '../../helpers/fake-agent.js';
import { createDefaultProfileConfig } from '../../../src/config/profile-schema.js';
import { log } from '../../../src/core/logger.js';
import { SessionStore } from '../../../src/session/store.js';
import { WorkspaceStore } from '../../../src/workspace/store.js';
import { FakeAgentAdapter } from '../../helpers/fake-agent.js';
import { createTmpProfile, type TmpProfile } from '../../helpers/tmp-profile.js';

const sdkMock = vi.hoisted(() => ({
  channel: undefined as FakeLarkChannel | undefined,
  createLarkChannel: vi.fn(() => {
    if (!sdkMock.channel) throw new Error('fake channel not configured');
    return sdkMock.channel;
  }),
}));

vi.mock('@larksuite/channel', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@larksuite/channel')>();
  return {
    ...actual,
    createLarkChannel: sdkMock.createLarkChannel,
  };
});

import { startChannel } from '../../../src/bot/channel.js';

interface MessageHandlerMap {
  message?: (msg: NormalizedMessage) => Promise<void> | void;
}

interface FakeLarkChannel {
  botIdentity: { openId: string; name: string };
  handlers: MessageHandlerMap;
  sent: Array<{ chatId: string; content: unknown; options?: unknown }>;
  rawClient: {
    request: ReturnType<typeof vi.fn>;
    application: {
      v6: {
        application: {
          get: ReturnType<typeof vi.fn>;
        };
      };
    };
    im: {
      v1: {
        message: {
          get: ReturnType<typeof vi.fn>;
        };
        messageReaction: {
          create: ReturnType<typeof vi.fn>;
          delete: ReturnType<typeof vi.fn>;
        };
      };
    };
  };
  on(handlers: MessageHandlerMap): void;
  connect(): Promise<void>;
  disconnect(): Promise<void>;
  getChatMode(chatId: string): Promise<'group' | 'topic'>;
  getConnectionStatus(): { state: 'connected'; reconnectAttempts: number };
  send(chatId: string, content: unknown, options?: unknown): Promise<{ messageId: string }>;
  createCard(card: object): Promise<{ cardId: string }>;
  updateCardById(cardId: string, card: object, sequence: number): Promise<void>;
  recallMessage: ReturnType<typeof vi.fn>;
  stream(chatId: string, input: unknown, options?: unknown): Promise<void>;
  addReaction(messageId: string, emojiType: string): Promise<string>;
  removeReaction(messageId: string, reactionId: string): Promise<void>;
}

type StreamFn = FakeLarkChannel['stream'];
type SendFn = FakeLarkChannel['send'];

const cleanups: Array<() => Promise<void>> = [];

afterEach(async () => {
  vi.restoreAllMocks();
  sdkMock.channel = undefined;
  sdkMock.createLarkChannel.mockClear();
  await Promise.all(cleanups.splice(0).map((cleanup) => cleanup()));
});

describe('markdown stream startup failures', () => {
  // These cases wait out the real grace window; keep it at the old 3 s.
  beforeAll(() => vi.stubEnv('LARK_STREAM_TERMINAL_GRACE_MS', '3000'));
  afterAll(() => vi.unstubAllEnvs());

  it.each([
    ['auth_retry', '401'], ['service_retry', '503'],
  ] as const)('Claude Markdown %s 在正文前提示一次，恢复后清除', async (type, status) => {
    const frames: string[] = [];
    const h = await createHarness({
      agentKind: 'claude',
      createCard: async (card) => {
        frames.push(JSON.stringify(card));
        return { cardId: 'card_1' };
      },
      updateCardById: async (_, card) => { frames.push(JSON.stringify(card)); },
    });
    const resume = deferred<void>();
    async function* events(): AsyncGenerator<AgentEvent> {
      yield { type };
      yield { type };
      await resume.promise;
      yield { type: 'text', delta: '恢复后的答案' };
      yield { type: 'done', terminationReason: 'normal' };
    }
    const run = h.agent.run.bind(h.agent);
    vi.spyOn(h.agent, 'run').mockImplementation(opts => Object.assign(run(opts), { events: events() }));
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_retry', 'run'));
    try {
      await waitFor(() => h.channel.sent.length === 1);
      expect(frames[0]).toContain(status);
    } finally {
      resume.resolve();
    }
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(h.channel.sent).toHaveLength(1);
    expect(frames.filter(frame => frame.includes('正在重试'))).toHaveLength(1);
    expect(frames.at(-1)).toContain('恢复后的答案');
    expect(frames.at(-1)).not.toContain(status);
  });

  it.each([
    ['auth_retry', '401', '认证失败'], ['service_retry', '503', '服务暂不可用'],
  ] as const)('Claude 卡片模式连续 %s 只展示一次，最终错误覆盖提示', async (type, status, reason) => {
    const frames: string[] = [];
    const h = await createHarness({
      agentKind: 'claude',
      messageReply: 'card',
      events: [
        { type },
        { type },
        { type: 'error', message: reason + '（HTTP ' + status + '）', terminationReason: 'failed' },
      ],
      stream: async (_, input) => {
        const { card } = input as {
          card: { initial: object; producer(ctrl: { update(next: object): Promise<void> }): Promise<void> };
        };
        frames.push(JSON.stringify(card.initial));
        await card.producer({ update: async next => { frames.push(JSON.stringify(next)); } });
      },
    });
    const info = vi.spyOn(log, 'info');
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_retry_card', 'run'));
    await waitFor(() => info.mock.calls.some(([phase, event]) => phase === 'flush' && event === 'end'));
    expect(frames[0]).toContain(status);
    expect(frames.filter(frame => frame.includes('正在重试'))).toHaveLength(1);
    expect(frames.at(-1)).not.toContain('正在重试');
    expect(frames.at(-1)?.split(status)).toHaveLength(2);
    expect(frames).toHaveLength(2);
    expect(h.channel.sent).toHaveLength(0);
    expect(h.channel.rawClient.im.v1.messageReaction.create).not.toHaveBeenCalled();
  });

  it('does not leave the IM queue blocked when the agent exits before stream producer starts', async () => {
    const h = await createHarness();
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_first', 'first'));
    await waitFor(() => h.agent.runOptions.length === 1);

    await h.channel.handlers.message?.(message('om_second', 'second'));
    await waitFor(() => h.agent.runOptions.length === 2);

    expect(h.channel.rawClient.im.v1.messageReaction.delete).toHaveBeenCalledWith(
      expect.objectContaining({
        path: { message_id: 'om_first', reaction_id: 'reaction_1' },
      }),
    );
    expect(lastMarkdown(h.channel)).toContain('agent 失败');
    expect(lastMarkdown(h.channel)).toContain('codex exited with code 1');
  });

  it.each(['markdown', 'text'] as const)('%s 排队立即确认，同批只确认一次，停止清除待处理表情', async (messageReply) => {
    const h = await createHarness({ messageReply });
    const gate = deferred<void>();
    async function* events(): AsyncGenerator<AgentEvent> {
      yield { type: 'system' };
      await gate.promise;
      yield { type: 'text', delta: 'answer' };
      yield { type: 'done', terminationReason: 'normal' };
    }
    const run = h.agent.run.bind(h.agent);
    vi.spyOn(h.agent, 'run').mockImplementation(opts => Object.assign(run(opts), { events: events() }));
    const reactions = h.channel.rawClient.im.v1.messageReaction;
    await startTestBridge(h);
    try {
      await h.channel.handlers.message?.(message('om_first', 'first'));
      expect(reactions.create).toHaveBeenCalledTimes(1);
      expect(h.agent.runOptions).toHaveLength(0);
      await waitFor(() => h.agent.runOptions.length === 1);
      await h.channel.handlers.message?.(message('om_next', 'next'));
      await h.channel.handlers.message?.(message('om_more', 'more'));
      expect(reactions.create).toHaveBeenCalledTimes(2);
      expect(h.agent.runOptions).toHaveLength(1);
      await h.channel.handlers.message?.(message('om_stop', '/stop'));
      await waitFor(() => reactions.delete.mock.calls.length > 0);
      expect(reactions.delete).toHaveBeenCalledWith(expect.objectContaining({
        path: { message_id: 'om_next', reaction_id: 'reaction_1' },
      }));
    } finally {
      gate.resolve();
    }
    await waitFor(() => reactions.delete.mock.calls.length === 2);
    expect(h.agent.runOptions).toHaveLength(1);
  });

  it('does not wait for the working reaction before draining a failed agent run', async () => {
    const reaction = deferred<{ data: { reaction_id: string } }>();
    const h = await createHarness({
      reactionCreate: () => reaction.promise,
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_first', 'first'));
    await waitFor(() => h.agent.runOptions.length === 1);

    await h.channel.handlers.message?.(message('om_second', 'second'));
    await waitFor(() => h.agent.runOptions.length === 2, 1000);

    expect(lastMarkdown(h.channel)).toContain('agent 失败');

    reaction.resolve({ data: { reaction_id: 'reaction_1' } });
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
  });

  it('建卡超过宽限期才失败时记一条迟到的错误', async () => {
    const gate = deferred<{ cardId: string }>();
    const fail = vi.spyOn(log, 'fail').mockImplementation(() => {});
    const h = await createHarness({
      events: [
        [
          { type: 'text', delta: 'progress update' },
          {
            type: 'error',
            message: 'codex exited with code 1: Error loading config.toml',
            terminationReason: 'failed',
          },
        ],
        [{ type: 'done', terminationReason: 'normal' }],
      ],
      createCard: () => gate.promise,
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_first', 'first'));
    await waitFor(
      () => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0,
      4500,
    );

    await h.channel.handlers.message?.(message('om_second', 'second'));
    await waitFor(() => h.agent.runOptions.length === 2);

    gate.reject(new Error('late stream failed'));

    await waitFor(() =>
      fail.mock.calls.some((call) =>
        call[0] === 'stream' &&
        call[1] instanceof Error &&
        call[1].message === 'late stream failed' &&
        (call[2] as { step?: string } | undefined)?.step === 'stream-terminal-late',
      ),
    );
  }, 10_000);

  it('sends one dedicated non-streaming final reply alongside progress', async () => {
    const progress: string[] = [];
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'progress update' },
        { type: 'final_text', content: 'FINAL_SENTINEL' },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: async (_cardId, card) => {
        progress.push(JSON.stringify(card));
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_final', 'run'));
    await waitFor(() => h.channel.sent.some((s) => JSON.stringify(s.content).includes('FINAL_SENTINEL')));

    expect(progress.some((card) => card.includes('progress update'))).toBe(true);
    const finals = h.channel.sent.filter((s) => !JSON.stringify(s.content).includes('cardId'));
    expect(finals).toHaveLength(1);
    expect(JSON.stringify(finals[0]?.content)).toContain('FINAL_SENTINEL');
    expect(finals[0]?.options).toMatchObject({ replyTo: 'om_final' });
  });

  it('建卡期间积累的内容在回执后更新，无需等下个事件', async () => {
    const gate = deferred<{ cardId: string }>();
    const paused = deferred<void>();
    const end = deferred<void>();
    const updates: string[] = [];
    const h = await createHarness({
      createCard: () => gate.promise,
      updateCardById: async (_, card) => { updates.push(JSON.stringify(card)); },
    });
    async function* events(): AsyncGenerator<AgentEvent> {
      yield { type: 'text', delta: 'FIRST' };
      yield { type: 'text', delta: '_NEXT' };
      paused.resolve();
      await end.promise;
      yield { type: 'done', terminationReason: 'normal' };
    }
    const run = h.agent.run.bind(h.agent);
    vi.spyOn(h.agent, 'run').mockImplementation((opts) =>
      Object.assign(run(opts), { events: events() }),
    );
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_paused', 'run'));
    await paused.promise;
    gate.resolve({ cardId: 'card_paused' });
    await waitFor(() => updates.some((card) => card.includes('FIRST_NEXT')));
    end.resolve();
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(h.channel.sent).toHaveLength(1);
  });

  it('独立答案不等待建卡，迟到的卡不再发送', async () => {
    const gate = deferred<{ cardId: string }>();
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'progress' },
        { type: 'final_text', content: 'DIRECT_ANSWER' },
        { type: 'done', terminationReason: 'normal' },
      ],
      createCard: () => gate.promise,
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_slow_create', 'run'));
    await waitFor(() => h.channel.sent.length === 1, 2000);
    gate.resolve({ cardId: 'card_late' });
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(h.channel.sent.map((s) => s.content)).toEqual([{ markdown: 'DIRECT_ANSWER' }]);
  });

  it('独立答案和队列清理不等进度卡末帧回执', async () => {
    const gate = deferred<void>();
    const write = vi.fn(() => gate.promise);
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'progress' },
        { type: 'final_text', content: 'DIRECT_ANSWER' },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: write,
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_slow_write', 'run'));
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0, 2000);
    expect(write).toHaveBeenCalledTimes(1);
    expect(lastMarkdown(h.channel)).toBe('DIRECT_ANSWER');
    gate.resolve();
  });

  it('正文末帧在宽限期之后失败，确认失败后只补发一次', async () => {
    const gate = deferred<void>();
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'FIRST' },
        { type: 'text', delta: '_LAST' },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: () => gate.promise,
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_slow_body', 'run'));
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0, 5000);
    expect(h.channel.sent).toHaveLength(1);
    gate.reject(new Error('late write failure'));
    await waitFor(() => h.channel.recallMessage.mock.calls.length > 0);
    expect(h.channel.sent.map((s) => s.content)).toEqual([
      { cardId: 'card_1' }, { markdown: 'FIRST_LAST' },
    ]);
  }, 10000);

  it('opens no progress stream for a final-only round', async () => {
    // Codex 只给最终答案时不该先发一张进度卡：以前 SDK 一调用 stream() 就发一张
    // 空卡，用户先看到「(no content)」，过几秒被撤回，然后才看到答案。
    let cards = 0;
    const h = await createHarness({
      events: [
        { type: 'final_text', content: 'FINAL_ONLY_SENTINEL' },
        { type: 'done', terminationReason: 'normal' },
      ],
      createCard: async () => {
        cards += 1;
        return { cardId: 'card_unexpected' };
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_final_only', 'run'));
    await waitFor(() => h.channel.sent.length === 1);
    await new Promise((resolve) => setTimeout(resolve, 80));

    expect(cards).toBe(0);
    expect(h.channel.sent).toHaveLength(1);
    expect(lastMarkdown(h.channel)).toContain('FINAL_ONLY_SENTINEL');
  });

  it('does not repeat streamed text as the final reply when Codex held nothing back', async () => {
    // Codex 只把最后一条留成 final_text；异常结束时答案落在普通文本块里，
    // 进度卡已经显示过，最终回复不能再发一遍同样的文字。
    const progress: string[] = [];
    const h = await createHarness({
      events: [
        { type: 'text', delta: '这是答案' },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: async (_cardId, card) => {
        progress.push(JSON.stringify(card));
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_no_final', 'run'));
    await waitFor(() => progress.some((card) => card.includes('这是答案')));
    await new Promise((resolve) => setTimeout(resolve, 80));

    expect(h.channel.sent.filter((s) => !JSON.stringify(s.content).includes('cardId'))).toHaveLength(0);
  });

  it('建卡赶在宽限期结束前完成时不重复发', async () => {
    // 建卡要两次飞书往返。回复先结束时不能马上另发一条，否则答案会出现两遍。
    const seen: string[] = [];
    const h = await createHarness({
      agentKind: 'claude',
      events: [
        { type: 'text', delta: 'ANSWER_' },
        { type: 'text', delta: 'ONCE' },
        { type: 'done', terminationReason: 'normal' },
      ],
      createCard: async () => {
        await new Promise((resolve) => setTimeout(resolve, 200));
        return { cardId: 'card_slow' };
      },
      updateCardById: async (_cardId, card) => {
        seen.push(JSON.stringify(card));
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_slow_stream', 'run'));
    await waitFor(() => seen.some((card) => card.includes('ANSWER_ONCE')));
    expect(h.channel.sent).toHaveLength(1);
    expect(h.channel.sent[0]?.content).toEqual({ cardId: 'card_slow' });
    await new Promise((resolve) => setTimeout(resolve, 80));

    expect(h.channel.sent.filter((s) => !JSON.stringify(s.content).includes('cardId'))).toHaveLength(0);
  });

  it('放弃进度卡后不再把答案写进卡片', async () => {
    // 建卡超过宽限期还没完成就放弃，改发一条普通消息；之后卡片即使建成，
    // 也不能再把答案写进去，否则用户看到两遍。
    const gate = deferred<{ cardId: string }>();
    const updates: string[] = [];
    const h = await createHarness({
      agentKind: 'claude',
      events: [
        { type: 'text', delta: 'ANSWER_ONCE' },
        { type: 'done', terminationReason: 'normal' },
      ],
      createCard: () => gate.promise,
      updateCardById: async (_cardId, card) => {
        updates.push(JSON.stringify(card));
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_stuck_stream', 'run'));
    await waitFor(() => h.channel.sent.some((s) => JSON.stringify(s.content).includes('ANSWER_ONCE')), 6000);
    gate.resolve({ cardId: 'card_late' });
    await new Promise((resolve) => setTimeout(resolve, 80));

    const texts = h.channel.sent.filter((s) => !JSON.stringify(s.content).includes('cardId'));
    expect(texts).toHaveLength(1);
    expect(h.channel.sent).toHaveLength(1);
    expect(updates.some((card) => card.includes('ANSWER_ONCE'))).toBe(false);
  }, 15_000);

  it('建卡失败时只发一次 Codex 未单独保留的答案', async () => {
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'ANSWER' },
        { type: 'text', delta: '_AFTER_FAILURE' },
        { type: 'done', terminationReason: 'normal' },
      ],
      createCard: async () => { throw new Error('create failed'); },
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_failed', 'run'));
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(h.channel.sent).toHaveLength(1);
    expect(lastMarkdown(h.channel)).toBe('ANSWER_AFTER_FAILURE');
  });

  it('已发出的卡片在放弃后才返回回执时后台撤回', async () => {
    const receipt = deferred<{ messageId: string }>();
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'ANSWER_ONCE' },
        { type: 'done', terminationReason: 'normal' },
      ],
      send: async (_, content) => 'cardId' in (content as object)
        ? receipt.promise : { messageId: 'om_fallback' },
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_late_receipt', 'run'));
    await waitFor(() => h.channel.sent.length === 2, 6000);
    expect(lastMarkdown(h.channel)).toBe('ANSWER_ONCE');
    receipt.resolve({ messageId: 'om_late' });
    await waitFor(() => h.channel.recallMessage.mock.calls.length > 0);
    expect(h.channel.recallMessage).toHaveBeenCalledWith('om_late');
  }, 10_000);

  it('旧卡只冻结已送达的进度，末帧新出现的答案只进新卡', async () => {
    const created: string[] = [];
    const frozen: string[] = [];
    const h = await createHarness({
      agentKind: 'claude',
      createCard: async (card) => ({ cardId: 'card_' + created.push(JSON.stringify(card)) }),
      updateCardById: async (id, card) => {
        if (id === 'card_1') frozen.push(JSON.stringify(card));
      },
    });
    const end = deferred<void>();
    async function* events(): AsyncGenerator<AgentEvent> {
      yield { type: 'text', delta: '已送达进度' };
      await end.promise;
      yield { type: 'text', delta: '唯一答案' };
      yield { type: 'done', terminationReason: 'normal' };
    }
    const run = h.agent.run.bind(h.agent);
    vi.spyOn(h.agent, 'run').mockImplementation((opts) => Object.assign(run(opts), { events: events() }));
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_boundary', 'run'));
    await waitFor(() => h.channel.sent.length === 1);
    const now = Date.now;
    vi.spyOn(Date, 'now').mockImplementation(() => now() + 570_000);
    end.resolve();
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(frozen.at(-1)).toContain('已送达进度');
    expect(frozen.at(-1)).not.toContain('正在输出');
    expect(frozen.at(-1)).not.toContain('唯一答案');
    expect(created[1]).toContain('唯一答案');
    expect(h.channel.sent).toHaveLength(2);
  });

  it('换卡只从旧卡移除运行状态，隐藏工具导致回复变空时撤回所有卡', async () => {
    const created: string[] = [];
    const frozen: string[] = [];
    const h = await createHarness({
      createCard: async (card) => {
        created.push(JSON.stringify(card));
        return { cardId: 'card_' + created.length };
      },
      updateCardById: async (id, card) => {
        if (id === 'card_1') frozen.push(JSON.stringify(card));
      },
    });
    const advance = deferred<void>();
    const end = deferred<void>();
    const now = Date.now;
    let offset = 0;
    vi.spyOn(Date, 'now').mockImplementation(() => now() + offset);
    async function* events(): AsyncGenerator<AgentEvent> {
      yield { type: 'tool_use', id: 'tool', name: 'Read', input: {} };
      await advance.promise;
      yield { type: 'tool_result', id: 'tool', output: 'ok', isError: false };
      await end.promise;
      yield { type: 'done', terminationReason: 'normal' };
    }
    const run = h.agent.run.bind(h.agent);
    vi.spyOn(h.agent, 'run').mockImplementation((opts) =>
      Object.assign(run(opts), { events: events() }),
    );
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_tools', 'run'));
    await waitFor(() => h.channel.sent.length > 0);
    offset = 570_000;
    advance.resolve();
    await waitFor(() => h.channel.sent.some((s) => JSON.stringify(s.content).includes('card_2')));
    h.profileConfig.preferences = { ...h.profileConfig.preferences, showToolCalls: false };
    end.resolve();
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(h.channel.recallMessage.mock.calls).toEqual([['sent_1'], ['sent_2']]);
    expect(frozen.at(-1)).toContain('Read');
    expect(frozen.at(-1)).not.toContain('正在');
    expect(created[1]).toContain('正在思考');
  });

  it('最后一帧始终写不进去时补发完整答案，再撤回残缺的卡', async () => {
    const h = await createHarness({
      agentKind: 'claude',
      events: [
        { type: 'text', delta: 'FIRST' },
        { type: 'text', delta: '_LAST' },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: async () => { throw new Error('write failed'); },
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_write_fail', 'run'));
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(h.channel.sent.map((s) => s.content)).toEqual([
      { cardId: 'card_1' },
      { markdown: 'FIRST_LAST' },
    ]);
    expect(h.channel.recallMessage).toHaveBeenCalledWith('sent_1');
  });

  it('超过单元素长度的答案交给普通 Markdown 分段发送', async () => {
    const tail = 'long line\n'.repeat(3100);
    const updates: string[] = [];
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'FIRST' },
        { type: 'text', delta: tail },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: async (_, card) => { updates.push(JSON.stringify(card)); },
    });
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_long', 'run'));
    await waitFor(() => h.channel.rawClient.im.v1.messageReaction.delete.mock.calls.length > 0);
    expect(updates.every((card) => card.length < 30_000)).toBe(true);
    expect(lastMarkdown(h.channel)).toBe('FIRST' + tail.trimEnd());
  });

  it('进度卡更新失败时最终回复仍然发出', async () => {
    const warn = vi.spyOn(log, 'warn').mockImplementation(() => {});
    const h = await createHarness({
      events: [
        { type: 'text', delta: 'progress update' },
        { type: 'final_text', content: 'FINAL_AFTER_STREAM_FAILURE' },
        { type: 'done', terminationReason: 'normal' },
      ],
      updateCardById: async () => {
        throw new Error('progress stream failed');
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_stream_fail', 'run'));
    await waitFor(() =>
      h.channel.sent.some((s) => JSON.stringify(s.content).includes('FINAL_AFTER_STREAM_FAILURE')),
    );

    expect(warn).toHaveBeenCalledWith('stream', 'update-failed', {
      err: 'progress stream failed',
    });
  });

  it('does not record delivery when the final send has no message receipt', async () => {
    const fail = vi.spyOn(log, 'fail').mockImplementation(() => {});
    const info = vi.spyOn(log, 'info').mockImplementation(() => {});
    const h = await createHarness({
      events: [
        { type: 'final_text', content: 'FINAL_WITHOUT_RECEIPT' },
        { type: 'done', terminationReason: 'normal' },
      ],
      send: async () => ({ messageId: '' }),
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_no_receipt', 'run'));
    await waitFor(() =>
      fail.mock.calls.some(
        (call) => call[1] instanceof Error && call[1].message.includes('missing message receipt'),
      ),
    );

    expect(
      info.mock.calls.some((call) => call[0] === 'outbound' && call[1] === 'sent'),
    ).toBe(false);
  });

  it('Codex Card 建卡失败时保留异常结束前的普通正文和错误提示', async () => {
    const h = await createHarness({
      messageReply: 'card',
      events: [
        { type: 'text', delta: 'ANSWER_ONCE' },
        { type: 'error', message: 'turn failed', terminationReason: 'failed' },
      ],
      stream: async () => { throw new Error('create failed'); },
    });
    const info = vi.spyOn(log, 'info');
    await startTestBridge(h);
    await h.channel.handlers.message?.(message('om_card_failed', 'run'));
    await waitFor(() => info.mock.calls.some(([phase, event]) => phase === 'flush' && event === 'end'));
    expect(h.channel.sent).toHaveLength(1);
    const card = JSON.stringify(h.channel.sent[0]?.content);
    expect(card).toContain('ANSWER_ONCE');
    expect(card).toContain('turn failed');
  });

  it('sends one dedicated final reply card after progress completes in card mode', async () => {
    const progressCards: unknown[] = [];
    const h = await createHarness({
      messageReply: 'card',
      events: [
        { type: 'text', delta: 'progress update' },
        { type: 'final_text', content: 'FINAL_SENTINEL' },
        { type: 'done', terminationReason: 'normal' },
      ],
      stream: async (_chatId, input) => {
        const producer = (input as {
          card?: { producer?: (ctrl: { update(next: unknown): Promise<void> }) => Promise<void> };
        }).card?.producer;
        await producer?.({
          update: vi.fn(async (next: unknown) => {
            progressCards.push(next);
          }),
        });
      },
    });
    await startTestBridge(h);

    await h.channel.handlers.message?.(message('om_card_final', 'run'));
    await waitFor(() => h.channel.sent.length === 1);

    // Intermediate agent messages stream as progress; the final answer never
    // leaks into the progress card (it is held back for the dedicated reply).
    const progressJson = JSON.stringify(progressCards);
    expect(progressJson).toContain('progress update');
    expect(progressJson).not.toContain('FINAL_SENTINEL');

    // The terminal answer arrives as exactly one non-streaming card send.
    expect(h.channel.sent).toHaveLength(1);
    const finalJson = JSON.stringify(h.channel.sent[0]?.content);
    expect(finalJson).toContain('FINAL_SENTINEL');
    expect(finalJson).not.toContain('progress update');
    expect(h.channel.sent[0]?.options).toMatchObject({ replyTo: 'om_card_final' });
  });
});

async function createHarness(options: {
  reactionCreate?: () => Promise<{ data: { reaction_id: string } }>;
  stream?: StreamFn;
  send?: SendFn;
  /** markdown 模式的进度卡片走 createCard，不再走 stream()。用来模拟建卡失败。 */
  createCard?: (card: object) => Promise<{ cardId: string }>;
  /** 进度卡片的内容更新。 */
  updateCardById?: (cardId: string, card: object, sequence: number) => Promise<void>;
  /** One run's events, or one array per run. */
  events?: FakeAgentEvents;
  messageReply?: 'card' | 'markdown' | 'text';
  /** Codex holds its answer back for a dedicated final reply; Claude streams it. */
  agentKind?: 'claude' | 'codex';
} = {}): Promise<{
  tmp: TmpProfile;
  channel: FakeLarkChannel;
  agent: FakeAgentAdapter;
  sessions: SessionStore;
  workspaces: WorkspaceStore;
  profileConfig: ReturnType<typeof createDefaultProfileConfig>;
  controls: ReturnType<typeof createControls>;
}> {
  const tmp = await createTmpProfile('markdown-stream-startup-failure-');
  const workspace = await realpath(tmp.workspace);
  const baseProfileConfig = createDefaultProfileConfig({
    agentKind: options.agentKind ?? 'codex',
    accounts: {
      app: {
        id: 'cli_test',
        secret: 'secret',
        tenant: 'feishu',
      },
    },
    access: {
      allowedUsers: ['ou_user'],
    },
    codex: {
      binaryPath: '/usr/local/bin/codex',
    },
    ...(options.messageReply ? { preferences: { messageReply: options.messageReply, messageReplyMigrated: true } } : {}),
  });
  const profileConfig = {
    ...baseProfileConfig,
    workspaces: {
      ...baseProfileConfig.workspaces,
      default: workspace,
    },
  };
  const sessions = new SessionStore(join(tmp.profile, 'sessions.json'));
  const workspaces = new WorkspaceStore(join(tmp.profile, 'workspaces.json'));
  const agent = new FakeAgentAdapter({
    id: 'codex',
    displayName: 'Codex',
    events: options.events ?? [
      [
        {
          type: 'error',
          message: 'codex exited with code 1: Error loading config.toml',
          terminationReason: 'failed',
        },
      ],
      [{ type: 'done', terminationReason: 'normal' }],
    ],
  });
  const channel = createFakeLarkChannel(options);
  sdkMock.channel = channel;
  const controls = createControls(profileConfig);
  cleanups.push(async () => {
    await Promise.all([sessions.flush(), workspaces.flush()]);
    await tmp.cleanup();
  });
  return {
    tmp,
    channel,
    agent,
    sessions,
    workspaces,
    profileConfig,
    controls,
  };
}

async function startTestBridge(h: {
  profileConfig: ReturnType<typeof createDefaultProfileConfig>;
  agent: FakeAgentAdapter;
  sessions: SessionStore;
  workspaces: WorkspaceStore;
  controls: ReturnType<typeof createControls>;
}): Promise<void> {
  const bridge = await startChannel({
    cfg: h.profileConfig,
    agent: h.agent,
    sessions: h.sessions,
    workspaces: h.workspaces,
    controls: h.controls,
  });
  cleanups.push(() => bridge.disconnect());
}

function createFakeLarkChannel(harnessOptions: {
  reactionCreate?: () => Promise<{ data: { reaction_id: string } }>;
  stream?: StreamFn;
  send?: SendFn;
  createCard?: (card: object) => Promise<{ cardId: string }>;
  updateCardById?: (cardId: string, card: object, sequence: number) => Promise<void>;
} = {}): FakeLarkChannel {
  const handlers: MessageHandlerMap = {};
  const sent: FakeLarkChannel['sent'] = [];
  const channel: FakeLarkChannel = {
    handlers,
    sent,
    botIdentity: { openId: 'ou_bot', name: 'Bridge' },
    rawClient: {
      request: vi.fn(async () => ({ data: { items: [] } })),
      application: {
        v6: {
          application: {
            get: vi.fn(async () => ({
              data: { app: { owner: { owner_id: 'ou_owner' } } },
            })),
          },
        },
      },
      im: {
        v1: {
          message: {
            get: vi.fn(async () => ({ data: { items: [] } })),
          },
          messageReaction: {
            create: vi.fn(harnessOptions.reactionCreate ?? (async () => ({ data: { reaction_id: 'reaction_1' } }))),
            delete: vi.fn(async () => ({})),
          },
        },
      },
    },
    on(nextHandlers) {
      Object.assign(handlers, nextHandlers);
    },
    async connect() {},
    async disconnect() {},
    async getChatMode() {
      return 'group';
    },
    getConnectionStatus() {
      return { state: 'connected', reconnectAttempts: 0 };
    },
    async send(chatId, content, options) {
      sent.push({ chatId, content, options });
      if (harnessOptions.send) return harnessOptions.send(chatId, content, options);
      return { messageId: `sent_${sent.length}` };
    },
    recallMessage: vi.fn(async () => {}),
    async createCard(card) {
      if (harnessOptions.createCard) return harnessOptions.createCard(card);
      return { cardId: `card_${sent.length + 1}` };
    },
    async updateCardById(cardId, card, sequence) {
      if (harnessOptions.updateCardById) await harnessOptions.updateCardById(cardId, card, sequence);
    },
    stream: harnessOptions.stream ?? (async () => {
      await new Promise<void>(() => {});
    }),
    async addReaction(messageId, emojiType) {
      const r = await channel.rawClient.im.v1.messageReaction.create({
        path: { message_id: messageId },
        data: { reaction_type: { emoji_type: emojiType } },
      });
      return (r as { data?: { reaction_id?: string } })?.data?.reaction_id ?? '';
    },
    async removeReaction(messageId, reactionId) {
      await channel.rawClient.im.v1.messageReaction.delete({
        path: { message_id: messageId, reaction_id: reactionId },
      });
    },
  };
  return channel;
}

function deferred<T>(): {
  promise: Promise<T>;
  resolve: (value: T) => void;
  reject: (reason?: unknown) => void;
} {
  let resolve!: (value: T) => void;
  let reject!: (reason?: unknown) => void;
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

function createControls(profileConfig: ReturnType<typeof createDefaultProfileConfig>) {
  return {
    profile: 'codex',
    profileConfig,
    ownerRefreshState: 'unknown' as const,
    async refreshOwner() {},
    async restart() {},
    async exit() {},
    configPath: '/tmp/config.json',
    cfg: profileConfig,
    processId: 'proc_test',
  };
}

function message(messageId: string, content: string): NormalizedMessage {
  return {
    messageId,
    chatId: 'oc_dm',
    chatType: 'p2p',
    senderId: 'ou_user',
    senderName: 'User',
    content,
    rawContentType: 'text',
    resources: [],
    mentionedBot: false,
    createTime: 1760000001000,
  } as unknown as NormalizedMessage;
}

function lastMarkdown(channel: FakeLarkChannel): string {
  const content = channel.sent.at(-1)?.content as { markdown?: string } | undefined;
  expect(content?.markdown).toBeTypeOf('string');
  return content?.markdown ?? '';
}

async function waitFor(predicate: () => boolean, timeoutMs = 3000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    if (predicate()) return;
    await new Promise((resolve) => setTimeout(resolve, 20));
  }
  throw new Error('timed out waiting for async work');
}
