// The Owner read model is sparse (other tasks can take intervening
// revisions). Only a per-operation feed can require contiguous delivery.
export function ordered<T>(
  items: readonly T[],
  position: (item: T) => number,
  first?: number,
) {
  const byPosition = new Map<number, T>();
  for (const item of items) {
    const n = position(item);
    if (Number.isSafeInteger(n) && n >= (first ?? 0) && !byPosition.has(n))
      byPosition.set(n, item);
  }
  const visible: T[] = [];
  for (const [n, item] of [...byPosition].sort(([a], [b]) => a - b)) {
    if (first !== undefined && n !== first + visible.length)
      return { visible, missing: first + visible.length };
    visible.push(item);
  }
  return { visible, missing: null };
}
