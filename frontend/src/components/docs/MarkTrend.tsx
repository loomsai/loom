import { useId, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import type { MarkTrendDay } from "../../api/knowledge";
import { docsText } from "../../lib/docsText";
import { utcDay } from "../../lib/format";

/** The open marks of each day as a line; the days, with the marks raised and cleared, in a
 *  table a person opens (the line is drawn for the eye, the table is what is read). */
export function MarkTrend({ days }: { days: readonly MarkTrendDay[] }) {
  const [table, setTable] = useState(false);
  const tableId = useId();
  if (days.length === 0) return null;
  const top = Math.max(1, ...days.map((d) => d.open));
  const step = days.length > 1 ? 100 / (days.length - 1) : 0;
  const y = (open: number) => (40 - (open / top) * 38).toFixed(2);
  // One day is a flat line across.
  const points =
    days.length > 1
      ? days.map((d, i) => `${(i * step).toFixed(2)},${y(d.open)}`).join(" ")
      : `0,${y(days[0].open)} 100,${y(days[0].open)}`;
  return (
    <div className="space-y-1 text-xs">
      <div className="flex items-center gap-2">
        <span className="text-text-muted">{docsText("ui.trend.title")}</span>
        <Button
          type="empty"
          htmlType="button"
          aria-expanded={table}
          aria-controls={tableId}
          onClick={() => setTable((v) => !v)}
        >
          {docsText("ui.trend.table")}
        </Button>
      </div>
      <svg viewBox="0 0 100 40" preserveAspectRatio="none" className="h-10 w-full max-w-xs" aria-hidden="true">
        <polyline
          points={points}
          fill="none"
          stroke="var(--color-accent)"
          strokeWidth="1.5"
          vectorEffect="non-scaling-stroke"
        />
      </svg>
      <div id={tableId} hidden={!table}>
        <table className="tabular text-left">
          <caption className="sr-only">{docsText("ui.trend.title")}</caption>
          <thead>
            <tr>
              <th scope="col" className="pr-3 font-medium">
                {docsText("ui.trend.day")}
              </th>
              <th scope="col" className="pr-3 font-medium">
                {docsText("ui.trend.open")}
              </th>
              <th scope="col" className="pr-3 font-medium">
                {docsText("ui.trend.raised")}
              </th>
              <th scope="col" className="font-medium">
                {docsText("ui.trend.cleared")}
              </th>
            </tr>
          </thead>
          <tbody>
            {days.map((d) => (
              <tr key={d.day}>
                <th scope="row" className="pr-3 font-normal">
                  {utcDay(d.day)}
                </th>
                <td className="pr-3">{d.open}</td>
                <td className="pr-3">{d.raised}</td>
                <td>{d.cleared}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}
