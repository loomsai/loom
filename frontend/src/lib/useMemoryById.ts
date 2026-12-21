import { useState } from "react";
import { getMemoryById, type MemoryById } from "../api";
import { useAbortableEffect } from "./hooks";

export interface MemoryByIdRead {
  /** Undefined while the read is out or no id is given; null when the id reads nothing, and
   *  after a failed read (`error` says which). */
  row: MemoryById | null | undefined;
  /** The failure of the last read, until `retry` reads again. */
  error: unknown;
  retry: () => void;
}

/** A memory read by its id while `memoryId` is set, for a card that shows it beside another.
 *  The answer never carries a high row's value: such a card shows it as read by key. */
export function useMemoryById(org: string, memoryId: string | undefined): MemoryByIdRead {
  const [answer, setAnswer] = useState<{ id: string; row: MemoryById | null; error: unknown } | null>(null);
  const [again, setAgain] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      if (!memoryId) return;
      setAnswer(null);
      getMemoryById(org, memoryId, { signal, omit_high_value: true })
        .then((r) => live() && setAnswer({ id: memoryId, row: r.found ? r : null, error: null }))
        .catch((error: unknown) => live() && setAnswer({ id: memoryId, row: null, error }));
    },
    [org, memoryId, again],
  );
  const now = memoryId && answer?.id === memoryId ? answer : null;
  return { row: now ? now.row : undefined, error: now?.error ?? null, retry: () => setAgain((n) => n + 1) };
}
