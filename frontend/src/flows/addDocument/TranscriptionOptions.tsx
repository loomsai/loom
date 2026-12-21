/**
 * Add document's transcription options for an audio or video file: the spoken language,
 * speaker labels and the words to recognise. Each starts at the transcriber's default, and
 * only a changed one is sent (`transcriptionBody`).
 */
import { useId } from "react";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { ChoiceGroup, type ChoiceOption } from "../../components/ui/ChoiceGroup";
import { described, fieldError } from "../../components/ui/fieldError";
import { fmtInt } from "../../lib/format";
import {
  type SpeakerLabels,
  type TranscriptionForm,
  type TranscriptionRefusals,
  VOCABULARY_MAX,
  VOCABULARY_WORD_MAX,
} from "../../lib/transcription";

// Suggestions only: any tag the server takes may be typed.
const LANGUAGES: ReadonlyArray<readonly [string, string]> = [
  ["auto", "Detect automatically"],
  ["en", "English"],
  ["es", "Spanish"],
  ["fr", "French"],
  ["de", "German"],
  ["it", "Italian"],
  ["pt-BR", "Portuguese (Brazil)"],
  ["nl", "Dutch"],
  ["pl", "Polish"],
  ["ja", "Japanese"],
  ["ko", "Korean"],
  ["zh", "Chinese"],
  ["hi", "Hindi"],
];

const SPEAKERS: readonly ChoiceOption<SpeakerLabels>[] = [
  { value: "default", label: "Transcriber default" },
  { value: "on", label: "Label speakers" },
  { value: "off", label: "No labels" },
];

export function TranscriptionOptions({
  value,
  onChange,
  errors,
  disabled,
}: {
  value: TranscriptionForm;
  onChange: (next: TranscriptionForm) => void;
  /** Why the server would refuse a field, shown under it. */
  errors: TranscriptionRefusals;
  disabled: boolean;
}) {
  const id = useId();
  const set = (change: Partial<TranscriptionForm>) => onChange({ ...value, ...change });
  return (
    <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
      <legend className="mb-1 p-0 text-sm font-semibold">Transcription</legend>
      <div>
        <TextField
          id={`${id}language`}
          label="Spoken language"
          value={value.language}
          onChange={(language) => set({ language })}
          disabled={disabled}
          placeholder="Detect automatically"
          list={`${id}languages`}
          autoComplete="off"
          {...described(`${id}language-hint`, fieldError(`${id}language-error`, errors.language))}
        />
        <datalist id={`${id}languages`}>
          {LANGUAGES.map(([tag, name]) => (
            <option key={tag} value={tag}>
              {name}
            </option>
          ))}
        </datalist>
        <p id={`${id}language-hint`} className="mt-1 text-xs text-text-muted">
          A language tag such as en or pt-BR; left empty, the transcriber detects it.
        </p>
      </div>
      <ChoiceGroup
        label="Speaker labels"
        value={value.speakers}
        onChange={(speakers) => set({ speakers })}
        options={SPEAKERS}
        disabled={disabled}
      />
      <div>
        <TextAreaField
          id={`${id}words`}
          label="Words to recognise"
          value={value.words}
          onChange={(words) => set({ words })}
          disabled={disabled}
          rows={3}
          placeholder="Names and terms the transcriber should prefer"
          {...described(`${id}words-hint`, fieldError(`${id}words-error`, errors.words))}
        />
        <p id={`${id}words-hint`} className="mt-1 text-xs text-text-muted">
          One per line, at most {fmtInt(VOCABULARY_MAX)}, each up to {fmtInt(VOCABULARY_WORD_MAX)} characters.
        </p>
      </div>
    </fieldset>
  );
}
