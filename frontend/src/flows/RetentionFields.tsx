/**
 * A source's retention fields, as Privacy and retention… and the add form draw them: the
 * day count inside the kind's sentence, **Applies to** on a Drive source, and what the
 * scope reaches.
 */
import { useId } from "react";
import { NumberField } from "@clickhouse/click-ui/NumberField";
import { ChoiceGroup } from "../components/ui/ChoiceGroup";
import {
  APPLIES_TO_OPTIONS,
  MAX_RETENTION_DAYS,
  PRIVACY_WORDS,
  retentionDaysProblem,
  retentionSentence,
  scopeNote,
  type RetentionScope,
} from "../lib/knowledgeSources";

export function RetentionFields({
  kind,
  days,
  scope,
  onDays,
  onScope,
}: {
  kind: string;
  /** As typed. */
  days: string;
  /** "" while none is picked: a Drive source then picks one before it saves. */
  scope: RetentionScope;
  onDays: (days: string) => void;
  onScope: (scope: "discussions" | "all") => void;
}) {
  const noteId = useId();
  const problemId = useId();
  const sentence = retentionSentence(kind, scope);
  const problem = days.trim() === "" ? "" : retentionDaysProblem(days);
  const note = scopeNote(kind, scope, Number(days.trim()) || 0);
  const described = [note ? noteId : "", problem ? problemId : ""].filter(Boolean).join(" ") || undefined;
  return (
    <div className="space-y-3">
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <span>{sentence.lead}</span>
        <div className="w-28">
          <NumberField
            value={days}
            onChange={(v: string) => onDays(v)}
            min={1}
            max={MAX_RETENTION_DAYS}
            required
            aria-label={`${sentence.lead}: days ${sentence.tail}`}
            aria-invalid={problem ? true : undefined}
            aria-describedby={described}
          />
        </div>
        <span>{sentence.tail}</span>
      </div>
      {problem && (
        <p id={problemId} className="text-xs text-danger">
          {problem}
        </p>
      )}
      {kind === "gdrive" && (
        <ChoiceGroup
          label={PRIVACY_WORDS.appliesTo}
          value={scope}
          onChange={(v) => {
            if (v) onScope(v);
          }}
          options={APPLIES_TO_OPTIONS}
        />
      )}
      {note && (
        <p id={noteId} className="text-xs text-text-muted">
          {note}
        </p>
      )}
    </div>
  );
}
