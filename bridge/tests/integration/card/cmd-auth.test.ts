import type { CardActionEvent } from '@larksuite/channel';
import { afterEach, describe, expect, it, vi } from 'vitest';

/**
 * 平台路线图 P0-4：卡片上的 cmd 按钮只有 bridge 签过名的才执行；
 * 点击生成的命令消息按真实会话填 chatType，群里的点击不能冒充私聊绕过「仅私聊」的命令。
 */

const calls: Array<{ name: string; args: string; chatType: string }> = [];
vi.mock('../../../src/commands/index.js', async (orig) => {
  const real = await orig<typeof import('../../../src/commands/index.js')>();
  return {
    ...real,
    runCommandHandler: vi.fn(async (name: string, args: string, ctx: { msg: { chatType: string } }) => {
      calls.push({ name, args, chatType: ctx.msg.chatType });
      return true;
    }),
  };
});

const { ActiveRuns } = await import('../../../src/bot/active-runs.js');
const { PendingQueue } = await import('../../../src/bot/pending-queue.js');
const { CallbackAuth } = await import('../../../src/card/callback-auth.js');
const { CallbackNonceStore } = await import('../../../src/card/callback-store.js');
const { COMMAND_SIG_FIELD } = await import('../../../src/card/command-signing.js');
const { handleCardAction } = await import('../../../src/card/dispatcher.js');
const { createDefaultProfileConfig } = await import('../../../src/config/profile-schema.js');
const { SessionStore } = await import('../../../src/session/store.js');
const { WorkspaceStore } = await import('../../../src/workspace/store.js');
const { FakeAgentAdapter } = await import('../../helpers/fake-agent.js');
const { createFakeChannel } = await import('../../helpers/fake-channel.js');
const { createTmpProfile } = await import('../../helpers/tmp-profile.js');

const cleanups: Array<() => Promise<void>> = [];

afterEach(async () => {
  calls.length = 0;
  await Promise.all(cleanups.splice(0).map((c) => c()));
});

async function harness(mode: 'p2p' | 'group' = 'group', withAuth = true) {
  const tmp = await createTmpProfile('cmd-auth-test-');
  const sessions = new SessionStore(`${tmp.profile}/sessions.json`);
  const workspaces = new WorkspaceStore(`${tmp.profile}/workspaces.json`);
  const store = new CallbackNonceStore(`${tmp.profile}/callback-nonces.json`);
  const pending = new PendingQueue(60_000, () => {});
  const cfg = createDefaultProfileConfig({
    agentKind: 'claude',
    accounts: { app: { id: 'app-id', secret: 'secret', tenant: 'feishu' } },
    access: { allowedChats: ['oc_1'] },
  });
  const controls = {
    profile: 'claude',
    profileConfig: cfg,
    botOwnerId: 'ou_operator',
    ownerRefreshState: 'ok',
    async refreshOwner() {},
    async restart() {},
    async exit() {},
    configPath: `${tmp.profile}/config.json`,
    cfg,
    processId: 'proc-1',
  };
  const auth = new CallbackAuth({ keys: [{ version: 1, secret: 'secret-1' }], nonceStore: store });
  cleanups.push(async () => {
    pending.cancelAll();
    await Promise.all([sessions.flush(), workspaces.flush()]);
    await tmp.cleanup();
  });
  const click = (value: Record<string, unknown>) =>
    handleCardAction({
      channel: createFakeChannel() as unknown as Parameters<typeof handleCardAction>[0]['channel'],
      evt: {
        action: { value },
        chatId: 'oc_1',
        messageId: 'om_card',
        operator: { openId: 'ou_operator', name: 'Operator' },
      } as unknown as CardActionEvent,
      sessions,
      workspaces,
      activeRuns: new ActiveRuns(),
      agent: new FakeAgentAdapter(),
      controls: controls as never,
      pending,
      chatModeCache: { resolve: async () => mode } as never,
      ...(withAuth ? { callbackAuth: auth } : {}),
    });
  return { auth, click };
}

describe('card cmd buttons', () => {
  it('runs a bridge-signed command button', async () => {
    const h = await harness();
    const sig = h.auth.signCommand({ cmd: 'resume.use', arg: 'abc' });
    await h.click({ cmd: 'resume.use', arg: 'abc', [COMMAND_SIG_FIELD]: sig });
    expect(calls).toEqual([{ name: 'resume', args: 'use abc', chatType: 'group' }]);
  });

  it('ignores unsigned, tampered and unverifiable command buttons', async () => {
    const h = await harness();
    await h.click({ cmd: 'new' });
    await h.click({ cmd: 'cd', arg: '/' });
    const sig = h.auth.signCommand({ cmd: 'resume.use', arg: 'abc' });
    await h.click({ cmd: 'resume.use', arg: 'other', [COMMAND_SIG_FIELD]: sig });
    await h.click({ cmd: 'ws.use', name: 'x', [COMMAND_SIG_FIELD]: 'bridge_cmd.v1.zzz.yyy' });
    expect(calls).toEqual([]);
    const noAuth = await harness('group', false);
    await noAuth.click({ cmd: 'new', [COMMAND_SIG_FIELD]: sig });
    expect(calls).toEqual([]);
  });

  it('fills chatType from the real chat mode', async () => {
    const h = await harness('p2p');
    await h.click({ cmd: 'help', [COMMAND_SIG_FIELD]: h.auth.signCommand({ cmd: 'help' }) });
    expect(calls).toEqual([{ name: 'help', args: '', chatType: 'p2p' }]);
  });
});
