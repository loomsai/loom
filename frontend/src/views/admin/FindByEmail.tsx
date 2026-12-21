import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";

/** "Find by email": what a list holds for one person, found by the email's hash. `value`
 *  is the email in force ("" for the whole list); `clearLabel` names the button that
 *  lists everything again. */
export function FindByEmail({
  value,
  onFind,
  clearLabel,
}: {
  value: string;
  onFind: (email: string) => void;
  clearLabel: string;
}) {
  const [typed, setTyped] = useState(value);
  const helperId = useId();
  return (
    <form
      className="mb-4 flex flex-wrap items-end gap-2"
      onSubmit={(e) => {
        e.preventDefault();
        onFind(typed.trim());
      }}
    >
      <div className="space-y-1">
        <TextField label="Find by email" type="email" value={typed} onChange={setTyped} aria-describedby={helperId} />
        <p id={helperId} className="text-xs text-text-muted">
          Loom matches the email's hash; it does not store the email.
        </p>
      </div>
      <Button type="secondary" htmlType="submit" disabled={!typed.trim()}>
        Find
      </Button>
      {value && (
        <Button
          type="empty"
          htmlType="button"
          onClick={() => {
            setTyped("");
            onFind("");
          }}
        >
          {clearLabel}
        </Button>
      )}
    </form>
  );
}
