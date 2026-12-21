/**
 * Why documents leave a source and who asked, as Exclude from its source… and Retire ask
 * them: a reason (privacy by default) and a requester, an email address or a user id,
 * empty for the signed-in person, whom the server then records.
 */
import { TextField } from "@clickhouse/click-ui/TextField";
import { ChoiceGroup } from "../components/ui";
import { REMOVAL_REASONS, REMOVAL_WORDS, type RemovalAsk } from "../lib/knowledgeSources";
import { useStore } from "../lib/state";

/** What the fields hold on open. */
export const FIRST_ASK: RemovalAsk = { reason: "privacy", requester: "" };

/** Whether two asks record the same removal: a requester's spaces aside, as it is sent. */
export function sameAsk(a: RemovalAsk, b: RemovalAsk): boolean {
  return a.reason === b.reason && a.requester.trim() === b.requester.trim();
}

export function RemovalAskFields({
  value,
  onChange,
  disabled = false,
}: {
  value: RemovalAsk;
  onChange: (next: RemovalAsk) => void;
  disabled?: boolean;
}) {
  const me = useStore((s) => s.whoami?.subject ?? "");
  return (
    <>
      <ChoiceGroup
        inline
        label={REMOVAL_WORDS.reason}
        value={value.reason}
        onChange={(reason) => onChange({ ...value, reason })}
        options={REMOVAL_REASONS.map((r) => ({ value: r, label: REMOVAL_WORDS.reasons[r] }))}
        disabled={disabled}
      />
      <TextField
        label={REMOVAL_WORDS.requester}
        value={value.requester}
        placeholder={me}
        autoComplete="off"
        disabled={disabled}
        onChange={(requester) => onChange({ ...value, requester })}
      />
      <p className="text-xs text-text-muted">{REMOVAL_WORDS.requesterHelp(me)}</p>
    </>
  );
}
