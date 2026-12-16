// A board row's overlaps with other live runs on the same code: one as a badge that reads its
// sentence, several as a button that lists them.
import { memo } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Popover } from "@clickhouse/click-ui/Popover";
import type { Overlap } from "../../api";
import { PopoverTrigger } from "../../components/ui/Menu";
import { overlapSentence } from "../../lib/runWords";

// A count of overlaps, never of runs: one run can overlap on several files, and a hidden
// overlap names no run.
export const overlapsLabel = (n: number) => `${n} overlaps`;

export const OverlapBadge = memo(function OverlapBadge({ overlaps }: { overlaps: readonly Overlap[] }) {
  if (overlaps.length === 0) return null;
  if (overlaps.length === 1) return <Badge size="sm" state="warning" text={overlapSentence(overlaps[0])} />;
  return (
    <Popover>
      <PopoverTrigger>
        <Button type="secondary" htmlType="button" iconLeft="warning" className="list-row-control">
          {overlapsLabel(overlaps.length)}
        </Button>
      </PopoverTrigger>
      <Popover.Content align="start" className="w-[min(420px,90vw)] text-sm">
        <ul className="space-y-1">
          {/* A hidden overlap names no run, so two can read alike: the place keys them. */}
          {overlaps.map((o, i) => (
            <li key={i}>{overlapSentence(o)}</li>
          ))}
        </ul>
      </Popover.Content>
    </Popover>
  );
});
