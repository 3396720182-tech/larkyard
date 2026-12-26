import { spawn } from 'node:child_process';
import type { LarkChannel, NormalizedMessage } from '@larksuite/channel';
import { quotedMessageId } from '../bot/quote';
import { log } from '../core/logger';

export type Intent = 'stop' | 'hold' | 'continue' | 'approve' | 'restart' | 'followup';

const CONTROL_WORDS: Record<Exclude<Intent, 'followup'>, readonly string[]> = {
  stop: ['停', '停止', '不做了', '别做了'],
  hold: ['先别动', '暂停', '等我确认'],
  continue: ['继续', '可以了', '恢复', '接着做'],
  approve: ['执行', '批准', '可以执行'],
  restart: ['换新会话重来', '会话坏了重开'],
};

/** Strip a leading @mention and surrounding whitespace / punctuation. */
function normalize(text: string): string {
  return text
    .trim()
    .replace(/^@\S+\s*/, '')
    .replace(/[\s。！!？?，,、.~～]+$/u, '')
    .trim();
}

/**
 * A message is a control command only when it is exactly one of the control
 * words; anything longer is a follow-up the worker should read.
 */
export function classifyIntent(text: string): Intent {
  const t = normalize(text);
  for (const [intent, words] of Object.entries(CONTROL_WORDS)) {
    if (words.includes(t)) return intent as Intent;
  }
  return 'followup';
}

/** "停 T0005" / "先别动t0012": a control word followed by a ticket id, and nothing else. */
export function explicitControl(text: string): { intent: Exclude<Intent, 'followup'>; ticket: string } | undefined {
  const m = /^(.+?)\s*[Tt](\d{4,})$/u.exec(normalize(text));
  if (!m) return undefined;
  const intent = classifyIntent(m[1]!);
  if (intent === 'followup') return undefined;
  return { intent, ticket: `T${m[2]}` };
}

/** Whole-message phrases answered with a card by ticketd (T0139): the board of my tickets, the hello card. */
const ASK_WORDS: Record<'board' | 'board-all' | 'hello', readonly string[]> = {
  board: ['我手上的单', '我的单', '手上的单', '我手上有哪些单', '我手上有什么单'],
  'board-all': ['我所有的单', '所有的单', '全部的单'],
  hello: ['你能做什么', '你会做什么', '你可以做什么', '怎么用', '帮助', '能做什么'],
};

export function askFor(text: string): 'board' | 'board-all' | 'hello' | undefined {
  const t = normalize(text);
  for (const [k, words] of Object.entries(ASK_WORDS)) {
    if (words.includes(t)) return k as 'board' | 'board-all' | 'hello';
  }
  return undefined;
}

/**
 * "授权 ~/x 目录" / "放开本机网络" / "放开 socket …": the user is granting the
 * worker something, which only the bridge session can do (`ticket grant`, with
 * the path checks that live in the workspace rules). Forwarding these to the
 * worker makes it report missing permissions a second time (T0134).
 */
export function isGrantRequest(text: string): boolean {
  return /^(授权|放开)/u.test(normalize(text));
}

/** Exit code and output of one `ticket` CLI call. */
export interface TicketResult {
  code: number;
  stdout: string;
  stderr: string;
}

/** Runs the `ticket` CLI; resolves undefined when it could not be run at all. */
export type TicketRunner = (args: string[]) => Promise<TicketResult | undefined>;

export interface FastPathMessage {
  messageId: string;
  content: string;
  /** The message this one reply-quotes, if any. */
  quotedId?: string;
  hasResources: boolean;
  /** Group chats list only the tickets sent from this chat on the board card. */
  groupChatId?: string;
}

export interface FastPathOutcome {
  ticket: string;
  action: string;
  /** What to reply to the user: the CLI's own output, as the bridge session would relay it. */
  reply: string;
}

/**
 * Route a message that unambiguously belongs to a ticket straight to ticketd,
 * without starting the bridge session. Returns undefined to leave the message
 * to the bridge session (anything not clearly a ticket message).
 */
