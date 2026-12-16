import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import type { CheckStateOut } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";

/** The states that leave marks behind the code: drawn in the warning tone. */
const BEHIND = new Set<CheckStateOut["state"]>(["failing", "behind", "not_checked"]);

export interface CheckStateLineProps {
  checks: readonly CheckStateOut[];
  /** Turns repository documents on for a check whose repository has them off, or null for
   *  one the person does not administer. */
  enable?: (check: CheckStateOut) => (() => void) | null;
}

/** What was checked: one line per repository, its `note` as the server words it (the only
 *  wording of a check state), with Turn on repository documents for an administrator of a
 *  repository whose documents are off. */
export function CheckStateLine({ checks, enable }: CheckStateLineProps) {
  const shown = checks.filter((c) => c.note);
  if (shown.length === 0) return null;
  return (
    <ul className="m-0 list-none space-y-1 p-0 text-xs">
      {shown.map((c) => {
        const warn = BEHIND.has(c.state);
        const turnOn = c.documents_off ? (enable?.(c) ?? null) : null;
        return (
          <li key={c.repo} className="flex flex-wrap items-center gap-2">
            <Icon
              name={warn ? "warning" : "check-in-circle"}
              size="xs"
              color={warn ? "var(--color-warn)" : undefined}
              aria-hidden="true"
              className="shrink-0"
            />
            <span className={warn ? "text-text" : "text-text-muted"}>{c.note}</span>
            {turnOn && (
              <Button type="secondary" htmlType="button" onClick={turnOn}>
                {docsText("ui.repo.enable")}
              </Button>
            )}
          </li>
        );
      })}
    </ul>
  );
}
