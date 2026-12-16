// One of a suite's four selections (memory keys, key prefixes, document addresses,
// address prefixes) as a token list: each name with its Remove, and a field that adds one.
import { useId, useState } from "react";
import { IconButton } from "../../components/IconButton";
import { fmtInt } from "../../lib/format";
import { chars, LIMITS } from "../../lib/suiteChanges";

/** A suite's four selections: what each is called, and the server's bound on one name. */
export const SELECTION = {
  keys: { label: "Memory keys", addLabel: "Add a memory key", one: "memory key", max: LIMITS.key },
  prefixes: { label: "Key prefixes", addLabel: "Add a key prefix", one: "key prefix", max: LIMITS.prefix },
  documents: { label: "Documents", addLabel: "Add a document address", one: "document address", max: LIMITS.key },
  documentPrefixes: {
    label: "Document prefixes",
    addLabel: "Add a document address prefix",
    one: "document address prefix",
    max: LIMITS.prefix,
  },
} as const;

export function SelectionField({
  label,
  addLabel,
  one,
  max,
  names,
  onAdd,
  onRemove,
}: {
  /** The selection's name, which also names its list. */
  label: string;
  /** The add field's name: "Add a memory key". */
  addLabel: string;
  /** One name of the selection, in a sentence: "memory key". */
  one: string;
  /** The most characters the server takes in one name. */
  max: number;
  names: readonly string[];
  onAdd: (name: string) => void;
  onRemove: (name: string) => void;
}) {
  const id = useId();
  const [draft, setDraft] = useState("");
  // Why the text in the field was not added. It stays there to be shortened.
  const [error, setError] = useState<string | null>(null);
  // A key may hold a space or a comma, so the whole text is one name: Enter or leaving
  // the field adds it.
  const commit = () => {
    const name = draft.trim();
    const length = chars(name);
    if (length > max) return setError(`A ${one} is at most ${fmtInt(max)} characters; this has ${fmtInt(length)}.`);
    if (name) onAdd(name);
    setDraft("");
  };
  return (
    <div>
      <div id={`${id}label`} className="text-xs text-text-muted">
        {label}
      </div>
      {/* The tracker source's repository field: Click UI has no tag input. */}
      <div className="chip-field flex min-h-8 flex-wrap items-center">
        {names.length > 0 && (
          <ul aria-labelledby={`${id}label`} className="m-0 flex min-w-0 list-none flex-wrap items-center gap-1 p-0">
            {names.map((n) => (
              <li
                key={n}
                className="inline-flex min-w-0 items-center gap-1 rounded-full bg-surface-3 pl-2 font-mono text-xs"
              >
                <span className="min-w-0 break-all">{n}</span>
                <IconButton icon="cross" size="xs" label={`Remove ${n}`} onClick={() => onRemove(n)} />
              </li>
            ))}
          </ul>
        )}
        <input
          aria-label={addLabel}
          aria-invalid={error ? true : undefined}
          aria-describedby={error ? `${id}error` : undefined}
          className="min-w-32 flex-1 bg-transparent font-mono text-sm"
          value={draft}
          placeholder={addLabel}
          onChange={(e) => {
            setDraft(e.target.value);
            setError(null);
          }}
          onKeyDown={(e) => {
            if (e.key !== "Enter") return;
            e.preventDefault(); // inside a dialog's form, Enter adds the name and sends nothing
            commit();
          }}
          onBlur={commit}
        />
      </div>
      {error && (
        <p id={`${id}error`} role="alert" className="m-0 mt-1 text-xs text-danger">
          {error}
        </p>
      )}
    </div>
  );
}
