import type { ReactNode } from "react";
import { lowConfidenceNote, lowConfidenceTip, type Piece } from "../lib/discussion";

// Words of a text marked for a reader to check: a dotted underline, never colour alone,
// and the note as hidden text inside the mark, so a screen reader reads it in place. A
// `<mark>` takes no keyboard focus, so whoever renders one also prints its note as visible
// text nearby (the low-confidence line under a turn).

/** `children` marked, `note` read after them by a screen reader ("low confidence 0.42, check
 *  the recording"); `tip` is the pointer tooltip, a convenience that holds nothing more. */
export function SpanMark({ children, note, tip }: { children: ReactNode; note: string; tip?: string }) {
  return (
    <mark
      className="bg-transparent text-inherit underline decoration-dotted decoration-1 underline-offset-2"
      title={tip}
    >
      {children}
      <span className="sr-only">{` (${note})`}</span>
    </mark>
  );
}

/** A text's pieces (`spanPieces`), each low-confidence span's words marked. */
export function MarkedPieces({ pieces }: { pieces: Piece[] }) {
  return (
    <>
      {pieces.map((p, i) =>
        p.span ? (
          <SpanMark key={i} note={lowConfidenceNote(p.span)} tip={lowConfidenceTip(p.span)}>
            {p.text}
          </SpanMark>
        ) : (
          p.text
        ),
      )}
    </>
  );
}
