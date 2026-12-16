// A few calls out at once: the page's reads and writes that go one per item.

/** `run` over `items`, `limit` at a time, answering in their order. */
export async function inTurn<T, R>(items: T[], limit: number, run: (item: T) => Promise<R>): Promise<R[]> {
  const out: R[] = new Array(items.length);
  let next = 0;
  const worker = async () => {
    for (let i = next++; i < items.length; i = next++) out[i] = await run(items[i]);
  };
  await Promise.all(Array.from({ length: Math.min(limit, items.length) }, worker));
  return out;
}

/** One queue for every caller that shares it: each call waits until fewer than `limit`
 *  of them are out, so the limit holds across the page, not per caller. */
export function sharedTurn(limit: number): <R>(run: () => Promise<R>) => Promise<R> {
  let out = 0;
  const waiting: (() => void)[] = [];
  return async (run) => {
    if (out < limit) out += 1;
    else await new Promise<void>((go) => waiting.push(go));
    try {
      return await run();
    } finally {
      // A call that ends hands its place to the next one waiting.
      const next = waiting.shift();
      if (next) next();
      else out -= 1;
    }
  };
}
