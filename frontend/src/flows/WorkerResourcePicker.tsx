/**
 * Picking a worker source's resources from the person's own account: its listing, or a
 * search of it, as ids and titles with a checkbox each. The picker owns no selection: a tick
 * hands its dialog the picked ids with one added or removed, and the dialog's preview is
 * what proves the account can read them. Each read asks the source worker, so nothing is
 * read until the list is opened and a search is sent on Enter. The rows live in this
 * component's state: closing the list or the dialog drops them and ends a read in flight.
 */
import { useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { listWorkerResources, type WorkerAccountIds, type WorkerResource } from "../api/knowledgeSources";
import { Loading } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { DraftSearch } from "../components/ui/DraftSearch";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { useLastPageFocus } from "../lib/useLastPageFocus";
import { workerResourcesStatusWords } from "../lib/workerStatusWords";
import { ErrorNote } from "./TaskDialogFrame";

// The statuses that say the same call may answer a moment later.
const RETRIABLE = new Set(["overloaded", "timeout"]);

/** The page to read: the settled search text, "" for the listing, and the cursor the page
 *  before it answered, null for the first. A new object asks again, also for the same page. */
interface Ask {
  query: string;
  cursor: string | null;
}

/** How the last page read ended. */
interface End {
  next: string | null;
  complete: boolean;
}

const FIRST: Ask = { query: "", cursor: null };

/** `held` with the rows of `page` it does not hold yet: a tick is by id, so an id the
 *  server repeats is one row. */
function withPage(held: WorkerResource[], page: WorkerResource[]): WorkerResource[] {
  const seen = new Set(held.map((row) => row.id));
  const rows = [...held];
  for (const row of page) {
    if (seen.has(row.id)) continue;
    seen.add(row.id);
    rows.push(row);
  }
  return rows;
}

export function WorkerResourcePicker({
  org,
  namespace,
  account,
  picked,
  onChange,
  max,
  disabled = false,
}: {
  org: string;
  namespace: string;
  /** The person's own account the dialog previews with. */
  account: WorkerAccountIds;
  /** The dialog's selection; ids no row shows stay in it. */
  picked: string[];
  onChange: (ids: string[]) => void;
  /** The most ids a selection names. */
  max: number;
  /** The dialog is checking or saving the selection: no tick changes it. */
  disabled?: boolean;
}) {
  const panelId = useId();
  const rowId = useId();
  const [open, setOpen] = useState(false);
  // This server knows no listing: the list closes and is not offered again in this dialog.
  const [absent, setAbsent] = useState(false);
  const [ask, setAsk] = useState<Ask>(FIRST);
  const [rows, setRows] = useState<WorkerResource[]>([]);
  // Null until a page of the current search is read.
  const [end, setEnd] = useState<End | null>(null);
  const [reading, setReading] = useState(false);
  const [said, setSaid] = useState<{ words: string; retry: boolean } | null>(null);
  const [error, setError] = useState("");
  const search = useRef<HTMLInputElement>(null);
  const list = useRef<HTMLUListElement>(null);
  const { workerId, profileDigest, connectionId } = account;

  // A new search, a closed list and a closed dialog each end the read in flight, and its
  // answer, should it still arrive, is dropped.
  useAbortableEffect(
    async (signal, live) => {
      if (!open) return;
      setReading(true);
      setSaid(null);
      setError("");
      try {
        const out = await listWorkerResources(
          { org, namespace },
          { workerId, profileDigest, connectionId },
          { ...ask, signal },
        );
        if (!live()) return;
        if (out.status !== "ok") {
          const retry = RETRIABLE.has(out.status);
          // A busy worker may answer the same page a moment later, so the rows read so far
          // stay for it. Any other refusal ends the listing: no row is shown under it.
          if (!retry) {
            setRows([]);
            setEnd(null);
          }
          setSaid({ words: workerResourcesStatusWords(out.status, ask.query !== ""), retry });
          return;
        }
        setRows((held) => withPage(ask.cursor === null ? [] : held, out.items));
        setEnd({ next: out.next_cursor || null, complete: out.complete === true });
      } catch (e) {
        if (!live()) return;
        if (isOpAbsent(e)) {
          setAbsent(true);
          setOpen(false);
        } else setError(humanizeError(e, { read: true }));
      } finally {
        if (live()) setReading(false);
      }
    },
    [open, org, namespace, workerId, profileDigest, connectionId, ask],
  );

  const more = !!end?.next;
  // A page that was refused or failed removes Show more, as the last page does.
  const offersMore = more && !said && !error;
  const markShown = useLastPageFocus({
    loading: reading,
    more: offersMore,
    rows: () =>
      Array.from(list.current?.querySelectorAll<HTMLElement>('[role="checkbox"]') ?? []).map((box, n) => [
        rows[n]?.id ?? "",
        box,
      ]),
    fallback: () => search.current,
  });

  if (absent) return null;

  const start = (query: string) => {
    setRows([]);
    setEnd(null);
    setAsk({ query, cursor: null });
  };
  const toggle = () => {
    // Opening reads the listing; closing keeps nothing of what was read.
    start("");
    setSaid(null);
    setError("");
    setReading(false);
    setOpen(!open);
  };
  const full = picked.length >= max;
  const answered = !reading && !said && !error && end !== null;

  return (
    <div className="space-y-2">
      <Button
        type="secondary"
        htmlType="button"
        iconRight={open ? "chevron-up" : "chevron-down"}
        aria-expanded={open}
        aria-controls={panelId}
        onClick={toggle}
      >
        Pick from a list
      </Button>
      {open && (
        <div id={panelId} className="space-y-2">
          <DraftSearch
            ref={search}
            settle="enter"
            onSearch={(text) => start(text.trim())}
            placeholder="Search this account"
            aria-label="Search this account's resources"
          />
          {full && <p className="m-0 text-xs text-text-muted">A source reads at most {max} resources.</p>}
          {rows.length > 0 && (
            <ul
              ref={list}
              aria-label="Resources of this account"
              aria-busy={reading || undefined}
              className="max-h-64 space-y-2 overflow-y-auto p-1"
            >
              {rows.map((row, n) => {
                const ticked = picked.includes(row.id);
                const idLine = `${rowId}-${n}`;
                // The source worker answers a resource that has no title with its id as the title.
                const titled = row.title !== "" && row.title !== row.id;
                return (
                  <li key={row.id}>
                    <Checkbox
                      label={titled ? row.title : row.id}
                      checked={ticked}
                      disabled={disabled || (full && !ticked)}
                      aria-describedby={titled ? idLine : undefined}
                      onCheckedChange={(checked) =>
                        onChange(checked === true ? [...picked, row.id] : picked.filter((id) => id !== row.id))
                      }
                    />
                    {titled && (
                      <code id={idLine} className="ml-6 block break-all font-mono text-xs text-text-muted">
                        {row.id}
                      </code>
                    )}
                  </li>
                );
              })}
            </ul>
          )}
          {reading && <Loading layout="inline" label="Loading resources" />}
          {said && (
            <p role="status" className="m-0 text-sm text-text-muted">
              {said.words}
            </p>
          )}
          {error && <ErrorNote>{error}</ErrorNote>}
          {(said?.retry || error) && (
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => {
                // The button leaves with the answer it repeats: the search box takes the focus.
                search.current?.focus();
                // The same page again: a new object asks for it.
                setAsk({ ...ask });
              }}
            >
              Try again
            </Button>
          )}
          {answered && rows.length === 0 && (
            <p className="m-0 text-sm text-text-muted">
              {ask.query ? "No resource matches." : "This account lists no resources."}
            </p>
          )}
          {offersMore && (
            <BusyButton
              type="secondary"
              htmlType="button"
              busy={reading}
              onClick={() => {
                markShown(rows.map((row) => row.id));
                // Busy from this render on: the mark waits for the read to end.
                setReading(true);
                setAsk({ query: ask.query, cursor: end?.next ?? null });
              }}
            >
              Show more
            </BusyButton>
          )}
          {/* Only a last page that says it is whole reads as the whole list. */}
          {answered && !more && !end?.complete && (
            <p className="m-0 text-xs text-text-muted">This list may not be everything.</p>
          )}
        </div>
      )}
    </div>
  );
}
