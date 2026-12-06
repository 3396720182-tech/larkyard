import type { CallbackAuth, CommandSigFields } from './callback-auth';

/**
 * 平台路线图 P0-4：卡片上的 `cmd` 按钮以前没签名也执行。agent 用 lark-cli
 * 发的卡片可以放任意 `{cmd: 'cd', arg: '/'}` 按钮，主人一点就以主人身份执行。
 * 现在 bridge 自己发出的每张卡片在出口处给 `cmd` 按钮加签名（这个字段），
 * dispatcher 只执行验签通过的；agent 拿不到签名密钥（飞书应用密钥）。
 */
export const COMMAND_SIG_FIELD = 'bridge_cmd_sig';

/** The fields a command button signature covers, read off a button value. */
export function commandSigFields(value: Record<string, unknown>): CommandSigFields {
  return {
    cmd: typeof value.cmd === 'string' ? value.cmd : '',
    ...(typeof value.arg === 'string' ? { arg: value.arg } : {}),
    ...(typeof value.name === 'string' ? { name: value.name } : {}),
  };
}

/**
 * Return a copy of `card` where every object carrying a string `cmd` has a
 * command signature. Values that already carry a run-callback token (the
 * run card's stop button) are left as they are: they are verified against
 * the run instead. The input is not modified.
 */
export function signCardCommands(card: unknown, auth: CallbackAuth): unknown {
  if (Array.isArray(card)) return card.map((item) => signCardCommands(item, auth));
  if (!card || typeof card !== 'object') return card;
  const obj = card as Record<string, unknown>;
  const out: Record<string, unknown> = {};
  for (const [k, v] of Object.entries(obj)) out[k] = signCardCommands(v, auth);
  if (typeof obj.cmd === 'string' && obj.cmd && !('bridge_token' in obj) && !('__bridge_cb' in obj)) {
    out[COMMAND_SIG_FIELD] = auth.signCommand(commandSigFields(obj));
  }
  return out;
}

type AnyFn = (...args: any[]) => unknown;

/**
 * Wrap the bridge's channel so every card it sends or updates gets its
 * command buttons signed — commands, run cards, meeting cards and anything
 * added later go through the same exit (`send` with a `card`, `createCard`,
 * `updateCard`, `updateCardById`; whichever the object has). Everything else
 * passes through to the original object (getters and methods keep their own
 * `this`).
 */
export function withSignedCommandCards<T extends object>(channel: T, auth: CallbackAuth): T {
  const target = channel as unknown as Record<string, AnyFn | undefined>;
  const sign = (card: unknown) => signCardCommands(card, auth);
  const call = (name: string, args: unknown[]) => (target[name] as AnyFn).apply(channel, args);
  const overrides: Record<string, AnyFn> = {
    send: (to: unknown, content: unknown, ...rest: unknown[]) => {
      const c = content as { card?: unknown } | undefined;
      const next = c && typeof c === 'object' && 'card' in c ? { ...c, card: sign(c.card) } : content;
      return call('send', [to, next, ...rest]);
    },
    createCard: (card: unknown, ...rest: unknown[]) => call('createCard', [sign(card), ...rest]),
    updateCard: (messageId: unknown, card: unknown, ...rest: unknown[]) =>
      call('updateCard', [messageId, sign(card), ...rest]),
    updateCardById: (cardId: unknown, card: unknown, ...rest: unknown[]) =>
      call('updateCardById', [cardId, sign(card), ...rest]),
  };
  return new Proxy(channel, {
    get(obj, prop) {
      if (typeof prop === 'string' && prop in overrides && typeof target[prop] === 'function') {
        return overrides[prop];
      }
      const v = Reflect.get(obj, prop, obj);
      return typeof v === 'function' ? v.bind(obj) : v;
    },
  });
}
