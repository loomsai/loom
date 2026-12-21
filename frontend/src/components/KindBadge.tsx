import { Badge } from "@clickhouse/click-ui/Badge";
import type { KindState } from "../api/kinds";
import { kindLabel } from "../lib/kinds";

/** A list row's label when its kind state says it is no longer pursued: refuted, or set
 *  aside. Nothing for any other row, a row of no kind included. Inside a card's open button,
 *  as the card's other badges: hidden from the accessibility tree, its words read in the
 *  button's description. */
export function KindBadge({ state }: { state?: KindState }) {
  const label = kindLabel(state);
  if (!label) return null;
  return (
    <span className="inline-flex shrink-0">
      <Badge text={label.slice(1, -1)} state="warning" size="sm" aria-hidden="true" />
      <span className="sr-only">, {label}</span>
    </span>
  );
}
