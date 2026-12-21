import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { COMMENTS_HELP, COMMENTS_LABEL } from "../lib/knowledgeSources";

/** Whether a shared Drive source's file copies end with their comments. */
export function SourceComments({
  checked,
  onChange,
  id,
}: {
  checked: boolean;
  onChange: (checked: boolean) => void;
  id: string;
}) {
  return (
    <div>
      <Checkbox
        label={COMMENTS_LABEL}
        checked={checked}
        onCheckedChange={(on) => onChange(on === true)}
        aria-describedby={`${id}-help`}
      />
      <p id={`${id}-help`} className="mt-1 text-xs text-text-muted">
        {COMMENTS_HELP}
      </p>
    </div>
  );
}
