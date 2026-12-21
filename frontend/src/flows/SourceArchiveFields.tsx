import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Label } from "@clickhouse/click-ui/Label";
import { TextField } from "@clickhouse/click-ui/TextField";
import { type KnowledgeSourceUpdateChanges, updateKnowledgeSource } from "../api/knowledgeSources";
import { Alert } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { humanizeError } from "../lib/errorWords";
import { SOURCE_FIELD_LABELS } from "../lib/knowledgeSources";
import { requireApplied } from "../lib/notApplied";
import {
  ARCHIVE_SAVED,
  ARCHIVED_ON_HINT,
  ARCHIVED_ON_LABEL,
  ownName,
  PREFERRED_HINT,
  PREFERRED_LABEL,
  preferredEntries,
  SAVE_ARCHIVE,
  type SourceLifecycle,
} from "../lib/sourceArchive";

const sameList = (a: readonly string[], b: readonly string[]) =>
  a.length === b.length && a.every((entry, i) => entry === b[i]);

/**
 * A source's archive as a namespace admin sets it: the date it is archived from and the
 * sources that replace it, in one card change that sends only the fields the admin
 * changed. An empty date is sent as "" and clears it; an emptied list clears the
 * replacements. The other sources of the place are offered as replacements; any
 * `namespace/name` may be typed. The list shown holds only the replacements the admin can
 * read, so a changed list drops one the admin cannot read; a date change leaves the list
 * as stored. A server a release behind that names a field in `ignored_args` stored
 * nothing of it: that is shown as not applied, never as saved.
 */
export function SourceArchiveFields({
  org,
  namespace,
  name,
  lifecycle,
  siblings,
  onSaved,
}: {
  org: string;
  namespace: string;
  name: string;
  /** The card's archive as stored; null or absent when no archive date is set. */
  lifecycle?: SourceLifecycle | null;
  /** The names of the place's other sources. */
  siblings: readonly string[];
  /** The server stored the archive: the card's archive it answered. */
  onSaved: (lifecycle: SourceLifecycle | null) => void;
}) {
  const id = useId();
  // The archive as stored, from the details or the last save: a field equal to it is not sent.
  const [held, setHeld] = useState(() => ({
    date: lifecycle?.archived_on ?? "",
    preferred: lifecycle?.preferred ?? [],
  }));
  const [date, setDate] = useState(held.date);
  const [typed, setTyped] = useState(held.preferred.join(", "));
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<unknown>(null);
  const [saved, setSaved] = useState(false);
  const entries = preferredEntries(typed);
  const changes: KnowledgeSourceUpdateChanges = {
    ...(date !== held.date && { archived_on: date }),
    ...(!sameList(entries, held.preferred) && { preferred_sources: entries }),
  };
  const sent = Object.keys(changes);
  // A served entry names a source of this place as `namespace/name`.
  const listed = new Set(entries.map((entry) => ownName(entry, namespace)));
  const offered = siblings.filter((sibling) => sibling !== name && !listed.has(sibling));

  const save = async () => {
    if (!sent.length) return;
    setBusy(true);
    setError(null);
    setSaved(false);
    try {
      const answer = await updateKnowledgeSource({ org, namespace }, name, changes);
      requireApplied("knowledge.source.update", answer, sent, { labels: SOURCE_FIELD_LABELS });
      setHeld({ date, preferred: entries });
      onSaved(answer.card?.lifecycle ?? null);
      setSaved(true);
    } catch (e) {
      setError(e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="space-y-3">
      <div>
        <Label htmlFor={`${id}on`} className="mb-1 block">
          {ARCHIVED_ON_LABEL}
        </Label>
        <input
          id={`${id}on`}
          type="date"
          value={date}
          aria-describedby={`${id}on-hint`}
          onChange={(e) => {
            setDate(e.target.value);
            setSaved(false);
          }}
        />
        <p id={`${id}on-hint`} className="mt-1 text-xs text-text-muted">
          {ARCHIVED_ON_HINT}
        </p>
      </div>
      <div>
        <TextField
          id={`${id}preferred`}
          label={PREFERRED_LABEL}
          value={typed}
          aria-describedby={`${id}preferred-hint`}
          onChange={(value) => {
            setTyped(value);
            setSaved(false);
          }}
        />
        <p id={`${id}preferred-hint`} className="mt-1 text-xs text-text-muted">
          {PREFERRED_HINT}
        </p>
        {offered.length > 0 && (
          <div className="mt-1 flex flex-wrap gap-1">
            {offered.map((sibling) => (
              <Button
                key={sibling}
                type="secondary"
                htmlType="button"
                onClick={() => {
                  setTyped([...entries, sibling].join(", "));
                  setSaved(false);
                }}
              >
                {`Add ${sibling}`}
              </Button>
            ))}
          </div>
        )}
      </div>
      {!!error && <Alert role="alert" state="danger" text={humanizeError(error)} />}
      <div className="flex items-center gap-3">
        <BusyButton
          type="primary"
          htmlType="button"
          busy={busy}
          aria-disabled={!sent.length || undefined}
          onClick={() => void save()}
        >
          {SAVE_ARCHIVE}
        </BusyButton>
        {saved && (
          <span role="status" className="text-sm text-text-muted">
            {ARCHIVE_SAVED}
          </span>
        )}
      </div>
    </div>
  );
}
