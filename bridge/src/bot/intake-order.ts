/**
 * Per-chat intake ordering (平台路线图 P0-9).
 *
 * The bridge turns off the SDK's per-chat queue (`safety.chatQueue.enabled:
 * false`) to run its own debounce, and the SDK then hands each message over
 * without waiting for the previous one. `intakeMessage` awaits several things
 * of uneven length before it pushes into the pending queue — the workspace
 * realpath/stat, the chat mode on a cold cache, the thread-id backfill, the
 * `ticket lookup` subprocess for quoted replies — so a later message could be
 * queued (or even flushed to the agent) ahead of an earlier one.
 *
 * `run(key, task)` chains tasks per key: a task starts once the previous task
 * for the same key has settled. Keyed by chatId, the only key known before
 * those awaits (the topic scope `chatId:threadId` is resolved inside them and
 * is always within one chatId). Different chats never wait for each other.
 *
 * A predecessor that takes longer than `maxWaitMs` (a slow command, a hung
 * API call) stops holding the chat: the next task proceeds and
 * `onWaitTimeout` is called, so ordering is best-effort past that point
 * rather than blocking the chat indefinitely.
 */
export const INTAKE_ORDER_MAX_WAIT_MS = 10_000;

export class IntakeOrder {
  private readonly tails = new Map<string, Promise<void>>();
  private readonly maxWaitMs: number;
  private readonly onWaitTimeout?: (key: string) => void;

  constructor(opts: { maxWaitMs?: number; onWaitTimeout?: (key: string) => void } = {}) {
    this.maxWaitMs = opts.maxWaitMs ?? INTAKE_ORDER_MAX_WAIT_MS;
    this.onWaitTimeout = opts.onWaitTimeout;
  }

  /** Keys with a task still queued or running. */
  get size(): number {
    return this.tails.size;
  }

  run(key: string, task: () => Promise<void>): Promise<void> {
    const prev = this.tails.get(key);
    const start = prev ? this.waitAtMost(key, prev) : Promise.resolve();
    const done = start.then(task);
    const tail = done.then(
      () => undefined,
      () => undefined,
    );
    this.tails.set(key, tail);
    void tail.then(() => {
      if (this.tails.get(key) === tail) this.tails.delete(key);
    });
    return done;
  }

  private waitAtMost(key: string, prev: Promise<void>): Promise<void> {
    return new Promise<void>((resolve) => {
      const timer = setTimeout(() => {
        this.onWaitTimeout?.(key);
        resolve();
      }, this.maxWaitMs);
      timer.unref?.();
      void prev.then(() => {
        clearTimeout(timer);
        resolve();
      });
    });
  }
}
