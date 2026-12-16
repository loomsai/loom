import {
  forwardRef,
  useState,
  type ComponentPropsWithoutRef,
  type ReactElement,
  type ReactNode,
  type SyntheticEvent,
} from "react";
import { flushSync } from "react-dom";
import { Slot } from "@radix-ui/react-slot";
import { Tooltip } from "@clickhouse/click-ui/Tooltip";

/**
 * Tip — the one tooltip: Click UI's Tooltip with its arrow. The child is the trigger
 * (`asChild`), so it must be a focusable element or forward its ref; a tooltip that only
 * opens on hover is not reachable from the keyboard. Never a native `title`: it never
 * shows on touch or to keyboard focus.
 *
 * The open tooltip is the trigger's accessible description, unless it is the child's
 * `aria-label`, the child points `aria-describedby` at a description of its own, or
 * `describes` is false: a tooltip that repeats the name, or a reason the child points
 * at, is not read twice.
 *
 * Under the provider main.tsx mounts (tests get the same one from src/test/rtl.tsx). Its
 * layer comes from styles.css, which lifts every Radix popper over dialogs and toasts.
 */

export interface TipProps {
  content: ReactNode;
  children: ReactElement;
  side?: "top" | "right" | "bottom" | "left";
  /** Keep the tooltip shut, for callers that toggle it. The child stays mounted (and keeps
   *  its focus) either way. */
  disabled?: boolean;
  /** False when the child's name or its own description already says what the tooltip
   *  says. */
  describes?: boolean;
}

export function Tip({ content, children, side = "top", disabled = false, describes = true }: TipProps) {
  // Controlled for its whole life: Click UI's `disabled` alone would switch Radix between
  // controlled and uncontrolled, and Radix would keep an open state from before the switch.
  // While off, the hover and focus that open it never reach Radix: an open Radix cannot show
  // would still make the next tip skip its delay. Each change renders at once, because
  // Radix compares a close with the `open` it last rendered and drops it if that is false.
  const [open, setOpen] = useState(false);
  if (disabled && open) setOpen(false); // an open state from before it was turned off
  const own = children.props as { "aria-label"?: unknown; "aria-describedby"?: string };
  return (
    <Tooltip open={open} onOpenChange={(next) => flushSync(() => setOpen(next))}>
      <Tooltip.Trigger asChild>
        <Trigger
          quiet={!describes || own["aria-label"] === content || own["aria-describedby"]}
          {...(disabled && { onPointerMove: skipRadix, onFocus: skipRadix })}
        >
          {children}
        </Trigger>
      </Tooltip.Trigger>
      <Tooltip.Content side={side} collisionPadding={8} maxWidth="320px" showArrow>
        {content}
      </Tooltip.Content>
    </Tooltip>
  );
}

// Radix hands the trigger the open content's id, and its Slot joins that to the child's
// own `aria-describedby` rather than letting the child's replace it: a quiet trigger
// drops the id.
const Trigger = forwardRef<
  HTMLElement,
  ComponentPropsWithoutRef<typeof Slot> & { quiet: boolean | string | undefined }
>(({ quiet, ...props }, ref) => <Slot {...props} ref={ref} {...(quiet && { "aria-describedby": undefined })} />);

// Radix's trigger handlers skip an event the child already marked as handled.
function skipRadix(event: SyntheticEvent) {
  event.preventDefault();
}
