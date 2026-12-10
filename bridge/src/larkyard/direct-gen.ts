import type { NormalizedMessage } from '@larksuite/channel';
import { log } from '../core/logger';
import type { MediaCache, MediaResolveOptions } from '../media/cache';
import { createTicketRunner, type TicketRunner } from './ticket-fast-path';

/**
 * Larkyard 直出（openspec direct-gen，用户调研 12-10）：被管理员在控制台标记为「直出」的人，在飞书里发
 * 「/图 …」「/视频 …」「/配音 …」这类带指令的生成请求时，不进主会话，交给 `ticket direct`——它判断这个人是不是
 * 直出、提示词原样交给网关、结果回在原消息下面。这里只做本地便宜的判断（像不像指令），谁能直出由 ticketd 定。
 */

// 和 ticketd/direct.py 的 COMMANDS / COLON_ONLY 一致：句首指令 + 冒号或空白。「画」后面必须跟冒号
const COMMANDS = ['/生图', '/图', '生成图片', '生图', '/生视频', '/视频', '生成视频', '生视频',
  '/配音', '/音频', '/音效', '/配乐', '生成音频', '配音'];
const COLON_ONLY = ['画'];

const WHOLE_FENCE = /^```[^\n`]*\n([\s\S]*?)\n?```$/u;

/**
 * 去掉开头的 @；整条消息就是一个代码块时取里面的文字（飞书里粘贴成代码块的消息是 post 的 code_block，
 * SDK 转成文字时包一层 ```<语言>\n…\n```，12-10 真机）。提示词中间的代码块不动。和 ticketd/direct.py 一致。
 */
function stripMention(text: string): string {
  let t = text.replace(/^(?:@\S+\s*)+/u, '').trim();
  const m = WHOLE_FENCE.exec(t);
  if (m && m[1] !== undefined && !m[1].includes('```')) t = m[1].trim();
  return t;
}

/** 正文像不像直出指令（只看句首；后面有没有内容、这个人能不能直出都交给 ticketd）。 */
export function looksLikeDirect(text: string): boolean {
  const t = stripMention(text);
  for (const w of COMMANDS) {
    if (t.startsWith(w)) {
      const next = t.slice(w.length, w.length + 1);
      if (next && /[\s:：]/u.test(next) && t.slice(w.length + 1).trim()) return true;
    }
  }
  for (const w of COLON_ONLY) {
    if (t.startsWith(w) && /^[:：]/u.test(t.slice(w.length)) && t.slice(w.length + 1).trim()) return true;
  }
  return false;
}

/**
 * 直出：像指令就 `ticket direct …`，它接了（退出码 0）就到此为止，回执和结果都由 ticketd 经发件箱发；
 * 没接（1）、起不来、超时都返回 false，消息照常交给主会话。附件先经 MediaCache 下到本机，路径传给 ticketd。
 */
export async function tryDirectGen(input: {
  msg: NormalizedMessage;
  media?: Pick<MediaCache, 'resolve'>;
  bin?: string;
  run?: TicketRunner;
  attachments?: MediaResolveOptions;
}): Promise<boolean> {
  const bin = input.bin ?? process.env.LARKYARD_TICKET_BIN;
  if (!bin) return false;
  const { msg } = input;
  if (!looksLikeDirect(msg.content)) return false;
  const args = ['direct', '--message', msg.messageId, '--chat', msg.chatId, '--sender', msg.senderId ?? '',
    '--text', stripMention(msg.content)];
  if (msg.resources.length && input.media) {
    try {
      const got = await input.media.resolve(msg.resources.map((r) => ({ messageId: msg.messageId, resource: r })),
        input.attachments ?? {});
      for (const a of got) if (a.decision === 'accepted' && a.absPath) args.push('--resource', a.absPath);
    } catch (err) {
      log.warn('intake', 'larkyard-direct-media-failed', { err: String(err) });
    }
  }
  // 图、音频要等网关同步返回（最多 180 秒），留够时间；视频建好任务就返回
  const run = input.run ?? createTicketRunner(bin, 240_000);
  const r = await run(args);
  const taken = !!r && r.code === 0;
  log.info('intake', 'larkyard-direct', { taken, code: r?.code ?? null });
  return taken;
}

