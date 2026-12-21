import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Alert } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { fmtInt } from "../../lib/format";
import { NotAppliedError } from "../../lib/notApplied";
import { countWords, type Preview, previewChanged, previewChangedLine, refusalWords } from "./fields";
import type { SettingsSubject } from "./tabs";

/** A refused save, beside the control that sent it: a field the server did not apply is a
 *  warning, unless its row is a governance setting; any other refusal is a failure. */
export function RefusalLine({ error, subject }: { error: unknown; subject: SettingsSubject }) {
  const warning = error instanceof NotAppliedError && !error.governance;
  return (
    <Alert
      role={warning ? "status" : "alert"}
      state={warning ? "warning" : "danger"}
      text={refusalWords(error, subject)}
    />
  );
}

/**
 * A dry run's answer and its confirm: the counts (or `line` in their place), then Confirm,
 * which sends the dry run's hash. A subject that changed since the dry run refuses the
 * confirm; the step then says so and offers the dry run again in place of Confirm. Cancel
 * sends nothing. `nothing`: the dry run found nothing to change, and Confirm stays disabled.
 * `locked`: a save is out, and Confirm and the dry run wait for it.
 */
export function DryRunConfirm({
  subject,
  preview,
  line,
  nothing = false,
  locked = false,
  confirm,
  rerun,
  cancel,
}: {
  subject: SettingsSubject;
  preview: Preview;
  line?: string;
  nothing?: boolean;
  locked?: boolean;
  /** Sends the change with the dry run's hash; the step closes when it resolves. */
  confirm: (hash: string) => Promise<void>;
  /** Runs the dry run again, answering a new preview. */
  rerun: () => Promise<void>;
  cancel: () => void;
}) {
  const [busy, setBusy] = useState<"confirm" | "rerun" | null>(null);
  const [changed, setChanged] = useState(false);
  const [error, setError] = useState<unknown>(null);

  const run = async (what: "confirm" | "rerun") => {
    if (locked) return;
    setBusy(what);
    setError(null);
    try {
      if (what === "rerun") {
        await rerun();
        setChanged(false);
      } else await confirm(preview.hash);
    } catch (e) {
      if (what === "confirm" && previewChanged(e)) setChanged(true);
      else setError(e);
    } finally {
      setBusy(null);
    }
  };

  return (
    <fieldset aria-label="Dry run" className="m-0 min-w-0 space-y-2 rounded border border-border p-3">
      {changed ? (
        <Alert role="alert" state="warning" text={previewChangedLine(subject)} />
      ) : line ? (
        <p className="m-0 text-sm">{line}</p>
      ) : (
        <ul className="m-0 list-none space-y-0.5 p-0 text-sm">
          {preview.counts.map(({ key, n }) => (
            <li key={key}>
              {countWords(key)}: <span className="tabular">{fmtInt(n)}</span>
            </li>
          ))}
        </ul>
      )}
      {error !== null && <RefusalLine error={error} subject={subject} />}
      <div className="flex gap-2">
        {changed ? (
          <BusyButton
            type="primary"
            htmlType="button"
            busy={busy === "rerun"}
            aria-disabled={locked || undefined}
            onClick={() => void run("rerun")}
          >
            Dry run
          </BusyButton>
        ) : (
          <BusyButton
            type="primary"
            htmlType="button"
            busy={busy === "confirm"}
            aria-disabled={nothing || locked || undefined}
            onClick={() => {
              if (!nothing) void run("confirm");
            }}
          >
            Confirm
          </BusyButton>
        )}
        <Button type="secondary" htmlType="button" disabled={busy !== null} onClick={cancel}>
          Cancel
        </Button>
      </div>
    </fieldset>
  );
}
