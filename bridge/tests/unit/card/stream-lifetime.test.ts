import { describe, expect, it } from 'vitest';
import {
  ROLLOVER_MS,
  STREAMING_OFF_MS,
  StreamSession,
  type StreamCardSender,
} from '../../../src/card/stream-lifetime';

/** 记录每次飞书调用的假发送端，时间由测试推进。 */
class FakeSender implements StreamCardSender {
  cards: { card: Record<string, unknown> }[] = [];
  sent: { cardId: string }[] = [];
  updates: { cardId: string; card: Record<string, unknown>; sequence: number }[] = [];
  failOn = new Set<string>();

  async createCard(card: object): Promise<{ cardId: string }> {
    if (this.failOn.has('create')) throw new Error('create failed');
    const cardId = 'card_' + (this.cards.length + 1);
    this.cards.push({ card: card as Record<string, unknown> });
    return { cardId };
  }

  async send(to: string, content: { cardId: string }): Promise<{ messageId: string }> {
    if (this.failOn.has('send')) throw new Error('send failed');
    this.sent.push(content);
    return { messageId: 'om_' + content.cardId };
  }

  async updateCardById(cardId: string, card: object, sequence: number): Promise<void> {
    if (this.failOn.has('update:' + cardId)) throw new Error('update failed');
    this.updates.push({ cardId, card: card as Record<string, unknown>, sequence });
  }
}

function streamingOf(card: Record<string, unknown>): boolean {
  return (card.config as { streaming_mode: boolean }).streaming_mode;
}

function contentOf(card: Record<string, unknown>): string {
  const elements = (card.body as { elements: { content: string }[] }).elements;
  const first = at(elements, 0);
  return first.content;
}

function at<T>(xs: readonly T[], i: number): T {
  const v = xs[i];
  if (v === undefined) throw new Error('下标越界 ' + i);
  return v;
}

function session(sender: FakeSender, now: () => number): StreamSession {
  return new StreamSession(sender, 'oc_1', { replyTo: 'om_user' }, { now });
}

