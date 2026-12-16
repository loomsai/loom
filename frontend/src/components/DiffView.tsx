import { useMemo } from "react";
import { lineDiff } from "../lib/lineDiff";
import { RevealedText } from "./docs/RevealedText";

interface DiffViewProps {
  prev: string;
  next: string;
  prevLabel: string;
  nextLabel: string;
  /** Scroll inside most of the pane's height instead of a short box: for a view whose
   *  subject is the diff. */
  tall?: boolean;
}

export function DiffView({ prev, next, prevLabel, nextLabel, tall = false }: DiffViewProps) {
  // A pair is diffed once, not on every render.
  const lines = useMemo(() => (prev === next ? [] : lineDiff(prev, next)), [prev, next]);
  if (prev === next) {
    return (
      <div className="text-sm text-text-muted italic px-2 py-3">No textual difference between these versions.</div>
    );
  }
  if (lines === null) {
    return (
      <div className="text-sm text-text-muted italic px-2 py-3">
        Too many changes to show a diff; compare the two sides.
      </div>
    );
  }
  const drawn = lines.map((l, idx) => {
    const cls =
      l.kind === "add" ? "bg-success/15 text-success" : l.kind === "del" ? "bg-danger/15 text-danger" : "text-text";
    const marker = l.kind === "add" ? "+" : l.kind === "del" ? "−" : " ";
    return (
      <div key={idx} className={cls}>
        <span className="select-none text-text-muted pr-2">{marker}</span>
        {l.text ? <RevealedText text={l.text} /> : " "}
      </div>
    );
  });
  return (
    <div className="rounded-sm border border-border bg-surface-2 overflow-hidden font-mono text-xs">
      <div className="flex items-center justify-between px-3 py-1.5 border-b border-border bg-surface-3 text-xs text-text-muted tabular">
        <span>− {prevLabel}</span>
        <span>+ {nextLabel}</span>
      </div>
      {tall ? (
        // biome-ignore lint/a11y/useSemanticElements: the named box of a diff's lines, not form controls
        <div
          role="group"
          aria-label={`Changes from ${prevLabel} to ${nextLabel}`}
          // biome-ignore lint/a11y/noNoninteractiveTabindex: a long diff scrolls in this box, which holds no control, and the keyboard scrolls it only once it has focus
          tabIndex={0}
          className="diff-lines px-3 py-2 max-h-[70vh] overflow-auto whitespace-pre-wrap"
        >
          {drawn}
        </div>
      ) : (
        <div className="px-3 py-2 max-h-[280px] overflow-auto whitespace-pre-wrap">{drawn}</div>
      )}
    </div>
  );
}
