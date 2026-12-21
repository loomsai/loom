import { Badge } from "@clickhouse/click-ui/Badge";
import { UNDECIDED_TIP } from "../../lib/format";
import { IconButton } from "../IconButton";

/** The Undecided badge (a decision's `proposed` stage), with what it means and how to
 *  decide it on an info button beside it. */
export function UndecidedBadge() {
  return (
    <span className="inline-flex items-center gap-0.5">
      <Badge size="sm" state="neutral" text="Undecided" />
      <IconButton icon="info-in-circle" size="sm" label="About undecided" tooltip={UNDECIDED_TIP} />
    </span>
  );
}
