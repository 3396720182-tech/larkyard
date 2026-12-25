import { log, reportMetric } from '../core/logger';

/**
 * FIFO concurrency cap for claude runs. Especially useful in topic-group
 * scenarios where each topic spawns its own run — without a cap, a single
 * busy group could trivially explode to dozens of concurrent claude
 * subprocesses, drowning RAM and Anthropic API rate limit.
 *
 * Use:
 *   const pool = new ProcessPool();
 *   const release = await pool.acquire();
 *   try { ... } finally { release(); }
 *
 * The cap is read fresh each `acquire()`, so `/config maxConcurrentRuns`
 * takes effect for the next run that asks for a slot.
 */
export class ProcessPool {
  private active = 0;
  private readonly waiters: Array<() => void> = [];
  /** Snapshot of the cap captured at the moment acquire() decided to wait. */
  private cap: () => number;

  constructor(cap: () => number) {
    this.cap = cap;
  }

  async acquire(): Promise<() => void> {
    if (this.active < this.cap()) {
      this.active++;
      log.info('pool', 'acquired', { active: this.active, cap: this.cap() });
      reportMetric('pool_active', this.active);
      return () => this.release();
    }
    log.info('pool', 'wait', { active: this.active, cap: this.cap(), waiting: this.waiters.length + 1 });
    reportMetric('pool_waiting', this.waiters.length + 1);
    await new Promise<void>((resolve) => this.waiters.push(resolve));
    log.info('pool', 'acquired', { active: this.active, cap: this.cap() });
    reportMetric('pool_active', this.active);
    return () => this.release();
  }

  tryAcquire(): (() => void) | undefined {
    if (this.active >= this.cap()) {
      log.info('pool', 'full', { active: this.active, cap: this.cap() });
      return undefined;
    }
    this.active++;
    log.info('pool', 'acquired', { active: this.active, cap: this.cap() });
    return () => this.release();
  }

  private release(): void {
    // Hand off the occupied slot synchronously. A new caller can run before
    // the queued acquire resumes, so it must never see this slot as free.
    const next = this.active <= this.cap() ? this.waiters.shift() : undefined;
    if (!next) this.active--;
    log.info('pool', 'released', { active: this.active });
    reportMetric('pool_active', this.active);
    next?.();
  }

  snapshot(): { active: number; waiting: number; cap: number } {
    return { active: this.active, waiting: this.waiters.length, cap: this.cap() };
  }
}
