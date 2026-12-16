import { Badge } from "@clickhouse/click-ui/Badge";
import type { SearchHit } from "../api/search";
import { BADGE, settledHit, useSettleMemory, type HitRow } from "../lib/upstream";

/** A search hit's Upstream changed badge: a memory it rests on changed after it was written
 *  or last confirmed. A settle made here in the last 20 s hides it, as the read may lag. */
export function UpstreamBadge({ hit, row }: { hit: SearchHit; row: HitRow }) {
  useSettleMemory();
  const flag = hit.upstream_change;
  if (!hit.upstream_changed || (flag && settledHit(row, flag))) return null;
  return (
    <span className="inline-flex align-middle">
      <Badge text={BADGE} state="warning" size="sm" />
    </span>
  );
}