describe('markdown 回复卡片的寿命', () => {
  it('只渲染最新快照，末帧正文和关闭流式合并写一次', async () => {
    const sender = new FakeSender();
    const s = session(sender, () => 0);
    await s.update('首帧');
    s.schedule(() => { throw new Error('过期快照不应渲染'); });
    s.schedule(() => '完整正文');
    expect(await s.finish()).toBe(true);
    expect(sender.updates).toHaveLength(1);
    const { card } = at(sender.updates, 0);
    expect(contentOf(card)).toBe('完整正文');
    expect(streamingOf(card)).toBe(false);
  });

  it('短回复一直开着流式，最后一帧关掉', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('第一句');
    t += 60 * 1000;
    await s.update('第一句\n第二句');
    await s.finish();

    expect(sender.cards).toHaveLength(1);
    const opened = at(sender.cards, 0);
    expect(streamingOf(opened.card)).toBe(true);
    const last = at(sender.updates, sender.updates.length - 1);
    expect(streamingOf(last.card)).toBe(false);
    expect(contentOf(last.card)).toBe('第一句\n第二句');
  });

  it('满 9 分钟关掉流式，但还不换卡', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('开始');
    t = STREAMING_OFF_MS;
    await s.update('满 9 分钟');

    expect(sender.cards).toHaveLength(1);
    expect(sender.updates).toHaveLength(1);
    const only = at(sender.updates, 0);
    expect(streamingOf(only.card)).toBe(false);
    expect(contentOf(only.card)).toBe('满 9 分钟');
  });

  it('满 9.5 分钟换新卡，旧卡定格为全部内容，新卡从全部内容重新开始', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('开始');
    t = ROLLOVER_MS;
    await s.update('全部内容');

    const first = at(sender.cards, 0);
    const second = at(sender.cards, 1);
    expect(contentOf(first.card)).toBe('开始');
    expect(contentOf(second.card)).toBe('全部内容');
    // 旧卡先以普通更新定格，不截断
    const frozen = at(sender.updates, 0);
    expect([frozen.cardId, streamingOf(frozen.card), contentOf(frozen.card)]).toEqual([
      'card_1', false, '全部内容',
    ]);
    const next = at(sender.cards, 1);
    expect(streamingOf(next.card)).toBe(true);
    expect(s.messageIds()).toEqual(['om_card_1', 'om_card_2']);
    expect(s.messageId).toBe('om_card_2');
  });

  it('已关流式的旧卡在换卡前也要补齐最后半分钟的进度', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('开始');
    t = 540_000;
    await s.update('关流式');
    t = 570_000;
    await s.update('完整进度');
    expect(contentOf(sender.updates.at(-1)!.card)).toBe('完整进度');
    expect(contentOf(at(sender.cards, 1).card)).toBe('完整进度');
  });

  it('旧卡已拒绝更新时仍能用新卡继续回复', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('开始');
    t = 610_000;
    sender.failOn.add('update:card_1');
    await s.update('继续');
    expect(s.messageIds()).toEqual(['om_card_1', 'om_card_2']);
    expect(contentOf(at(sender.cards, 1).card)).toBe('继续');
  });

  it('末帧首次跨过换卡阈值，新增答案只写入新卡', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('已展示进度');
    t = ROLLOVER_MS;
    expect(await s.finish('已展示进度 + 最终答案')).toBe(true);
    expect(contentOf(at(sender.updates, 0).card)).toBe('已展示进度');
    expect(contentOf(at(sender.cards, 1).card)).toBe('已展示进度 + 最终答案');
    expect(streamingOf(at(sender.cards, 1).card)).toBe(false);
  });

  it('末帧换卡失败时旧卡没有新增答案，交给普通消息补发', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('进度');
    t = ROLLOVER_MS;
    sender.failOn.add('send');
    expect(await s.finish('进度 + 答案')).toBe(false);
    expect(contentOf(at(sender.updates, 0).card)).toBe('进度');
    expect(s.messageIds()).toEqual(['om_card_1']);
  });

  it('长时间内容相同时也按卡龄换卡', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('等待工具');
    t = 570_000;
    s.schedule(() => '等待工具');
    await s.finish();
    expect(s.messageIds()).toEqual(['om_card_1', 'om_card_2']);
  });

  it('换卡失败不中断，下一次更新再试', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('开始');
    t = ROLLOVER_MS;
    sender.failOn.add('create');
    await s.update('第一次换卡');
    // 旧卡继续更新，内容不丢
    expect(sender.cards).toHaveLength(1);
    const kept = at(sender.updates, sender.updates.length - 1);
    expect(contentOf(kept.card)).toBe('第一次换卡');
    expect(streamingOf(kept.card)).toBe(false);

    sender.failOn.delete('create');
    await s.update('第二次成功');
    expect(sender.cards).toHaveLength(2);
    const fresh = at(sender.cards, 1);
    expect(contentOf(fresh.card)).toBe('第二次成功');
    expect(s.messageId).toBe('om_card_2');
  });

  it('第一帧建卡失败会抛出，之后的更新失败不抛', async () => {
    const sender = new FakeSender();
    sender.failOn.add('create');
    const s = session(sender, () => 0);
    await expect(s.update('开始')).rejects.toThrow('create failed');

    sender.failOn.delete('create');
    await s.update('开始');
    sender.failOn.add('update:card_1');
    await expect(s.update('写失败')).resolves.toBeUndefined();
  });

  it('换卡后的新卡满 9 分钟同样关掉流式', async () => {
    let t = 0;
    const sender = new FakeSender();
    const s = session(sender, () => t);
    await s.update('开始');
    t = ROLLOVER_MS;
    await s.update('换卡');
    t = ROLLOVER_MS + STREAMING_OFF_MS;
    await s.update('新卡也老了');

    const last = sender.updates.at(-1)!;
    expect(last.cardId).toBe('card_2');
    expect(streamingOf(last.card)).toBe(false);
    expect(contentOf(last.card)).toBe('新卡也老了');
  });
});
