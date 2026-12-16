import { useCallback, useMemo, useRef, useState } from "react";
import { useKeyboard } from "./hooks";

export interface RowSelection {
  /** The selected keys among the rows on the page, in no particular order. */
  selected: ReadonlySet<string>;
  /** Toggle one row (with `groupOf`, none while another row of its group is selected); with
   *  `range` (a Shift-click), select every row from the last one toggled to this one
   *  instead, with `groupOf` one of each group. */
  toggle: (key: string, range?: boolean) => void;
  /** Every row on the page is selected (and there is one); with `groupOf`, one of each group. */
  allSelected: boolean;
  /** How many rows the select-all checkbox takes: every row, with `groupOf` one of each group. */
  selectableCount: number;
  /** Select every row on the page, with `groupOf` one of each group, or clear them all once
   *  they are. */
  toggleAll: () => void;
  clear: () => void;
  /** Unselect these rows, the rest staying selected (a bulk write that went through for some). */
  drop: (keys: readonly string[]) => void;
}

/** The group of a row on a page that names none: the row alone. */
const alone = (key: string) => key;

/** Adds each of `more` to `next`, in its order, unless a row of its group is there already. */
function add(next: Set<string>, more: readonly string[], group: (key: string) => string) {
  const held = new Set([...next].map(group));
  for (const key of more) {
    if (held.has(group(key))) continue;
    held.add(group(key));
    next.add(key);
  }
}

/**
 * The checkbox selection of a list page: one row at a time as Click UI's selectable Table,
 * plus Loom's own range and clear (Click UI's Table has neither): a Shift-click selects the
 * range from the row last toggled, the select-all checkbox takes every row on the page, and
 * Escape clears the selection (only while there is one, so Escape is otherwise left to the
 * page). `keys` are the page's rows in their order on screen; a selected row that leaves the
 * page (a new page, a search) leaves the selection, so a bulk action only ever acts on rows
 * in view.
 *
 * `groupOf` names a row's group, for a bulk action that takes one row of each: a tick, a
 * range and the select-all checkbox pass over a row while another row of its group is
 * selected. A range takes the row clicked before any other row of its group.
 */
export function useRowSelection(
  keys: readonly string[],
  { enabled = true, groupOf = alone }: { enabled?: boolean; groupOf?: (key: string) => string } = {},
): RowSelection {
  const [picked, setPicked] = useState<ReadonlySet<string>>(new Set());
  const onPage = useMemo(() => new Set(keys), [keys]);
  const selected = useMemo(() => {
    const kept = [...picked].filter((k) => onPage.has(k));
    return kept.length === picked.size ? picked : new Set(kept);
  }, [picked, onPage]);
  // A row that left the page leaves the selection for good: one that comes back (the page
  // before, a cleared search, another namespace's row of the same key) is not selected.
  if (selected !== picked) setPicked(selected);

  // Read through refs, so the callbacks stay stable for memoised rows.
  const keysRef = useRef(keys);
  keysRef.current = keys;
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const groupRef = useRef(groupOf);
  groupRef.current = groupOf;
  const anchor = useRef<string | null>(null);

  const toggle = useCallback((key: string, range = false) => {
    const all = keysRef.current;
    const next = new Set(selectedRef.current);
    const from = anchor.current === null ? -1 : all.indexOf(anchor.current);
    const to = all.indexOf(key);
    if (range && from >= 0 && to >= 0) {
      const [lo, hi] = from < to ? [from, to] : [to, from];
      const group = groupRef.current;
      // Of the rows of the clicked row's group, the range holds the clicked one alone.
      const span = all.slice(lo, hi + 1).filter((k) => k === key || group(k) !== group(key));
      add(next, span, group);
    } else if (next.has(key)) {
      next.delete(key);
    } else {
      add(next, [key], groupRef.current);
    }
    anchor.current = key;
    setPicked(next);
  }, []);

  const clear = useCallback(() => {
    anchor.current = null;
    setPicked(new Set());
  }, []);

  const drop = useCallback((leaving: readonly string[]) => {
    const out = new Set(leaving);
    // A range starts again from the next row toggled when its start left.
    if (anchor.current !== null && out.has(anchor.current)) anchor.current = null;
    setPicked((prev) => new Set([...prev].filter((k) => !out.has(k))));
  }, []);

  const selectableCount = useMemo(() => new Set(keys.map(groupOf)).size, [keys, groupOf]);
  const allSelected = keys.length > 0 && selected.size === selectableCount;
  const toggleAll = useCallback(() => {
    anchor.current = null;
    const all = keysRef.current;
    const next = new Set(selectedRef.current);
    add(next, all, groupRef.current);
    // Nothing was left to take: every row that can be selected is, so the click clears them.
    setPicked(next.size === selectedRef.current.size ? new Set() : new Set(all.filter((k) => next.has(k))));
  }, []);

  const escape = useMemo(() => ({ Escape: clear }), [clear]);
  useKeyboard(escape, enabled && selected.size > 0);

  return { selected, toggle, allSelected, selectableCount, toggleAll, clear, drop };
}
