import { afterEach, describe, expect, it, vi } from 'vitest';
import { IntakeOrder } from '../../../src/bot/intake-order';

/**
 * 平台路线图 P0-9：同一个群 / 私聊的消息要按到达顺序过完收件流程。
 * `IntakeOrder.run(key, task)` 让同一个 key 的任务一个接一个跑，不同 key 互不等待。
 */

function deferred(): { promise: Promise<void>; resolve: () => void } {
  let resolve!: () => void;
  const promise = new Promise<void>((r) => (resolve = r));
  return { promise, resolve };
}

const tick = () => new Promise<void>((r) => setImmediate(r));

afterEach(() => {
  vi.useRealTimers();
});

describe('IntakeOrder', () => {
  it('runs tasks for the same key in arrival order even when an earlier one is slower', async () => {
    const order = new IntakeOrder();
    const seen: string[] = [];
    const slow = deferred();
    const a = order.run('oc_1', async () => {
      await slow.promise;
      seen.push('a');
    });
    const b = order.run('oc_1', async () => {
      seen.push('b');
    });
    await tick();
    expect(seen).toEqual([]); // b waits for a
    slow.resolve();
    await Promise.all([a, b]);
    expect(seen).toEqual(['a', 'b']);
  });

  it('does not make different keys wait for each other', async () => {
    const order = new IntakeOrder();
    const seen: string[] = [];
    const slow = deferred();
    const a = order.run('oc_1', async () => {
      await slow.promise;
      seen.push('a');
    });
    const b = order.run('oc_2', async () => {
      seen.push('b');
    });
    await b;
    expect(seen).toEqual(['b']);
    slow.resolve();
    await a;
    expect(seen).toEqual(['b', 'a']);
  });

  it('keeps going after a task fails, and the caller still sees the failure', async () => {
    const order = new IntakeOrder();
    const seen: string[] = [];
    const a = order.run('oc_1', async () => {
      throw new Error('boom');
    });
    const b = order.run('oc_1', async () => {
      seen.push('b');
    });
    await expect(a).rejects.toThrow('boom');
    await b;
    expect(seen).toEqual(['b']);
  });

  it('stops waiting for a stuck predecessor after maxWaitMs and reports it', async () => {
    vi.useFakeTimers();
    const onWaitTimeout = vi.fn();
    const order = new IntakeOrder({ maxWaitMs: 1000, onWaitTimeout });
    const seen: string[] = [];
    const stuck = deferred();
    void order.run('oc_1', () => stuck.promise);
    const b = order.run('oc_1', async () => {
      seen.push('b');
    });
    await vi.advanceTimersByTimeAsync(999);
    expect(seen).toEqual([]);
    await vi.advanceTimersByTimeAsync(1);
    await b;
    expect(seen).toEqual(['b']);
    expect(onWaitTimeout).toHaveBeenCalledWith('oc_1');
    stuck.resolve();
  });

  it('forgets a key once its last task settles', async () => {
    const order = new IntakeOrder();
    await order.run('oc_1', async () => {});
    await order.run('oc_2', async () => {
      throw new Error('x');
    }).catch(() => {});
    await tick();
    expect(order.size).toBe(0);
  });
});
