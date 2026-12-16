import { revealInvisible } from "../../lib/invisibleChars";

/** `text` with each character that renders as nothing shown as a highlighted escape chip,
 *  never as the character itself; a screen reader names the chip (an image, as a `mark`
 *  takes no label). */
export function RevealedText({ text }: { text: string }) {
  return (
    <>
      {revealInvisible(text).map((part, i) =>
        typeof part === "string" ? (
          part
        ) : (
          <mark
            key={i}
            className="invisible-char rounded-sm bg-warning/20 px-0.5 text-warning"
            role="img"
            aria-label={`invisible character ${part.codepoint}`}
            title={`invisible character ${part.codepoint}`}
          >
            ⟨{part.codepoint}⟩
          </mark>
        ),
      )}
    </>
  );
}
