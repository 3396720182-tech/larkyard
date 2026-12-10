import { describe, expect, it } from 'vitest';
import type { NormalizedMessage } from '@larksuite/channel';
import { looksLikeDirect, tryDirectGen } from '../../../src/larkyard/direct-gen';
import type { TicketResult } from '../../../src/larkyard/ticket-fast-path';

function msg(content: string, resources: unknown[] = []): NormalizedMessage {
  return {
    messageId: 'om_1', chatId: 'oc_1', senderId: 'ou_owner', content, resources,
  } as unknown as NormalizedMessage;
}

function runner(code: number | undefined) {
  const calls: string[][] = [];
  const run = async (args: string[]): Promise<TicketResult | undefined> => {
    calls.push(args);
    return code === undefined ? undefined : { code, stdout: '', stderr: '' };
  };
  return { calls, run };
}

describe('looksLikeDirect', () => {
  it('accepts the commands followed by a separator and content', () => {
    for (const t of ['/图 一只猫', '/视频：雨夜', '生图 猫', '生成视频: 雨', '/配音 旁白', '画：一只猫', '@bot /图 猫']) {
      expect(looksLikeDirect(t), t).toBe(true);
    }
  });

  it('sees through a message that is one code block (Feishu post code_block, 12-10 on a real phone)', () => {
    expect(looksLikeDirect('```PLAIN_TEXT\n/图 一只橘猫趴在窗台上，逆光，35mm 胶片质感\n\n```')).toBe(true);
    expect(looksLikeDirect('\n```\n/视频 雨夜\n```\n')).toBe(true);
    expect(looksLikeDirect('```python\nprint(1)\n```')).toBe(false);
  });

  it('accepts the strict natural form (user 12-10) and nothing looser', () => {
    for (const t of ['帮我生成雨夜霓虹街道，一个人撑伞走过的视频', '生成一个雨夜霓虹街道的视频', '帮我生成一张橘猫趴在窗台上的图',
      '帮我生成一段雨声的音频', '帮我做一个产品开箱的视频。']) {
      expect(looksLikeDirect(t), t).toBe(true);
    }
    for (const t of ['帮我生成一份视频脚本', '帮我生成雨夜街道的视频脚本', '帮我生成一个视频的分镜', '帮我生成生图的提示词',
      '怎么生成雨夜街道的视频', '帮我生成雨夜街道的视频？', '帮我看看这个视频', '雨夜街道的视频', '帮我生成的视频', '帮我生成视频']) {
      expect(looksLikeDirect(t), t).toBe(false);
    }
  });

  it('rejects everything else', () => {
    for (const t of ['画一只猫', '/图', '/图   ', '帮我看看这张图', '我想生图 猫', '/视频没空格', '']) {
      expect(looksLikeDirect(t), t).toBe(false);
    }
  });
});

describe('tryDirectGen', () => {
  it('hands a command to ticket direct and stops when taken', async () => {
    const r = runner(0);
    const taken = await tryDirectGen({ msg: msg('/图 一只猫'), bin: '/x/ticket', run: r.run });
    expect(taken).toBe(true);
    expect(r.calls[0]).toEqual(['direct', '--message', 'om_1', '--chat', 'oc_1', '--sender', 'ou_owner',
      '--text', '/图 一只猫']);
  });

  it('passes the unwrapped text when the message is one code block', async () => {
    const r = runner(0);
    await tryDirectGen({ msg: msg('```PLAIN_TEXT\n/图 一只猫\n```'), bin: '/x/ticket', run: r.run });
    expect(r.calls[0]?.at(-1)).toBe('/图 一只猫');
  });

  it('falls back to the session when ticketd refuses, fails to start, or there is no ticket bin', async () => {
    expect(await tryDirectGen({ msg: msg('/图 猫'), bin: '/x/ticket', run: runner(1).run })).toBe(false);
    expect(await tryDirectGen({ msg: msg('/图 猫'), bin: '/x/ticket', run: runner(undefined).run })).toBe(false);
    const saved = process.env.LARKYARD_TICKET_BIN;
    delete process.env.LARKYARD_TICKET_BIN;
    try {
      expect(await tryDirectGen({ msg: msg('/图 猫'), run: runner(0).run })).toBe(false);
    } finally {
      if (saved !== undefined) process.env.LARKYARD_TICKET_BIN = saved;
    }
  });

  it('does not call ticketd for ordinary messages', async () => {
    const r = runner(0);
    expect(await tryDirectGen({ msg: msg('帮我看看这张图'), bin: '/x/ticket', run: r.run })).toBe(false);
    expect(r.calls).toHaveLength(0);
  });

  it('passes accepted attachments as local paths', async () => {
    const r = runner(0);
    const media = {
      resolve: async () => [
        { decision: 'accepted', absPath: '/m/a.png' },
        { decision: 'rejected', absPath: '/m/b.exe' },
      ],
    } as never;
    await tryDirectGen({ msg: msg('/视频 雨夜', [{ type: 'image', fileKey: 'k' }]), media, bin: '/x/ticket', run: r.run });
    expect(r.calls[0]?.slice(-2)).toEqual(['--resource', '/m/a.png']);
    expect(r.calls[0]).not.toContain('/m/b.exe');
  });
});
