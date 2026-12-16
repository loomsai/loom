// The note a save, an import, a fork and an archive carry: one field and one check, which
// the four dialogs share.
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { SKILL_NOTE_MAX } from "../../api";
import { fieldError } from "../../components/ui";
import { NOTE_LABEL, NOTE_OVER, NOTE_TOO_LONG } from "../../lib/skillWords";
import { longerThan } from "./CheckFolder";

/** A typed note as a dialog sends it: `note` is the text trimmed, which a send leaves out
 *  when it is empty, and `reason` is why the dialog cannot send while it is too long. */
export function checkNote(typed: string): { note: string; reason: string | null } {
  const note = typed.trim();
  return { note, reason: longerThan(note, SKILL_NOTE_MAX) ? NOTE_OVER : null };
}

/** The field. `helper` says what the note is for in this dialog; `busy` is the dialog's
 *  send in flight. The field takes any length, so a paste is never cut without a word: a
 *  note over the bound is marked, and its dialog's send control says why it is off. */
export function NoteField({
  id,
  value,
  onChange,
  helper,
  busy,
}: {
  id: string;
  value: string;
  onChange: (value: string) => void;
  helper: string;
  busy: boolean;
}) {
  const helpId = `${id}-help`;
  const errorId = `${id}-error`;
  const tooLong = checkNote(value).reason !== null;
  return (
    <div>
      <TextAreaField
        id={id}
        label={NOTE_LABEL}
        value={value}
        onChange={onChange}
        rows={2}
        readOnly={busy}
        {...fieldError(errorId, tooLong ? NOTE_TOO_LONG : null)}
        aria-describedby={tooLong ? `${errorId} ${helpId}` : helpId}
      />
      <p id={helpId} className="m-0 mt-1 text-xs text-text-muted">
        {helper}
      </p>
    </div>
  );
}
