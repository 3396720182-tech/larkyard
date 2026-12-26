/** Keep two reads in flight per batch, returning successful items in input order. */
export async function readBatch<T, R>(
  items: readonly T[],
  read: (item: T) => Promise<R | undefined>,
): Promise<R[]> {
  if (items.length === 0) return [];
  if (items.length === 1) {
    const result = await read(items[0]!);
    return result === undefined ? [] : [result];
  }
  const remaining = items.entries();
  const results: (R | undefined)[] = [];
  async function worker() {
    for (const [index, item] of remaining) {
      results[index] = await read(item);
    }
  }
  await Promise.all([worker(), worker()]);
  return results.filter((result): result is R => result !== undefined);
}