export async function routeTicketMessage(
  msg: FastPathMessage,
  run: TicketRunner,
): Promise<FastPathOutcome | undefined> {
  if (msg.hasResources) return undefined;
  const ask = msg.quotedId ? undefined : askFor(msg.content);
  if (ask) {
    const args =
      ask === 'hello'
        ? ['hello', '--message', msg.messageId]
        : ['board', '--message', msg.messageId, ...(ask === 'board-all' ? ['--all'] : []),
           ...(msg.groupChatId ? ['--chat', msg.groupChatId] : [])];
    const done = await run(args);
    // ticketd sends the card itself (it answers this message); a refusal goes back to the session.
    if (!done || done.code !== 0) return undefined;
    return { ticket: '', action: args[0]!, reply: done.stdout.trim() };
  }
  const explicit = explicitControl(msg.content);
  if (explicit) {
    const done = await run([CONTROL_COMMAND[explicit.intent], explicit.ticket]);
    if (!done) return undefined;
    // Without a quote there is no context to read a refused 继续 / 执行 as an answer: let the session decide.
    if ((explicit.intent === 'continue' || explicit.intent === 'approve') && done.code !== 0) return undefined;
    return outcome(explicit.ticket, CONTROL_COMMAND[explicit.intent], done);
  }
  // Grant requests always go to the bridge session, even for a ticket reply.
  if (!msg.quotedId || isGrantRequest(msg.content)) return undefined;
  const intent = classifyIntent(msg.content);
  if (intent === 'followup') {
    const result = await run(['reply', '--quote', msg.quotedId, '--message', msg.messageId, `--text=${msg.content}`]);
    if (!result) return undefined;
    const { code, stdout, stderr } = result;
    if (code === 1 && !stdout && !stderr) return undefined;
    // After rollback, current/bin/ticket may be older than the running bridge.
    // Only argparse rejecting the subcommand proves that no write was attempted.
    const unsupported = code === 2 && !stdout &&
      /^ticket: error: argument cmd: invalid choice: 'reply'(?: |$)/m.test(stderr);
    if (!unsupported) {
      const [ticket = '', ...lines] = stdout.split('\n');
      return outcome(ticket.trim(), 'send', { code, stdout: lines.join('\n'), stderr });
    }
  }
  const found = await run(['lookup', '--message', msg.quotedId]);
  if (!found || found.code !== 0) return undefined;
  const ticket = found.stdout.trim();
  if (intent !== 'followup') {
    const cmd = CONTROL_COMMAND[intent];
    const done = await run([cmd, ticket]);
    if (!done) return undefined;
    // 继续 / 执行 only make sense in one state; otherwise they are plain answers to the worker.
    const fallsBack = (intent === 'continue' || intent === 'approve') && done.code !== 0;
    if (!fallsBack) return outcome(ticket, cmd, done);
  }
  const sent = await run(['send', ticket, '--message', msg.messageId, '--text', msg.content]);
  if (!sent) return undefined;
  return outcome(ticket, 'send', sent);
}

const CONTROL_COMMAND: Record<Exclude<Intent, 'followup'>, string> = {
  stop: 'stop',
  hold: 'hold',
  continue: 'release',
  approve: 'approve',
  restart: 'restart',
};

function outcome(ticket: string, action: string, r: TicketResult): FastPathOutcome {
  // A refused command explains itself on stderr ("错误：…"): relay that, as the bridge session would.
  const reply = (r.code === 0 ? r.stdout : r.stderr || r.stdout).trim();
  return { ticket, action, reply };
}

/**
 * Default runner: spawn the `ticket` CLI. Resolves undefined when it cannot be
 * started. A killed follow-up may already have been written, so report the
 * interruption instead of handing it to the session again.
 */
export function createTicketRunner(bin: string, timeoutMs = 15_000): TicketRunner {
  return (args) =>
    new Promise((resolve) => {
      let stdout = '';
      let stderr = '';
      let settled = false;
      const done = (r: TicketResult | undefined) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        resolve(r);
      };
      const child = spawn(bin, args, { stdio: ['ignore', 'pipe', 'pipe'] });
      const interrupted = () => done(args[0] === 'reply' || args[0] === 'send'
        ? { code: -1, stdout, stderr: '未能确认追问是否已转交，请查看工单状态。' }
        : undefined);
      const timer = setTimeout(() => {
        child.kill('SIGKILL');
        interrupted();
      }, timeoutMs);
      child.stdout.setEncoding('utf8').on('data', (d: string) => (stdout += d));
      child.stderr.setEncoding('utf8').on('data', (d: string) => (stderr += d));
      child.on('error', () => done(undefined));
      child.on('close', (code) => code === null ? interrupted() : done({ code, stdout, stderr }));
    });
}

/**
 * Larkyard: handle a message that unambiguously belongs to a ticket without
 * starting the bridge session. Enabled only when LARKYARD_TICKET_BIN names the
 * `ticket` CLI (Larkyard sets it on the bridge service it manages; unlike the
 * meeting-minutes button there is no PATH fallback, so an unmanaged bridge
 * behaves exactly like upstream). Returns false to let the session handle it.
 */
