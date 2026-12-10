import { chmod, mkdtemp, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { describe, expect, it } from 'vitest';
import { CALLBACK_KEY_VERSION, loadOrCreateCallbackKey } from '../../../src/card/callback-key';
import { CallbackAuth } from '../../../src/card/callback-auth';
import { CallbackNonceStore } from '../../../src/card/callback-store';
import { COMMAND_SIG_FIELD, signCardCommands, withSignedCommandCards } from '../../../src/card/command-signing';

/**
 * 平台路线图 P0-4：bridge 自己发的卡片上的 cmd 按钮都带签名，点击时验签；
 * agent 用 lark-cli 发的卡片里伪造的 cmd 按钮没有签名，不执行。
 */

function auth(now = 1000, secret = 'secret-1'): CallbackAuth {
  return new CallbackAuth({
    keys: [{ version: 1, secret }],
    nonceStore: new CallbackNonceStore('/nonexistent/callback-nonces.json'),
    now: () => now,
  });
}

describe('CallbackAuth command signatures', () => {
  it('verifies the exact command it signed, repeatedly', () => {
    const a = auth();
    const sig = a.signCommand({ cmd: 'resume.use', arg: 'abc' });
    expect(a.verifyCommand(sig, { cmd: 'resume.use', arg: 'abc' })).toBe('ok');
    // 卡片按钮可以点多次（帮助卡上的「新会话」），不消耗 nonce
    expect(a.verifyCommand(sig, { cmd: 'resume.use', arg: 'abc' })).toBe('ok');
  });

  it('rejects a signature moved to another command or argument', () => {
    const a = auth();
    const sig = a.signCommand({ cmd: 'ws.use', name: 'proj-a' });
    expect(a.verifyCommand(sig, { cmd: 'ws.use', name: 'proj-b' })).toBe('context-mismatch');
    expect(a.verifyCommand(sig, { cmd: 'ws.remove', name: 'proj-a' })).toBe('context-mismatch');
    expect(a.verifyCommand(sig, { cmd: 'ws.use', name: 'proj-a', arg: 'x' })).toBe('context-mismatch');
  });

  it('rejects forged, foreign-key, run-callback and expired tokens', () => {
    const a = auth();
    expect(a.verifyCommand('', { cmd: 'new' })).toBe('malformed');
    expect(a.verifyCommand('bridge_cmd.v1.e30.xxx', { cmd: 'new' })).toBe('malformed');
    expect(auth(1000, 'other').verifyCommand(a.signCommand({ cmd: 'new' }), { cmd: 'new' })).toBe('bad-signature');
    const runToken = a.sign({
      runId: 'r', scope: 'oc_1', chatId: 'oc_1', operatorOpenId: 'ou_owner', action: 'new', policyFingerprint: '', ttlMs: 60_000,
    });
    expect(a.verifyCommand(runToken, { cmd: 'new' })).toBe('malformed');
    const old = auth(0).signCommand({ cmd: 'new' });
    expect(auth(0 + 31 * 24 * 3600 * 1000).verifyCommand(old, { cmd: 'new' })).toBe('expired');
  });
});

describe('signCardCommands', () => {
  it('signs every cmd value in the card without touching the input', () => {
    const a = auth();
    const card = {
      body: {
        elements: [
          { tag: 'button', value: { cmd: 'ws.use', name: 'p' } },
          { tag: 'form', elements: [{ tag: 'button', behaviors: [{ type: 'callback', value: { cmd: 'config.submit' } }] }] },
          { tag: 'button', behaviors: [{ type: 'callback', value: { cmd: 'stop', __bridge_cb: true, bridge_token: 't' } }] },
          { tag: 'button', value: { choice: 'a' } },
        ],
      },
    };
    const before = JSON.stringify(card);
    const out = signCardCommands(card, a) as typeof card;
    expect(JSON.stringify(card)).toBe(before);
    const els = out.body.elements as Array<Record<string, any>>;
    expect(a.verifyCommand(els[0]!.value[COMMAND_SIG_FIELD], { cmd: 'ws.use', name: 'p' })).toBe('ok');
    const submit = els[1]!.elements[0].behaviors[0].value;
    expect(a.verifyCommand(submit[COMMAND_SIG_FIELD], { cmd: 'config.submit' })).toBe('ok');
    // 已经带运行回调令牌的（终止按钮）不再加
    expect(els[2]!.behaviors[0].value[COMMAND_SIG_FIELD]).toBeUndefined();
    expect(els[3]!.value[COMMAND_SIG_FIELD]).toBeUndefined();
  });
});

describe('withSignedCommandCards', () => {
  it('signs cards on every outgoing card path and passes the rest through', async () => {
    const a = auth();
    const calls: Array<[string, unknown[]]> = [];
    const base = {
      botIdentity: { openId: 'ou_bot' },
      async send(...args: unknown[]) { calls.push(['send', args]); return { messageId: 'om_1' }; },
      async createCard(...args: unknown[]) { calls.push(['createCard', args]); return { cardId: 'c1' }; },
      async updateCard(...args: unknown[]) { calls.push(['updateCard', args]); },
      async updateCardById(...args: unknown[]) { calls.push(['updateCardById', args]); },
    };
    const ch = withSignedCommandCards(base, a);
    const card = { elements: [{ tag: 'button', value: { cmd: 'new' } }] };
    await ch.send('oc_1', { card }, { replyTo: 'om_0' });
    await ch.send('oc_1', { markdown: 'hi' });
    await ch.createCard(card);
    await ch.updateCard('om_1', card);
    await ch.updateCardById('c1', card, 2);
    expect(ch.botIdentity.openId).toBe('ou_bot');
    const signed = (c: unknown) =>
      a.verifyCommand((c as typeof card).elements[0]!.value[COMMAND_SIG_FIELD as 'cmd'], { cmd: 'new' });
    expect(signed((calls[0]![1][1] as { card: unknown }).card)).toBe('ok');
    expect(calls[0]![1][2]).toEqual({ replyTo: 'om_0' });
    expect(calls[1]![1][1]).toEqual({ markdown: 'hi' });
    expect(signed(calls[2]![1][0])).toBe('ok');
    expect(signed(calls[3]![1][1])).toBe('ok');
    expect(signed(calls[4]![1][1])).toBe('ok');
    expect(calls[4]![1][2]).toBe(2);
  });
});

describe('withSignedCommandCards stream', () => {
  // 审核发现：/doctor 卡片走 stream，原来 stream 不经过签名出口，卡上的终止按钮点了没反应
  it('signs the initial card and every streamed update', async () => {
    const a = auth();
    const seen: unknown[] = [];
    let current: object = {};
    const base = {
      async stream(_to: string, input: { card: { initial: object; producer: (c: any) => Promise<void> } }) {
        seen.push(input.card.initial);
        current = input.card.initial;
        await input.card.producer({
          messageId: 'om_s',
          get current() { return current; },
          async update(next: object | ((c: object) => object)) {
            current = typeof next === 'function' ? next(current) : next;
            seen.push(current);
          },
        });
        return { messageId: 'om_s' };
      },
    };
    const ch = withSignedCommandCards(base, a);
    const card = (cmd: string) => ({ elements: [{ tag: 'button', value: { cmd } }] });
    let ctrlId = '';
    await ch.stream('oc_1', {
      card: {
        initial: card('stop'),
        producer: async (ctrl: any) => {
          ctrlId = ctrl.messageId;
          await ctrl.update(card('new'));
          await ctrl.update(() => card('status'));
        },
      },
    });
    expect(ctrlId).toBe('om_s');
    const check = (c: unknown, cmd: string) =>
      a.verifyCommand((c as any).elements[0].value[COMMAND_SIG_FIELD], { cmd });
    expect(check(seen[0], 'stop')).toBe('ok');
    expect(check(seen[1], 'new')).toBe('ok');
    expect(check(seen[2], 'status')).toBe('ok');
  });

  it('leaves a run-token stop button alone inside a streamed card', async () => {
    const a = auth();
    const seen: unknown[] = [];
    const base = {
      async stream(_to: string, input: { card: { initial: object; producer: (c: any) => Promise<void> } }) {
        seen.push(input.card.initial);
        await input.card.producer({ messageId: 'om_s', current: {}, async update(next: object) { seen.push(next); } });
        return { messageId: 'om_s' };
      },
    };
    const stop = { tag: 'button', behaviors: [{ type: 'callback', value: { cmd: 'stop', __bridge_cb: true, bridge_token: 't' } }] };
    const ch = withSignedCommandCards(base, a);
    await ch.stream('oc_1', { card: { initial: { elements: [stop] }, producer: async (ctrl: any) => ctrl.update({ elements: [stop] }) } });
    for (const c of seen) {
      const v = (c as any).elements[0].behaviors[0].value;
      expect(v[COMMAND_SIG_FIELD]).toBeUndefined();
      expect(v.bridge_token).toBe('t');
    }
  });

  it('signs cards sent through reply', async () => {
    const a = auth();
    const calls: unknown[][] = [];
    const ch = withSignedCommandCards({ async reply(...args: unknown[]) { calls.push(args); return {}; } }, a);
    await ch.reply({ chatId: 'oc_1', messageId: 'om_0' }, { card: { elements: [{ tag: 'button', value: { cmd: 'new' } }] } });
    const sent = (calls[0]![1] as any).card;
    expect(a.verifyCommand(sent.elements[0].value[COMMAND_SIG_FIELD], { cmd: 'new' })).toBe('ok');
  });
});

describe('loadOrCreateCallbackKey', () => {
  // 审核发现：签名密钥原来是飞书应用密钥，agent 的 lark-cli 配置里就有，等于能伪造签名
  it('creates a private random key once and reuses it', async () => {
    const dir = await mkdtemp(join(tmpdir(), 'cb-key-'));
    try {
      const path = join(dir, 'callback-key');
      const k1 = await loadOrCreateCallbackKey(path);
      expect(k1).toMatch(/^[A-Za-z0-9_-]{43}$/);
      expect((await stat(path)).mode & 0o777).toBe(0o600);
      expect(await loadOrCreateCallbackKey(path)).toBe(k1);
      expect(await loadOrCreateCallbackKey(join(dir, 'other'))).not.toBe(k1);
      await chmod(path, 0o644);
      expect(await loadOrCreateCallbackKey(path)).toBe(k1);
      if (process.platform !== 'win32') expect((await stat(path)).mode & 0o777).toBe(0o600);
      await writeFile(path, 'short');
      const k2 = await loadOrCreateCallbackKey(path);
      expect(k2).not.toBe('short');
      expect((await readFile(path, 'utf8')).trim()).toBe(k2);
      expect(CALLBACK_KEY_VERSION).toBeGreaterThan(1);
    } finally {
      await rm(dir, { recursive: true, force: true });
    }
  });
});
