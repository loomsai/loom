import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";

type CopyState = "idle" | "copying" | "done" | "failed";

/** Starts the clipboard write inside the click, before the text is known: Safari refuses a
 *  write that starts after an `await`. Without `ClipboardItem`, the text is written once it
 *  arrives. */
function writeWhenReady(text: Promise<string>): Promise<void> {
  const clipboard = navigator.clipboard;
  if (typeof ClipboardItem === "undefined" || !clipboard.write) return text.then((t) => clipboard.writeText(t));
  const blob = text.then((t) => new Blob([t], { type: "text/plain" }));
  return clipboard.write([new ClipboardItem({ "text/plain": blob })]);
}

/** A copy button that answers in place: the label turns into a tick and
 *  "Copied" for two seconds, then returns. A toast at the bottom of the
 *  viewport would slide under the mint dialog, so the person could not tell whether the
 *  click had taken. Falls back to "Copy failed" when the clipboard refuses. Text that
 *  arrives later (a read) reads "Copying…" until it is written, and a click meanwhile is
 *  ignored. The button keeps its name; a polite live region beside it says each answer. */
export function CopyButton({
  text,
  label,
  copiedLabel = "Copied",
  className,
  ariaLabel,
  onCopy,
}: {
  /** The text to copy, or a function producing it, or a promise of it, at click time. */
  text: string | (() => string | Promise<string>);
  label: string;
  copiedLabel?: string;
  /** Placement only (margin, position); the look is Click UI's secondary button. */
  className?: string;
  ariaLabel?: string;
  /** Called once the copy settles: whether the text reached the clipboard. */
  onCopy?: (copied: boolean) => void;
}) {
  const [state, setState] = useState<CopyState>("idle");
  useEffect(() => {
    if (state === "idle" || state === "copying") return;
    const t = setTimeout(() => setState("idle"), 2000);
    return () => clearTimeout(t);
  }, [state]);
  const onClick = async () => {
    if (state === "copying") return;
    const value = typeof text === "function" ? text() : text;
    try {
      if (typeof value === "string") await navigator.clipboard.writeText(value);
      else {
        setState("copying");
        await writeWhenReady(value);
      }
      setState("done");
      onCopy?.(true);
    } catch {
      setState("failed");
      onCopy?.(false);
    }
  };
  const status = (
    {
      idle: "",
      copying: "Copying…",
      done: copiedLabel,
      failed: "Copy failed — select the text",
    } satisfies Record<CopyState, string>
  )[state];
  return (
    <>
      <Button
        type="secondary"
        htmlType="button"
        iconLeft={state === "done" ? "check" : state === "idle" ? "copy" : undefined}
        onClick={onClick}
        className={className ?? "absolute top-2 right-2"}
        aria-label={ariaLabel ?? label}
      >
        {status || label}
      </Button>
      <span className="sr-only" aria-live="polite">
        {status}
      </span>
    </>
  );
}
