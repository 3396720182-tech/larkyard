import { log } from '../core/logger';
import { freezeProgress } from './text-renderer';

/**
 * 飞书流式卡片约 10 分钟后可能静默丢弃写入。Markdown 模式通过 CardKit
 * 直接维护实体卡，在更新时检查卡龄，避免发版重装 SDK 后丢失换卡逻辑。
 */

/** 满这么久关掉流式：留 1 分钟余量，避免踩上 10 分钟整。 */
export const STREAMING_OFF_MS = 9 * 60 * 1000;
/** 满这么久换一张新卡。比关流式晚半分钟，先让旧卡以普通更新定格。 */
export const ROLLOVER_MS = 9.5 * 60 * 1000;

// 与 @larksuite/channel 的 streamMaxElementChars 默认值一致，超长时走普通消息分段。
const MAX_ELEMENT_CHARS = 30_000;
export const STREAM_THROTTLE_MS = 400;
const ELEMENT_ID = 'stream_md';
const SUMMARY_MAX = 50;

export interface StreamCardSender {
  createCard(card: object): Promise<{ cardId: string }>;
  send(
    to: string,
    content: { cardId: string },
    opts?: { replyTo?: string; replyInThread?: boolean },
  ): Promise<{ messageId: string }>;
  updateCardById(cardId: string, card: object, sequence: number): Promise<void>;
}

export function streamingCard(content: string, streaming: boolean): object {
  return {
    schema: '2.0',
    config: {
      streaming_mode: streaming,
      summary: { content: summarize(content) },
    },
    body: {
      elements: [{ tag: 'markdown', element_id: ELEMENT_ID, content }],
    },
  };
}

function summarize(content: string): string {
  const cleaned = content.replace(/\s+/g, ' ').trim();
  if (!cleaned) return '[Generating...]';
  return cleaned.length <= SUMMARY_MAX ? cleaned : cleaned.slice(0, SUMMARY_MAX - 1) + '…';
}

export interface StreamSessionOptions {
  now?: () => number;
  abandoned?: () => boolean;
}

interface LiveCard {
  cardId: string;
  messageId: string;
  startedAt: number;
  sequence: number;
  written: string;
  streaming: boolean;
}

/**
 * 一次回复的卡片寿命。`update` 推全量内容，内部决定更新旧卡还是换新卡；
 * 首次发送失败交给调用方兜底，后续更新失败只记日志。
 */
export class StreamSession {
  private card: LiveCard | undefined;
  private content = '';
  /** 换过的旧卡，撤回空回复时和当前卡一起撤。 */
  private readonly previousIds: string[] = [];
  private pending?: () => string;
  private timer?: ReturnType<typeof setTimeout>;
  private writing?: Promise<void>;

  constructor(
    private readonly sender: StreamCardSender,
    private readonly to: string,
    private readonly sendOpts: { replyTo?: string; replyInThread?: boolean } | undefined,
    private readonly opts: StreamSessionOptions = {},
  ) {}

  private now(): number {
    return this.opts.now ? this.opts.now() : Date.now();
  }

  get messageId(): string | undefined {
    return this.card?.messageId;
  }

  /** 这次回复的全部卡片，旧的在前。撤回空回复时要全部撤回。 */
  messageIds(): string[] {
    return this.card ? [...this.previousIds, this.card.messageId] : [...this.previousIds];
  }

  /** 推一帧全量内容。第一帧建卡，建卡失败会抛出；建卡之后的失败只记日志。 */
  async update(content: string, final = false): Promise<void> {
    this.content = content;
    if (content.length > MAX_ELEMENT_CHARS) {
      if (!this.card) throw new Error('markdown exceeds card element limit');
      return;
    }
    if (!this.card) {
      await this.open(content);
      return;
    }
    const age = this.now() - this.card.startedAt;
    const streaming = !final && age < STREAMING_OFF_MS && this.card.streaming;
    if (age < ROLLOVER_MS && this.card.written === content && streaming === this.card.streaming) {
      return;
    }
    const rollover = age >= ROLLOVER_MS;
    // 末帧首次触发换卡时，旧卡只保留上次写入成功的进度。新增答案留给新卡。
    const snapshot = rollover ? freezeProgress(final ? this.card.written : content) : content;
    try {
      await this.push(this.card, snapshot, streaming);
    } catch (err) {
      log.warn('stream', 'update-failed', { err: err instanceof Error ? err.message : String(err) });
    }
    // 长时间没有事件时旧卡可能已经过期。即使最后一次写旧卡失败也尝试换卡。
    if (rollover) await this.rollover(this.card, content, !final);
  }

  /** 与 SDK 一样合并短时间内的全量快照。写入串行执行，不阻塞 agent 事件。 */
  schedule(render: () => string): void {
    this.pending = render;
    if (this.timer || this.writing) return;
    this.timer = setTimeout(() => {
      this.timer = undefined;
      this.writing = this.flushPending().finally(() => {
        this.writing = undefined;
        if (this.pending !== undefined) this.schedule(this.pending);
      });
    }, STREAM_THROTTLE_MS);
  }

  private async flushPending(): Promise<void> {
    const render = this.pending;
    this.pending = undefined;
    if (render) await this.update(render());
  }

  /** 正文与关闭流式共用一次写入。仅关闭光标失败时不重发正文。 */
  async finish(content = this.pending?.() ?? this.content): Promise<boolean> {
    this.pending = undefined;
    if (this.writing) await this.writing;
    clearTimeout(this.timer);
    if (!content.trim()) return true; // 空进度直接撤回。
    await this.update(content, true);
    return this.content.length <= MAX_ELEMENT_CHARS && this.card?.written === this.content;
  }

  private async open(content: string, streaming = true): Promise<void> {
    const startedAt = this.now();
    const { cardId } = await this.sender.createCard(streamingCard(content || '...', streaming));
    if (!this.card && this.opts.abandoned?.()) return;
    const { messageId } = await this.sender.send(this.to, { cardId }, this.sendOpts);
    if (!messageId?.trim()) throw new Error('progress card missing message receipt');
    this.card = { cardId, messageId, startedAt, sequence: 0, streaming, written: content };
  }

  /** 只在更新成功后记录已送达的内容和流式状态。 */
  private async push(card: LiveCard, content: string, streaming: boolean): Promise<void> {
    card.sequence += 1;
    await this.sender.updateCardById(
      card.cardId,
      streamingCard(content, streaming),
      card.sequence,
    );
    card.written = content;
    card.streaming = streaming;
  }

  /** 新卡发送成功才替换，失败留到下一帧重试。 */
  private async rollover(previous: LiveCard, content: string, streaming: boolean): Promise<void> {
    try {
      await this.open(content, streaming);
      this.previousIds.push(previous.messageId);
      log.info('stream', 'rolled-over', { from: previous.messageId, to: this.messageId });
    } catch (err) {
      log.warn('stream', 'rollover-failed', {
        err: err instanceof Error ? err.message : String(err),
      });
    }
  }
}
