import { memo, useId, useState, type MouseEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Icon } from "@clickhouse/click-ui/Icon";
import { Link } from "@clickhouse/click-ui/Link";
import type { DefinitionDisputeDetail, SearchHit } from "../api";
import { isModifiedClick } from "../lib/graphLink";
import { navigationHref, useStore } from "../lib/state";
import { NameBadge } from "./AgentBadge";
import { BADGES, shownState, SuggestedUse, type DisputeState } from "./DisputeChip";

/** A dispute's state as its badge, in the chip's words. A state this build does not hold,
 *  and none (a server that tells none apart), read as disputed. */
export const DisputeStateBadge = memo(function DisputeStateBadge({ state }: { state: string | undefined }) {
  return BADGES[state !== undefined && state in BADGES ? (state as DisputeState) : "suspected"];
});

/** The team, the product and the period a definition declares it applies to, as one line; a
 *  key this build does not know is not shown, and a definition that declares none of the
 *  four reads "not declared". */
export const appliesTo = (
  scope: { team?: string; product?: string; effective_from?: string; effective_to?: string } | undefined,
) =>
  [
    scope?.team && `team ${scope.team}`,
    scope?.product && `product ${scope.product}`,
    scope?.effective_from && `from ${scope.effective_from}`,
    scope?.effective_to && `to ${scope.effective_to}`,
  ]
    .filter(Boolean)
    .join(" · ") || "not declared";

/** The line that closes the list of the other definitions, by the dispute's state. */
const CLOSING: Record<DisputeState, string> = {
  suspected: "None is preferred: show both, or ask which applies.",
  confirmed: "None is preferred: show both, or ask which applies.",
  alternatives: "These apply to different teams, products or periods.",
  allowed: "An admin recorded that both apply.",
};

/** The link to the Review queue's Definitions tab, filtered to one name: a plain click
 *  opens it here, a modified one (a new tab or window) is the browser's. */
export function DefinitionsTabLink({ term }: { term: string }) {
  const navigate = useStore((s) => s.navigate);
  const query = { tab: "definitions", term };
  return (
    <Link
      href={navigationHref("admin:review_queue", query)}
      size="sm"
      onClick={(e: MouseEvent) => {
        if (isModifiedClick(e)) return;
        e.preventDefault();
        navigate("admin:review_queue", { query });
      }}
    >
      Open in the Review queue
    </Link>
  );
}

/** The other definitions of a served definition's name, behind a toggle that starts
 *  closed: each as data with its own writer, in the order served, none marked as right. */
function OtherDefinitions({ detail, closing }: { detail: DefinitionDisputeDetail; closing: string }) {
  const [open, setOpen] = useState(false);
  const panel = useId();
  return (
    <div>
      <Button type="empty" htmlType="button" aria-expanded={open} aria-controls={panel} onClick={() => setOpen(!open)}>
        Other definitions ({detail.others.length})
        <Icon name={open ? "chevron-down" : "chevron-right"} size="sm" aria-hidden="true" />
      </Button>
      <div id={panel} hidden={!open} className="mt-1 flex flex-col gap-2">
        <p>This definition applies to: {appliesTo(detail.applies_to)}</p>
        <ul className="flex flex-col gap-2">
          {detail.others.map((other) => (
            <li key={other.memory_key} className="flex flex-col gap-1">
              <span className="flex flex-wrap items-center gap-2">
                <span className="font-mono wrap-anywhere">{other.memory_key}</span>
                {other.actor && <NameBadge name={other.actor} />}
              </span>
              <span>Applies to: {appliesTo(other.applies_to)}</span>
              {other.body === null ? (
                <span>Its text is not shown.</span>
              ) : (
                <span className="whitespace-pre-wrap wrap-anywhere text-text">{other.body}</span>
              )}
            </li>
          ))}
        </ul>
        <p>{closing}</p>
        {detail.incomplete && <p>This list may not be complete: a definition or part of its text is left out.</p>}
        <DefinitionsTabLink term={detail.names[0] ?? ""} />
      </div>
    </div>
  );
}

// The reason an out-of-date hit carries. `SuggestedUse` words its event in full.
const EVENT_REASON = "event_recheck_needed";

/** How the server suggests a hit is used, with its reasons. A disputed definition also
 *  shows its state and lists the other definitions of the name. The header search shows
 *  `SuggestedUse` alone: no control sits inside its option button. */
export function GuidanceLabel({ hit }: { hit: SearchHit }) {
  const guidance = hit.use_guidance;
  if (!guidance) return null;
  const state = shownState(guidance);
  const detail = guidance.definition_dispute;
  // The suggested use already says which event made the hit out of date, and when.
  const reasons = hit.event ? guidance.reasons.filter((reason) => reason !== EVENT_REASON) : guidance.reasons;
  return (
    <div className="text-xs text-text-muted">
      <SuggestedUse hit={hit} />
      {reasons.length > 0 && (
        <span className="block">{reasons.map((reason) => reason.replaceAll("_", " ")).join(", ")}</span>
      )}
      {state && detail && <OtherDefinitions detail={detail} closing={CLOSING[state]} />}
    </div>
  );
}
