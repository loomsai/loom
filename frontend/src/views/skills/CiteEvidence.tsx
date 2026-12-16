// The editor's control that cites a run or a memory by its id: a button that opens one row
// with the kind, the id and Add. The row is no form, because the editor is one: Enter in
// the id field adds the entry and never submits the editor. An added entry is in the
// namespace that holds the skill, and no row is read before the save.
import { useId, useRef, useState, type RefObject } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { SKILL_EVIDENCE_ID_MAX, type SkillEvidence } from "../../api";
import { ChoiceGroup, fieldError, Unavailable } from "../../components/ui";
import {
  CITE_ADD,
  CITE_ALREADY,
  CITE_FULL,
  CITE_KIND,
  CITE_OPEN,
  citedLine,
  citeIdHelp,
  citeIdLabel,
} from "../../lib/skillWords";
import { kindLabel } from "./EvidencePanel";

/** The kinds a draft cites, the first chosen when the row opens. */
const KINDS = ["run", "memory"] as const;
type CiteKind = (typeof KINDS)[number];

/**
 * `namespace` is the one that holds the skill. `typed` is the id field's text, which the
 * editor holds: text that was not added keeps its save off. `cites` says whether an entry
 * in view already names the kind and id in `namespace`; `full` that the save's list holds
 * as many entries as the server takes. `opener` is the button, which takes the focus when
 * an added entry is removed.
 */
export function CiteEvidence({
  namespace,
  typed,
  onTyped,
  busy,
  full,
  cites,
  onAdd,
  opener,
}: {
  namespace: string;
  typed: string;
  onTyped: (text: string) => void;
  busy: boolean;
  full: boolean;
  cites: (kind: string, id: string) => boolean;
  onAdd: (entry: SkillEvidence) => void;
  opener: RefObject<HTMLButtonElement>;
}) {
  const row = useId();
  const [open, setOpen] = useState(false);
  const [kind, setKind] = useState<CiteKind>(KINDS[0]);
  const [already, setAlready] = useState(false);
  // What the last Add did, for a reader who cannot see the list grow.
  const [said, setSaid] = useState("");
  const field = useRef<HTMLInputElement>(null);
  const id = typed.trim();
  const word = kindLabel(kind);
  const helpId = `${row}-help`;
  const errorId = `${row}-error`;
  // The refusal is drawn only while the list holds the entry: removing it there takes it away.
  const refused = already && cites(kind, id);

  const add = () => {
    if (!id || full || busy) return;
    if (cites(kind, id)) return setAlready(true);
    onAdd({ kind, namespace, id });
    onTyped("");
    setAlready(false);
    setSaid(citedLine(word, id));
    // Add is disabled again on an empty field, so it cannot keep the focus.
    field.current?.focus();
  };

  return (
    <div className="space-y-2">
      <Button
        ref={opener}
        type="secondary"
        htmlType="button"
        disabled={busy}
        aria-expanded={open}
        aria-controls={row}
        onClick={() => {
          setOpen(!open);
          setKind(KINDS[0]);
          onTyped("");
          setAlready(false);
          setSaid("");
        }}
      >
        {CITE_OPEN}
      </Button>
      {open && (
        <div id={row} className="space-y-2">
          <ChoiceGroup
            label={CITE_KIND}
            inline
            value={kind}
            onChange={(next) => {
              setKind(next);
              setAlready(false);
            }}
            options={KINDS.map((value) => ({ value, label: kindLabel(value) }))}
          />
          <div className="flex flex-wrap items-end gap-2">
            <div className="min-w-0 flex-1">
              <TextField
                ref={field}
                type="text"
                label={citeIdLabel(word)}
                value={typed}
                onChange={(text) => {
                  onTyped(text);
                  setAlready(false);
                }}
                onKeyDown={(e) => {
                  if (e.key !== "Enter" || e.nativeEvent.isComposing) return;
                  e.preventDefault(); // inside the editor's form, Enter adds the entry and saves nothing
                  add();
                }}
                maxLength={SKILL_EVIDENCE_ID_MAX}
                autoComplete="off"
                spellCheck={false}
                {...fieldError(errorId, refused ? CITE_ALREADY : null)}
                aria-describedby={refused ? `${errorId} ${helpId}` : helpId}
              />
            </div>
            <Unavailable reason={full ? CITE_FULL : null}>
              <Button type="secondary" htmlType="button" disabled={!full && (!id || busy)} onClick={add}>
                {CITE_ADD}
              </Button>
            </Unavailable>
          </div>
          <p id={helpId} className="m-0 text-xs text-text-muted wrap-anywhere">
            {citeIdHelp(word, namespace)}
          </p>
          <span role="status" className="sr-only">
            {said}
          </span>
        </div>
      )}
    </div>
  );
}
