// A disputed definition's state as a badge, and the one line the header search shows of a
// hit's guidance. Apart from `GuidanceLabel.tsx`: every page loads the header search, and
// the list of the other definitions is code only a search view shows.
import { memo } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import type { SearchHit } from "../api";
import { eventPhrase } from "../lib/eventPhrase";

/** What a dispute's state says of a definition. The words for definitions that both stand
 *  never say "disputed". */
export const BADGES = {
  suspected: <Badge text="Disputed" state="warning" size="sm" />,
  confirmed: <Badge text="Disagreement confirmed" state="warning" size="sm" />,
  alternatives: <Badge text="Alternatives" state="neutral" size="sm" />,
  allowed: <Badge text="Both apply" state="success" size="sm" />,
};

export type DisputeState = keyof typeof BADGES;

/** The state a hit's guidance shows, or null for none: the dispute was not read (`unknown`),
 *  the hit carries no object, or no other definition shares its name. A state this build
 *  does not know reads as disputed only while the dispute is unresolved. */
export function shownState(guidance: SearchHit["use_guidance"]): DisputeState | null {
  const detail = guidance?.definition_dispute;
  if (!guidance || !detail || guidance.dispute === "unknown") return null;
  if (detail.others.length === 0 && !detail.incomplete) return null;
  if (detail.state in BADGES) return detail.state as DisputeState;
  return guidance.dispute === "unresolved" ? "suspected" : null;
}

/** Whether a definition's name is disputed, as a badge and no control: a row shows it
 *  without the label. A memo: Click UI's Badge measures its text on every render. */
export const DisputeChip = memo(function DisputeChip({ hit }: { hit: SearchHit }) {
  const state = shownState(hit.use_guidance);
  return state && <span className="inline-flex align-middle">{BADGES[state]}</span>;
});

/** How the server suggests a hit is used, what makes it out of date (the PR, issue or
 *  branch and when, as the server's label words it) and, for a disputed definition, its
 *  state: one line with no control, so it fits inside an option button. */
export function SuggestedUse({ hit }: { hit: SearchHit }) {
  const guidance = hit.use_guidance;
  if (!guidance) return null;
  return (
    <span className="block text-xs text-text-muted">
      Suggested use: {guidance.next_step.replaceAll("_", " ")}
      {hit.event && ` · Out of date: ${eventPhrase(hit.event)}`} <DisputeChip hit={hit} />
    </span>
  );
}
