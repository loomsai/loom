/**
 * Confirm the notice of a Slack source's channels that wait for it: the notice with Copy
 * notice and the person's statement that they posted it in each chosen channel, the
 * chosen channels, and Confirm, which sends them in batches of at most
 * MAX_CONFIRM_CHANNELS, one after another, each naming the notice's SHA-256. A notice that
 * changed stops before the next batch and shows the new text; a channel another admin
 * confirmed meanwhile leaves the selection, and the rest stay chosen.
 */
import { useEffect, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { updateKnowledgeSource } from "../api/knowledgeSources";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { listTimeTitle } from "../lib/format";
import { useMounted } from "../lib/hooks";
import {
  CHANNEL_PAGE,
  channelLabel,
  channelName,
  MAX_CONFIRM_CHANNELS,
  SETTLE_WITHOUT_READING,
  SOURCE_FIELD_LABELS,
  type KnowledgeSourceChannel,
} from "../lib/knowledgeSources";
import { requireApplied } from "../lib/notApplied";
import { sha256Hex } from "../lib/sha256";
import { useStore } from "../lib/state";
import { SlackAttestation } from "./SlackNotice";
import { CancelButton, DialogFrame, ErrorNote } from "./TaskDialogFrame";

/** The line shown while a batch is in flight. */
export function batchLine(batch: number, of: number): string {
  return `Confirming batch ${batch} of ${of}`;
}

/** A refusal with its reason, as the confirmation answers one. */
function refusedFor(e: unknown, reason: string): e is ApiError {
  return e instanceof ApiError && e.code === "BAD_CONFIG" && e.detail.reason === reason;
}

/** The ids of a refusal's `channels`, which name the channels no longer waiting. */
function namedIds(e: ApiError): string[] {
  const listed = Array.isArray(e.detail.channels) ? e.detail.channels : [];
  return listed.flatMap((c) => (c && typeof c === "object" && "id" in c ? [String(c.id)] : []));
}

export function ConfirmChannelsDialog({
  org,
  namespace,
  source,
  notice,
  days,
  channels,
  onChanged,
  onClose,
  onCloseAutoFocus,
}: {
  org: string;
  namespace: string;
  /** The source's name. */
  source: string;
  /** The notice as the source's details answered it. */
  notice: string;
  /** The source's days of earlier threads, as the statement words them. */
  days: number;
  /** The chosen channels, the longest waiting first. */
  channels: KnowledgeSourceChannel[];
  /** The server confirmed channels, or found some no longer waiting: the details are read
   *  again. Called once a run ends. */
  onChanged: () => void;
  onClose: () => void;
  onCloseAutoFocus?: (e: Event) => void;
}) {
  const mounted = useMounted();
  const expired = useStore((s) => s.sessionExpired);
  const [shown, setShown] = useState(notice);
  const [ticked, setTicked] = useState(false);
  const [remaining, setRemaining] = useState(channels);
  const [page, setPage] = useState(0);
  // The batch in flight, and what each batch of the last run answered.
  const [progress, setProgress] = useState<{ batch: number; of: number } | null>(null);
  const [outcomes, setOutcomes] = useState<string[]>([]);
  const [changedNotice, setChangedNotice] = useState(false);
  // The closing line of a run whose every batch was confirmed.
  const [summary, setSummary] = useState<string | null>(null);
  const running = useRef(false);
  // Chosen channels that left the selection because they no longer waited, over every run.
  const dropped = useRef(0);
  const pages = Math.max(1, Math.ceil(remaining.length / CHANNEL_PAGE));
  useEffect(() => {
    if (page >= pages) setPage(pages - 1);
  }, [page, pages]);
  const listed = remaining.slice(page * CHANNEL_PAGE, (page + 1) * CHANNEL_PAGE);
  const done = remaining.length === 0;

  const confirm = async () => {
    if (running.current || expired || !ticked || !shown || done) return;
    running.current = true;
    setOutcomes([]);
    setChangedNotice(false);
    setSummary(null);
    let left = remaining;
    const ids = left.map((c) => c.id);
    const batches: string[][] = [];
    for (let i = 0; i < ids.length; i += MAX_CONFIRM_CHANNELS) batches.push(ids.slice(i, i + MAX_CONFIRM_CHANNELS));
    let changed = false;
    // The notice the person posted, as a confirmation names it: a notice changed since is
    // refused rather than confirmed unseen.
    const digest = sha256Hex(shown);
    try {
      for (const [index, batch] of batches.entries()) {
        const at = `Batch ${index + 1} of ${batches.length}`;
        setProgress({ batch: index + 1, of: batches.length });
        try {
          const body = { confirm_channels: batch, members_notified: true, expected_notice_sha256: digest };
          const out = await updateKnowledgeSource({ org, namespace }, source, body);
          requireApplied("knowledge.source.update", out, Object.keys(body), { labels: SOURCE_FIELD_LABELS });
          const confirmed = new Set(out.confirmed ?? batch);
          changed = true;
          if (!mounted.current) return;
          left = left.filter((c) => !confirmed.has(c.id));
          setRemaining(left);
          setOutcomes((lines) => [...lines, `${at}: ${confirmed.size} confirmed.`]);
        } catch (e) {
          if (!mounted.current) return;
          if (refusedFor(e, "notice_changed")) {
            // Nothing of this batch was written: the person posts the new text first.
            setShown(typeof e.detail.notice === "string" ? e.detail.notice : "");
            setTicked(false);
            setChangedNotice(true);
            setOutcomes((lines) => [
              ...lines,
              `${at}: the notice changed. Post the new notice, then confirm the rest.`,
            ]);
          } else if (refusedFor(e, "not_pending")) {
            const stale = new Set(namedIds(e));
            changed = true;
            const before = left.length;
            left = left.filter((c) => !stale.has(c.id));
            dropped.current += before - left.length;
            setRemaining(left);
            const next = left.length > 0 ? "Confirm the rest again." : "Nothing is left to confirm.";
            setOutcomes((lines) => [
              ...lines,
              `${at}: ${stale.size} no longer ${stale.size === 1 ? "waits" : "wait"} for the notice. ${next}`,
            ]);
          } else {
            setOutcomes((lines) => [...lines, `${at}: ${humanizeError(e, { bare: true })}`]);
          }
          return;
        }
      }
      if (mounted.current && left.length === 0)
        setSummary(
          dropped.current === 0
            ? "Every chosen channel is confirmed."
            : "Every chosen channel still waiting is confirmed.",
        );
    } finally {
      running.current = false;
      if (mounted.current) setProgress(null);
      if (changed) onChanged();
    }
  };

  const busy = progress !== null;
  return (
    <DialogFrame
      open
      layer="confirm"
      width={620}
      onOpenChange={(open) => {
        // A batch in flight finishes before the dialog closes: Escape waits for it.
        if (!open && !busy) onClose();
      }}
      onCloseAutoFocus={onCloseAutoFocus}
      title="Confirm channels"
      description={`Post the notice in each channel below, then confirm: Loom reads each confirmed channel of ${source} from now.`}
      footer={
        done ? (
          <Button type="primary" htmlType="button" onClick={onClose}>
            Done
          </Button>
        ) : (
          <>
            <CancelButton disabled={busy} />
            <Button
              type="primary"
              htmlType="button"
              loading={busy}
              disabled={busy || expired || !ticked || !shown}
              onClick={() => void confirm()}
            >
              {remaining.length === 1 ? "Confirm 1 channel" : `Confirm ${remaining.length} channels`}
            </Button>
          </>
        )
      }
    >
      {expired && <ErrorNote>Your session ended: sign in again to confirm these channels.</ErrorNote>}
      {!done && (
        <>
          {changedNotice && (
            <p className="text-sm" role="status">
              The notice changed. Post the new text in each channel, then tick the box again.
            </p>
          )}
          <SlackAttestation
            notice={shown}
            names={remaining.map(channelName)}
            days={days}
            checked={ticked}
            onChange={setTicked}
            disabled={busy}
          />
          <section aria-label="Channels to confirm" className="space-y-1 text-sm">
            <ul className="divide-y divide-border">
              {listed.map((c) => (
                <li key={c.id} className="py-1">
                  <span className="break-words">{channelLabel(c)}</span>
                  {c.pending_since && (
                    <span className="text-xs text-text-muted"> · waiting since {listTimeTitle(c.pending_since)}</span>
                  )}
                </li>
              ))}
            </ul>
            {pages > 1 && (
              <nav aria-label="Pages of channels to confirm" className="flex items-center gap-2 text-xs">
                <Button
                  type="secondary"
                  htmlType="button"
                  disabled={page === 0}
                  onClick={() => setPage((p) => Math.max(0, p - 1))}
                >
                  Previous
                </Button>
                <span>
                  Page {page + 1} of {pages}
                </span>
                <Button
                  type="secondary"
                  htmlType="button"
                  disabled={page >= pages - 1}
                  onClick={() => setPage((p) => Math.min(pages - 1, p + 1))}
                >
                  Next
                </Button>
              </nav>
            )}
            <p className="text-xs text-text-muted">{SETTLE_WITHOUT_READING}</p>
          </section>
        </>
      )}
      {(busy || outcomes.length > 0) && (
        <div role="status" className="space-y-0.5 text-sm">
          {progress && <p>{batchLine(progress.batch, progress.of)}</p>}
          {outcomes.map((line) => (
            <p key={line}>{line}</p>
          ))}
          {summary && <p>{summary}</p>}
        </div>
      )}
    </DialogFrame>
  );
}
