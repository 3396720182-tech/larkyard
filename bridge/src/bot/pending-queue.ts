import type { NormalizedMessage } from '@larksuite/channel';
import { log } from '../core/logger';

interface PendingEntry {
  messages: NormalizedMessage[];
  readyAt: number;
  cleanup?: () => void;
  timer?: NodeJS.Timeout;
}

export type FlushHandler = (scope: string, batch: NormalizedMessage[]) => void | Promise<void>;

/**
 * Per-scope debounce queue. `scope` is the session scope string (typically
 * `chatId` for p2p / regular group, `chatId:threadId` for topic groups).
 * Accumulates messages within the same scope inside a quiet window, then
 * flushes as a single batch.
 *
 * `block(scope)` pauses the debounce timer while an agent run is active on
 * that scope — pushed messages still accumulate but no flush fires until
 * `unblock(scope)`, which only waits out any remaining quiet time.
 *
 * Commands should bypass this queue — they're cheap and should be responsive.
 */
export class PendingQueue {
  private readonly map = new Map<string, PendingEntry>();
  private readonly blocked = new Set<string>();
  private readonly delayMs: number;
  private readonly onFlush: FlushHandler;

  constructor(
    delayMs: number,
    onFlush: FlushHandler,
    private readonly onFirst?: (msg: NormalizedMessage) => (() => void) | undefined,
  ) {
    this.delayMs = delayMs;
    this.onFlush = onFlush;
  }

  push(scope: string, msg: NormalizedMessage): number {
    const readyAt = performance.now() + this.delayMs;
    let entry = this.map.get(scope);
    if (!entry) {
      entry = { messages: [], readyAt, cleanup: this.onFirst?.(msg) };
      this.map.set(scope, entry);
    } else {
      if (entry.timer) clearTimeout(entry.timer);
      entry.readyAt = readyAt;
    }
    entry.messages.push(msg);
    if (!this.blocked.has(scope)) entry.timer = this.armTimer(scope, this.delayMs);
    return entry.messages.length;
  }

  cancel(scope: string): NormalizedMessage[] {
    const entry = this.map.get(scope);
    if (!entry) return [];
    if (entry.timer) clearTimeout(entry.timer);
    this.map.delete(scope);
    entry.cleanup?.();
    return entry.messages;
  }

  cancelAll(): void {
    for (const scope of this.map.keys()) this.cancel(scope);
    this.blocked.clear();
  }

  /** Pause the debounce timer; pushed messages keep accumulating. */
  block(scope: string): void {
    if (this.blocked.has(scope)) return;
    this.blocked.add(scope);
    const entry = this.map.get(scope);
    if (entry?.timer) {
      clearTimeout(entry.timer);
      entry.timer = undefined;
    }
    log.info('queue', 'blocked', { scope, queued: entry?.messages.length ?? 0 });
  }

  /** Keep the handoff asynchronous even if the quiet window already elapsed. */
  unblock(scope: string): void {
    if (!this.blocked.has(scope)) return;
    this.blocked.delete(scope);
    const entry = this.map.get(scope);
    log.info('queue', 'unblocked', { scope, queued: entry?.messages.length ?? 0 });
    if (entry) entry.timer = this.armTimer(scope, Math.max(0, Math.ceil(entry.readyAt - performance.now())));
  }

  private armTimer(scope: string, delayMs: number): NodeJS.Timeout {
    return setTimeout(() => this.flush(scope), delayMs);
  }

  private async flush(scope: string): Promise<void> {
    const entry = this.map.get(scope);
    if (!entry) return;
    this.map.delete(scope);
    try {
      await this.onFlush(scope, entry.messages);
    } catch (err) {
      log.fail('queue', err, { scope, batchSize: entry.messages.length });
    } finally {
      entry.cleanup?.();
    }
  }
}