export async function tryTicketFastPath(input: {
  channel: LarkChannel;
  msg: NormalizedMessage;
  chatMode: string;
  bin?: string;
  run?: TicketRunner;
}): Promise<boolean> {
  const bin = input.bin ?? process.env.LARKYARD_TICKET_BIN;
  if (!bin) return false;
  const { msg } = input;
  const out = await routeTicketMessage(
    {
      messageId: msg.messageId,
      content: msg.content.replace(/^(@\S+\s*)+/u, '').trim(),
      quotedId: quotedMessageId(msg),
      hasResources: msg.resources.length > 0,
      groupChatId: input.chatMode === 'p2p' ? undefined : msg.chatId,
    },
    input.run ?? createTicketRunner(bin),
  );
  if (!out) return false;
  log.info('intake', 'larkyard-fast-path', { msgId: msg.messageId, ticket: out.ticket, action: out.action });
  if (!out.reply) return true; // the card is on its way from ticketd: nothing else to say
  try {
    await input.channel.send(
      msg.chatId,
      { text: out.reply },
      { replyTo: msg.messageId, ...(input.chatMode === 'topic' && msg.threadId ? { replyInThread: true } : {}) },
    );
  } catch (err) {
    // The ticket command already ran: never fall back to the session, it would do it twice.
    log.warn('intake', 'larkyard-fast-path-reply-failed', { msgId: msg.messageId, err: String(err) });
  }
  return true;
}

/** The hello card's example buttons carry only this command and an example key (T0139). */
export const SAY_COMMAND = 'larkyard.say';
const SAY_DEDUP_MS = 10_000;
const recentSays = new Map<string, number>();

/**
 * A click on an example button of the hello card: look up the sentence by key
 * (`ticket example <key>`; unknown keys are ignored, so a forged button can
 * only send one of the fixed sentences), post "你点了：…" under the card, and
 * hand that sentence to the bridge session as if the clicker had typed it. The
 * session dispatches as usual; the new ticket binds to the "你点了" message, so
 * clicking twice never collides on one message id. Returns the queued message,
 * or undefined when nothing was done.
 */
export async function sayExample(input: {
  channel: LarkChannel;
  key: string;
  cardMessageId: string;
  chatId: string;
  chatType: 'p2p' | 'group';
  threadId?: string;
  senderId: string;
  senderName?: string;
  push: (msg: NormalizedMessage) => void;
  bin?: string;
  run?: TicketRunner;
  now?: () => number;
}): Promise<NormalizedMessage | undefined> {
  const bin = input.bin ?? process.env.LARKYARD_TICKET_BIN;
  if (!input.run && !bin) return undefined;
  if (!/^[a-z0-9-]{1,32}$/.test(input.key)) return undefined;
  const now = (input.now ?? Date.now)();
  const dedupKey = `${input.cardMessageId}|${input.key}|${input.senderId}`;
  const last = recentSays.get(dedupKey);
  if (last !== undefined && now - last < SAY_DEDUP_MS) return undefined;
  recentSays.set(dedupKey, now);
  for (const [k, at] of recentSays) if (now - at >= SAY_DEDUP_MS) recentSays.delete(k);
  const found = await (input.run ?? createTicketRunner(bin!))(['example', input.key]);
  const say = found && found.code === 0 ? found.stdout.trim() : '';
  if (!say) {
    log.info('cardAction', 'larkyard-say-unknown', { key: input.key });
    return undefined;
  }
  let messageId: string;
  try {
    ({ messageId } = await input.channel.send(
      input.chatId,
      { text: `你点了：${say}` },
      { replyTo: input.cardMessageId, ...(input.threadId ? { replyInThread: true } : {}) },
    ));
  } catch (err) {
    log.warn('cardAction', 'larkyard-say-send-failed', { key: input.key, err: String(err) });
    return undefined;
  }
  const msg: NormalizedMessage = {
    messageId,
    chatId: input.chatId,
    chatType: input.chatType,
    threadId: input.threadId,
    senderId: input.senderId,
    senderName: input.senderName,
    content: say,
    rawContentType: 'text',
    resources: [],
    mentions: [],
    mentionAll: false,
    mentionedBot: true,
    createTime: now,
  };
  input.push(msg);
  log.info('cardAction', 'larkyard-say', { key: input.key, msgId: messageId });
  return msg;
}
