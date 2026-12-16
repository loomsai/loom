// A line diff by Myers' algorithm: O((N+M)·D) time for D edits, so two long texts that
// differ in a few lines diff at once. Past MAX_EDITS it gives up: the caller says the two
// sides differ too much to show a diff.

export interface DiffLine {
  kind: "same" | "add" | "del";
  text: string;
}

/** The edits past which no diff is made. */
export const MAX_EDITS = 2000;

/** The lines of `a` and `b` in order, each kept, removed (only in `a`) or added (only in
 *  `b`), the fewest changes; null when they differ by more than `maxEdits` lines. */
export function lineDiff(a: string, b: string, maxEdits = MAX_EDITS): DiffLine[] | null {
  const x = (a || "").split("\n");
  const y = (b || "").split("\n");
  const n = x.length;
  const m = y.length;
  const offset = maxEdits + 1;
  // v[offset + k]: the furthest `x` index reached on diagonal k = i - j.
  const v = new Array<number>(2 * offset + 1).fill(0);
  // trace[d]: diagonals -d..d of v before step d, all the walk back reads of that step.
  const trace: number[][] = [];
  for (let d = 0; d <= maxEdits; d++) {
    trace.push(v.slice(offset - d, offset + d + 1));
    for (let k = -d; k <= d; k += 2) {
      const down = k === -d || (k !== d && v[offset + k - 1] < v[offset + k + 1]);
      let i = down ? v[offset + k + 1] : v[offset + k - 1] + 1;
      let j = i - k;
      while (i < n && j < m && x[i] === y[j]) {
        i++;
        j++;
      }
      v[offset + k] = i;
      if (i >= n && j >= m) return backtrack(trace, x, y, d);
    }
  }
  return null;
}

function backtrack(trace: number[][], x: string[], y: string[], last: number): DiffLine[] {
  const out: DiffLine[] = [];
  let i = x.length;
  let j = y.length;
  for (let d = last; d > 0; d--) {
    const v = trace[d];
    const k = i - j;
    const down = k === -d || (k !== d && v[d + k - 1] < v[d + k + 1]);
    const prevK = down ? k + 1 : k - 1;
    const prevI = v[d + prevK];
    const prevJ = prevI - prevK;
    while (i > prevI && j > prevJ) {
      out.push({ kind: "same", text: x[--i] });
      j--;
    }
    if (down) out.push({ kind: "add", text: y[--j] });
    else out.push({ kind: "del", text: x[--i] });
  }
  while (i > 0 && j > 0) {
    out.push({ kind: "same", text: x[--i] });
    j--;
  }
  return out.reverse();
}
