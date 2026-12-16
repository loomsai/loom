import { forwardRef, type MouseEvent } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import type { LegalHold } from "../api/legalHolds";
import { utcDay } from "../lib/format";
import { isModifiedClick } from "../lib/graphLink";
import { holdLink } from "../lib/legalHolds";
import { navigationHref, useStore } from "../lib/state";
import { Tip } from "./ui";

const holdNumber = (id: string) => Number(id.replace(/^H-/, "")) || 0;

/** The ids in number order: the first is the one the badge opens. */
export function orderedHolds(ids: readonly string[]): string[] {
  return [...ids].sort((a, b) => holdNumber(a) - holdNumber(b));
}

/** "H-7" or "H-7 and H-9" (three: "H-7, H-9 and H-12"). */
export function holdList(ids: readonly string[]): string {
  if (ids.length < 2) return ids[0] ?? "";
  return `${ids.slice(0, -1).join(", ")} and ${ids[ids.length - 1]}`;
}

/** The badge's accessible name: what holds the row, and which hold it opens. */
export function holdBadgeName(ids: readonly string[]): string {
  const ordered = orderedHolds(ids);
  return ordered.length === 1
    ? `On legal hold ${ordered[0]}, open the hold`
    : `On legal holds ${holdList(ordered)}, open ${ordered[0]}`;
}

/** The badge's tooltip, text only: "On legal hold H-7 since Dec 3, placed by ana@acme.com ·
 *  Matter 2026-14" when the page read the hold, "On legal hold H-7" until then; several
 *  holds: "On legal holds H-7 and H-9". */
export function holdTip(ids: readonly string[], hold?: LegalHold): string {
  const ordered = orderedHolds(ids);
  if (ordered.length !== 1) return `On legal holds ${holdList(ordered)}`;
  const lead = `On legal hold ${ordered[0]}`;
  if (!hold) return lead;
  const since = hold.placed_at ? ` since ${utcDay(hold.placed_at)}` : "";
  const by = hold.placed_by ? `, placed by ${hold.placed_by.replace(/^(human|process):/, "")}` : "";
  return `${lead}${since}${by}${hold.reason ? ` · ${hold.reason}` : ""}`;
}

/**
 * "Legal hold" on a held document or source: a link to its lowest-numbered hold in the
 * row's namespace. The badge is the link, not its tooltip, so a keyboard reaches it; in a
 * row (`inRow`) it takes no tab stop and the row menu carries **Open legal hold**.
 */
export const LegalHoldBadge = forwardRef<
  HTMLAnchorElement,
  {
    holdIds: readonly string[];
    namespace: string;
    inRow?: boolean;
    /** The page's read of the holds, by `<namespace>/<hold id>`, for the tooltip. */
    facts?: ReadonlyMap<string, LegalHold>;
  }
>(function LegalHoldBadge({ holdIds, namespace, inRow = false, facts }, ref) {
  const navigate = useStore((s) => s.navigate);
  const ordered = orderedHolds(holdIds);
  if (!ordered.length) return null;
  const link = holdLink({ hold_id: ordered[0], namespace });
  const tip = holdTip(ordered, facts?.get(`${namespace}/${ordered[0]}`));
  return (
    <Tip content={tip} describes={false}>
      <a
        ref={ref}
        href={navigationHref("admin:legal_holds", link.query)}
        aria-label={holdBadgeName(ordered)}
        tabIndex={inRow ? -1 : undefined}
        className="inline-flex shrink-0 rounded"
        onClick={(e: MouseEvent<HTMLAnchorElement>) => {
          e.stopPropagation();
          if (isModifiedClick(e)) return;
          e.preventDefault();
          navigate("admin:legal_holds", link);
        }}
      >
        <Badge text="Legal hold" state="warning" size="sm" />
      </a>
    </Tip>
  );
});
