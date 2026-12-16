import { useState, type CSSProperties } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TipTarget } from "./TipTarget";
import { useClamped } from "./useClamped";

/**
 * TextClamp — n lines of text with the full text always reachable. A silent ellipsis on
 * load-bearing text is a defect; this component makes the caller say how the rest is
 * reached:
 *
 * - `reach="tooltip"`: when the text is clamped, it is a `TipTarget`: focusable,
 *   and the full text opens as a tooltip on hover and on focus.
 * - `reach="expand"`: when clamped, a "Show more" button follows; it
 *   toggles the clamp and says so (`aria-expanded`).
 * - `reach="parent"`: the caller's ancestor reaches the text (a row
 *   button that opens the record, itself wrapped in `Tip`); nothing is
 *   added here. Use it only inside an interactive parent.
 *
 * Clamping is measured (`scrollHeight`/`scrollWidth` against the box) and
 * re-measured on resize, so a text that fits carries no tooltip, no
 * tab stop and no button. `max` cuts the displayed characters (the full
 * text still goes to the tooltip) so a 4 KB body never lays out.
 */
export interface TextClampProps {
  text: string;
  lines?: number;
  max?: number;
  reach: "tooltip" | "expand" | "parent";
  mono?: boolean;
  className?: string;
}

function clampStyle(lines: number): CSSProperties {
  if (lines <= 1) return { overflow: "hidden", textOverflow: "ellipsis", whiteSpace: "nowrap" };
  return {
    display: "-webkit-box",
    WebkitLineClamp: lines,
    WebkitBoxOrient: "vertical",
    overflow: "hidden",
    overflowWrap: "anywhere",
  };
}

export function TextClamp({ text, lines = 1, max, reach, mono = false, className = "" }: TextClampProps) {
  const [el, setEl] = useState<HTMLSpanElement | null>(null);
  const [expanded, setExpanded] = useState(false);
  const cut = max !== undefined && text.length > max;
  const shown = cut ? `${text.slice(0, max).trimEnd()}…` : text;
  const overflowing = useClamped(expanded ? null : el, `${lines}:${shown}`);

  const clamped = !expanded && (overflowing || cut);
  const cls = `block ${mono ? "font-mono" : ""} ${className}`;

  if (reach === "expand") {
    return (
      <>
        <span ref={setEl} className={cls} style={expanded ? undefined : clampStyle(lines)}>
          {expanded ? text : shown}
        </span>
        {(clamped || expanded) && (
          <Button
            type="empty"
            htmlType="button"
            aria-expanded={expanded}
            onClick={() => setExpanded((v) => !v)}
            className="mt-0.5"
          >
            {expanded ? "Show less" : "Show more"}
          </Button>
        )}
      </>
    );
  }
  if (reach === "tooltip") {
    // One element whether or not the text is cut off, so a resize that changes it keeps
    // the focus; the tip and the tab stop come with the cut.
    return (
      <TipTarget ref={setEl} tip={text} disabled={!clamped} className={`${cls} rounded-sm`} style={clampStyle(lines)}>
        {shown}
      </TipTarget>
    );
  }
  return (
    <span ref={setEl} className={cls} style={clampStyle(lines)}>
      {shown}
    </span>
  );
}
