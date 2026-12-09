import { readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { CallbackAuth } from '../../../src/card/callback-auth';
import { CallbackNonceStore } from '../../../src/card/callback-store';
import { COMMAND_SIG_FIELD } from '../../../src/card/command-signing';
import { createDefaultProfileConfig } from '../../../src/config/profile-schema';
import { SessionStore } from '../../../src/session/store';
import { WorkspaceStore } from '../../../src/workspace/store';
import { FakeAgentAdapter } from '../../helpers/fake-agent';
import { createTmpProfile } from '../../helpers/tmp-profile';

/**
 * 平台路线图 P0-4 复审：startChannel 用 profile 目录里的 callback-key 签卡片按钮，
 * 不用飞书应用密钥（agent 的 lark-cli 配置里有）；发卡片的 send 和 stream 都走签名出口。
 */

const sdkMock = vi.hoisted(() => ({ channel: undefined as any }));
vi.mock('@larksuite/channel', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@larksuite/channel')>();
  return { ...actual, createLarkChannel: vi.fn(() => sdkMock.channel) };
});
const { startChannel } = await import('../../../src/bot/channel.js');

const cleanups: Array<() => Promise<void>> = [];
afterEach(async () => {
  await Promise.all(cleanups.splice(0).map((c) => c()));
});

function fakeSdkChannel() {
  const sent: Array<{ content: any }> = [];
  const streams: Array<{ input: any }> = [];
  return {
    sent,
    streams,
    botIdentity: { openId: 'ou_bot', name: 'Bridge' },
    rawClient: { request: vi.fn(async () => ({ data: { items: [] } })) },
    getAppInfo: vi.fn(async () => ({})),
    listChats: vi.fn(async () => []),
    on() {},
    async connect() {},
    async disconnect() {},
    async getChatMode() { return 'p2p'; },
    getConnectionStatus() { return { state: 'connected', reconnectAttempts: 0 }; },
    async send(_to: string, content: unknown) { sent.push({ content }); return { messageId: 'om_1' }; },
    async stream(_to: string, input: unknown) { streams.push({ input }); return { messageId: 'om_2' }; },
  };
}

describe('startChannel callback key', () => {
  it('signs outgoing card buttons with the profile callback-key, not the app secret', async () => {
    const tmp = await createTmpProfile('cb-key-wiring-');
    const sessions = new SessionStore(join(tmp.profile, 'sessions.json'));
    const workspaces = new WorkspaceStore(join(tmp.profile, 'workspaces.json'));
    cleanups.push(async () => {
      await Promise.all([sessions.flush(), workspaces.flush()]);
      await tmp.cleanup();
    });
    const fake = fakeSdkChannel();
    sdkMock.channel = fake;
    const cfg = createDefaultProfileConfig({
      agentKind: 'claude',
      accounts: { app: { id: 'cli_test', secret: 'app-secret', tenant: 'feishu' } },
    });
    const bridge = await startChannel({
      cfg,
      agent: new FakeAgentAdapter(),
      sessions,
      workspaces,
      controls: {
        profile: 'test', profileConfig: cfg, ownerRefreshState: 'unknown', async refreshOwner() {},
        async restart() {}, async exit() {}, configPath: join(tmp.profile, 'config.json'), cfg, processId: 'p',
      } as never,
      appPaths: {
        secretsFile: join(tmp.profile, 'secrets.enc'),
        keystoreSaltFile: join(tmp.profile, '.keystore.salt'),
        mediaDir: join(tmp.profile, 'media'),
      },
    });
    cleanups.unshift(() => bridge.disconnect());

    const key = (await readFile(join(tmp.profile, 'callback-key'), 'utf8')).trim();
    expect(key).not.toBe('app-secret');
    const store = new CallbackNonceStore(join(tmp.profile, 'x.json'));
    const withKey = new CallbackAuth({ keys: [{ version: 2, secret: key }], nonceStore: store });
    const withAppSecret = new CallbackAuth({ keys: [{ version: 2, secret: 'app-secret' }], nonceStore: store });

    const card = { elements: [{ tag: 'button', value: { cmd: 'new' } }] };
    await bridge.channel.send('oc_1', { card });
    await bridge.channel.stream('oc_1', { card: { initial: card, producer: async () => {} } });
    const sig1 = fake.sent[0]!.content.card.elements[0].value[COMMAND_SIG_FIELD];
    const sig2 = fake.streams[0]!.input.card.initial.elements[0].value[COMMAND_SIG_FIELD];
    for (const sig of [sig1, sig2]) {
      expect(withKey.verifyCommand(sig, { cmd: 'new' })).toBe('ok');
      expect(withAppSecret.verifyCommand(sig, { cmd: 'new' })).toBe('bad-signature');
    }
  });
});
