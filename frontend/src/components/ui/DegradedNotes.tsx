/**
 * What an answer left out, in the server's own notes. A note is `<provider>: <effect>` or
 * `<provider>: <effect> (<reason>)`: it names an operation, so each is a mono item under
 * the lead-in, never reworded, parsed or joined into a sentence.
 *
 * Imported by path, not through the barrel: only lazy views draw it, and the barrel loads
 * at boot.
 */

/** The notes alone, each drawn once in the order given; nothing for an empty list. */
export function DegradedNoteList({ notes }: { notes: string[] }) {
  if (notes.length === 0) return null;
  return (
    <ul className="break-all font-mono">
      {[...new Set(notes)].map((note) => (
        <li key={note}>{note}</li>
      ))}
    </ul>
  );
}

/** The notes under their lead-in, as a status region; nothing for an empty list, so a
 *  complete answer adds no node. `className` is the caller's outer spacing. */
export function DegradedNotes({ notes, className = "" }: { notes: string[]; className?: string }) {
  if (notes.length === 0) return null;
  return (
    <div role="status" className={`text-xs text-text-muted ${className}`.trimEnd()}>
      <p>Part of this answer is missing:</p>
      <DegradedNoteList notes={notes} />
    </div>
  );
}
