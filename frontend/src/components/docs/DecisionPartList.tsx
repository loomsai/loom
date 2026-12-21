import { useState } from "react";
import { flushSync } from "react-dom";
import { Button } from "@clickhouse/click-ui/Button";
import type { MarkOut } from "../../api/knowledge";
import { decisionConfirm, decisionKindWords, decisionParts } from "../../lib/decisionParts";
import { docsCount, docsText } from "../../lib/docsText";
import { truncate } from "../../lib/format";
import { openParts } from "../../lib/trust";
import { PageLink } from "../PageLink";
import { Unavailable } from "../ui";

/** How many parts a callout names before "+N more". */
export const PARTS_SHOWN = 2;

/** Where a part line cuts a scenario; the whole one is its title and its screen-reader text. */
const CUT = 40;

/**
 * A decision mark's open parts as the reader may see them (`decisionParts`), one way for
 * the callout and the repository card's decision group: the readable parts with their kind
 * words and Open decision links, two shown and Show all for the rest; one count line for
 * the unreadable parts, then the mark's `cannot_check_note`; for unread parts, the retry
 * line with its Retry button. An unreadable or unread part has no line, link or kind.
 */
export function DecisionPartList({
  mark,
  id,
  onRetry,
}: {
  mark: MarkOut;
  /** The list's id, which Show all names in `aria-controls`; unique on the page. */
  id: string;
  /** Reads the mark again after a failed decision read (the Retry button). */
  onRetry: () => void;
}) {
  const [all, setAll] = useState(false);
  const { readable, unreadable, unread } = decisionParts(openParts(mark));
  const shown = all ? readable : readable.slice(0, PARTS_SHOWN);
  // The parts revealed take Show all's place, so the focus goes to the first one's link.
  const showAll = () => {
    flushSync(() => setAll(true));
    document.getElementById(id)?.querySelectorAll("a")[PARTS_SHOWN]?.focus();
  };
  return (
    <>
      {readable.length > 0 && (
        <ul id={id} className="m-0 list-none space-y-1 p-0">
          {shown.map(({ key, decision: d }) => {
            const scenario = d.scenario ?? "";
            return (
              <li key={key} className="flex flex-wrap items-center gap-x-2">
                <span aria-hidden="true" title={`${scenario} ${decisionKindWords(d)}`}>
                  {truncate(scenario, CUT)} {decisionKindWords(d, CUT)}
                </span>
                <span className="sr-only">
                  {scenario} {decisionKindWords(d)}
                </span>
                <PageLink
                  view="memories"
                  query={{ memory: d.key ?? "" }}
                  namespace={d.namespace ?? ""}
                  mono={false}
                  label={docsText("ui.callout.open_decision", { scenario })}
                >
                  {docsText("ui.callout.open_decision", { scenario: truncate(scenario, CUT) })}
                </PageLink>
              </li>
            );
          })}
          {shown.length < readable.length && (
            <li className="flex flex-wrap items-center gap-x-2">
              <span>{docsText("ui.callout.more", { n: String(readable.length - PARTS_SHOWN) })}</span>
              <Button type="empty" htmlType="button" aria-expanded={false} aria-controls={id} onClick={showAll}>
                {docsText("ui.callout.show_all")}
              </Button>
            </li>
          )}
        </ul>
      )}
      {unreadable.length > 0 && (
        <p className="m-0">
          {docsCount("ui.callout.unreadable_parts", unreadable.length)}
          {unread.length === 0 && mark.cannot_check_note ? ` ${mark.cannot_check_note}` : ""}
        </p>
      )}
      {unread.length > 0 && (
        <p className="m-0 flex flex-wrap items-center gap-2">
          <span>{docsText("ui.callout.decisions_unread")}</span>
          <Button type="secondary" htmlType="button" onClick={onRetry}>
            {docsText("ui.callout.retry")}
          </Button>
        </p>
      )}
    </>
  );
}

/**
 * Still accurate for a decision mark, by `decisionConfirm`, in the callout and the card's
 * decision group: the button, unavailable with `writeReason`, while a part is readable;
 * Loom's still-updating line with Retry while a read part is behind the version a 409
 * named; the button unavailable with the unread line while no part could be read; nothing
 * when the reader may read none of them.
 */
export function DecisionStillAccurate({
  mark,
  org,
  writeReason,
  onConfirm,
  onRetry,
}: {
  mark: MarkOut;
  org: string;
  writeReason: string | null;
  onConfirm: () => void;
  onRetry: () => void;
}) {
  const button = (
    <Button type="secondary" htmlType="button" onClick={onConfirm}>
      {docsText("ui.callout.still_accurate")}
    </Button>
  );
  switch (decisionConfirm(openParts(mark), org)) {
    case "offer":
      return <Unavailable reason={writeReason}>{button}</Unavailable>;
    case "updating":
      return (
        <span className="flex flex-wrap items-center gap-2">
          <span>{docsText("ui.callout.decision_updating")}</span>
          <Button type="secondary" htmlType="button" onClick={onRetry}>
            {docsText("ui.callout.retry")}
          </Button>
        </span>
      );
    case "unread":
      return <Unavailable reason={docsText("ui.callout.decisions_unread")}>{button}</Unavailable>;
    case "none":
      return null;
  }
}
