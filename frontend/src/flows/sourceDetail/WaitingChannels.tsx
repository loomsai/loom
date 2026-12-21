import { lazy, Suspense, useEffect, useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { fmtInt, listTimeTitle } from "../../lib/format";
import {
  CHANNEL_PAGE,
  channelLabel,
  SETTLE_WITHOUT_READING,
  WAITING_HEADING,
  waitingChannels,
  waitingCountLine,
  type KnowledgeSourceDetail,
} from "../../lib/knowledgeSources";
import { SectionHeading } from "../../components/ui";

const ConfirmChannelsDialog = lazy(() =>
  import("../ConfirmChannelsDialog").then((m) => ({ default: m.ConfirmChannelsDialog })),
);

/** How many waiting channels are chosen. */
export function selectedLine(n: number): string {
  return `${fmtInt(n)} selected`;
}

/**
 * A Slack source's channels its follow item found that wait for their notice, for the
 * place's administrator: each with its id and since when it waits, a checkbox each, in
 * pages of CHANNEL_PAGE, with Select all over every page, how many are chosen and
 * Confirm…, which opens the notice and the statement. How to settle a channel without
 * reading it is said under the heading. The dialog outlives the list: a run that confirmed
 * every channel shows its outcome until Done.
 */
export function WaitingChannels({
  org,
  namespace,
  detail,
  expired,
  focusAfterId,
  onChanged,
}: {
  org: string;
  namespace: string;
  detail: KnowledgeSourceDetail;
  /** An ended session offers no Confirm… until sign-in. */
  expired: boolean;
  /** The element that takes the focus when the dialog closes and the list is gone. */
  focusAfterId: string;
  /** The server confirmed channels: the details are read again. */
  onChanged: () => void;
}) {
  const headingId = useId();
  const opener = useRef<HTMLButtonElement>(null);
  const waiting = waitingChannels(detail);
  const [page, setPage] = useState(0);
  const [chosen, setChosen] = useState<ReadonlySet<string>>(new Set());
  const [confirming, setConfirming] = useState(false);
  const pages = Math.max(1, Math.ceil(waiting.length / CHANNEL_PAGE));
  // A reload that leaves fewer channels keeps the page in range, and the choice to what
  // still waits.
  const ids = waiting.map((c) => c.id).join(" ");
  useEffect(() => {
    const still = new Set(ids.split(" "));
    setChosen((was) => new Set([...was].filter((id) => still.has(id))));
  }, [ids]);
  useEffect(() => {
    if (page >= pages) setPage(pages - 1);
  }, [page, pages]);
  const listed = waiting.slice(page * CHANNEL_PAGE, (page + 1) * CHANNEL_PAGE);
  const all = chosen.size === waiting.length;
  const toggle = (id: string) =>
    setChosen((was) => {
      const next = new Set(was);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  // Confirm… takes the focus back while it can be pressed. Once its channels are confirmed
  // it is disabled, or gone with the list, and a heading takes it.
  const focusBack = () => {
    const back = opener.current;
    const target =
      back && !back.disabled ? back : (document.getElementById(headingId) ?? document.getElementById(focusAfterId));
    target?.focus();
  };
  // The section and the dialog keep their places, so the dialog keeps its run when the
  // section leaves with the last waiting channel.
  return (
    <>
      {waiting.length > 0 && (
        <section aria-labelledby={headingId} className="space-y-2">
          <SectionHeading label={WAITING_HEADING} level={4} count={waiting.length} id={headingId} focusable />
          <p className="text-xs text-text-muted">
            Nothing of these channels is read until you post the source's notice in each and confirm it.{" "}
            {SETTLE_WITHOUT_READING}
          </p>
          <div className="flex flex-wrap items-center gap-3 text-sm">
            <Checkbox
              label={`Select all (${fmtInt(waiting.length)})`}
              checked={all ? true : chosen.size > 0 ? "indeterminate" : false}
              onCheckedChange={() => setChosen(all ? new Set() : new Set(waiting.map((c) => c.id)))}
            />
            <span role="status" className="text-xs text-text-muted">
              {selectedLine(chosen.size)}
            </span>
          </div>
          <ul className="divide-y divide-border text-sm">
            {listed.map((c) => (
              <li key={c.id} className="py-1.5">
                <Checkbox label={channelLabel(c)} checked={chosen.has(c.id)} onCheckedChange={() => toggle(c.id)} />
                {c.pending_since && (
                  <div className="pl-6 text-xs text-text-muted">Waiting since {listTimeTitle(c.pending_since)}</div>
                )}
              </li>
            ))}
          </ul>
          {pages > 1 && (
            <nav aria-label="Pages of waiting channels" className="flex items-center gap-2 text-xs">
              <Button type="secondary" htmlType="button" disabled={page === 0} onClick={() => setPage((p) => p - 1)}>
                Previous
              </Button>
              <span>
                Page {page + 1} of {pages}
              </span>
              <Button
                type="secondary"
                htmlType="button"
                disabled={page >= pages - 1}
                onClick={() => setPage((p) => p + 1)}
              >
                Next
              </Button>
            </nav>
          )}
          {!expired && (
            <Button
              ref={opener}
              type="primary"
              htmlType="button"
              disabled={chosen.size === 0}
              onClick={() => setConfirming(true)}
            >
              Confirm…
            </Button>
          )}
        </section>
      )}
      {confirming && (
        <Suspense fallback={null}>
          <ConfirmChannelsDialog
            org={org}
            namespace={namespace}
            source={detail.name}
            notice={detail.notice ?? ""}
            days={detail.backfill_days ?? 0}
            channels={waiting.filter((c) => chosen.has(c.id))}
            onChanged={onChanged}
            onClose={() => setConfirming(false)}
            onCloseAutoFocus={(e) => {
              e.preventDefault();
              focusBack();
            }}
          />
        </Suspense>
      )}
    </>
  );
}

/** What a reader below the place's administrator is shown of the waiting channels: their
 *  count alone, never a channel's name. */
export function WaitingCount({ detail }: { detail: KnowledgeSourceDetail }) {
  const n = detail.follow?.pending ?? waitingChannels(detail).length;
  if (detail.kind !== "slack" || n === 0) return null;
  return <p className="text-xs text-text-muted">{waitingCountLine(n)}</p>;
}
