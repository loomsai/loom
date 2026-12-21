import { useEffect, useState } from "react";
import type { Identity, MemoryDetail, MemoryHistoryEntry } from "../api";
import { getMemory, memoryHistory } from "../api";
import { errorLine } from "../lib/errorWords";
import { absoluteTime, formatValue, listTimeTitle } from "../lib/format";
import { versionLabel } from "../lib/pastTimeWords";
import { DiffView } from "./DiffView";
import { VERDICT_WORDS } from "./PastTimeControl";
import { Alert } from "./ui";

/** The record time of a version, to the microsecond: `until` of a history read that
 *  ends at that version. The version is epoch nanoseconds, past 2^53 as a number. */
export function versionInstant(version: string): string {
  const micros = BigInt(version) / 1000n;
  const whole = new Date(Number(micros / 1000000n) * 1000).toISOString().slice(0, 19);
  return `${whole}.${String(micros % 1000000n).padStart(6, "0")}Z`;
}

/** The older version first. */
function inOrder(versions: [string, string]): [string, string] {
  const [a, b] = versions;
  return BigInt(a) <= BigInt(b) ? [a, b] : [b, a];
}

interface Side {
  version: string;
  /** The version read by `memory.get` with `version`, under that read's guards. */
  read: MemoryDetail;
  /** The version's history row: who wrote it, its source and the period it stood for. */
  row: MemoryHistoryEntry | null;
}

type Compared = { state: "loading" } | { state: "failed"; message: string } | { state: "read"; sides: [Side, Side] };

/** Why a side shows no text, or null when its text is served. */
function marker(side: Side): string | null {
  const { read, row } = side;
  if (read.withheld || row?.withheld) return "The text matches a deletion and is not shown.";
  const verdict = read.verdict ?? (read.found ? "value" : "no_recorded_assertion");
  if (verdict === "value" && read.found) return null;
  if (row?.tombstoned_at) return "This version is a delete. It holds no text.";
  return VERDICT_WORDS[verdict] ?? `Nothing is served for this version (${verdict}).`;
}

type TimeWords = (time: string | null | undefined) => string;

function heldFor(row: MemoryHistoryEntry | null, at: TimeWords): string {
  if (!row?.held_for) return "";
  const { start, end } = row.held_for;
  return `held ${at(start)} to ${end ? at(end) : "now"}`;
}

/** Who wrote a version, when, from what source and how long it stood. A label that is the
 *  written time already says when. */
function header(side: Side, label: string, at: TimeWords): string {
  const { read, row } = side;
  const source = [row?.source_class, row?.source_trace].filter(Boolean).join(" ");
  const written = at(row?.written_at ?? read.recorded_at ?? null);
  return [label, row?.actor || read.actor || "", written === label ? "" : written, source, heldFor(row, at)]
    .filter(Boolean)
    .join(" · ");
}

/** A side's label: the list's own for a version it holds, else the recorded time of the
 *  history row read for it, else which of the two it is. */
function sideLabel(side: Side, listed: string | null, fallback: string): string {
  return listed ?? (side.row ? versionLabel(side.row, false) : fallback);
}

/**
 * Two versions of one memory side by side: for each, who wrote it, when, its source and the
 * period it stood for, then the difference of the two texts. Each text is read by its
 * version with `memory.get`, so a redacted, deleted or withheld version shows why it has
 * no text. A version the loaded history does not hold is read with a history period that
 * ends at it.
 */
export function RevisionCompare({
  identity,
  memoryKey,
  versions,
  rows,
  labelOf,
  utc = false,
}: {
  identity: Identity;
  memoryKey: string;
  versions: [string, string];
  /** The history rows already loaded, which name a version without a further read. */
  rows: MemoryHistoryEntry[];
  /** The label the history list shows for a version it holds. */
  labelOf: (version: string) => string | null;
  /** Times in UTC, as a list that prints UTC times does; unset, in the reader's zone, as the
   *  history list's labels are. */
  utc?: boolean;
}) {
  const [older, newer] = inOrder(versions);
  const [compared, setCompared] = useState<Compared>({ state: "loading" });
  const { org, namespace, agent, user_id, session_id } = identity;
  // A redaction of a compared version reads both again: its text leaves the screen.
  const scrubbed = [older, newer].map((v) => rows.find((r) => r.version_text === v)?.redacted_at ?? "").join(" ");
  useEffect(() => {
    let live = true;
    setCompared({ state: "loading" });
    const id = { org, namespace, agent, user_id, session_id };
    const side = async (version: string): Promise<Side> => {
      const loaded = rows.find((r) => r.version_text === version) ?? null;
      const [read, found] = await Promise.all([
        getMemory(id, memoryKey, { version }),
        loaded
          ? Promise.resolve(loaded)
          : // Two revisions: a judged retirement is stamped one above the version it
            // retires, inside the microsecond the period ends at, and is the newest by then.
            memoryHistory(id, memoryKey, 2, { until: versionInstant(version) }).then(
              // Neither is this version when the history leaves it out.
              (page) => page.rows.find((r) => r.version_text === version) ?? null,
            ),
      ]);
      return { version, read, row: found };
    };
    Promise.all([side(older), side(newer)])
      .then((sides) => {
        if (live) setCompared({ state: "read", sides });
      })
      .catch((err: unknown) => {
        if (live) setCompared({ state: "failed", message: errorLine(err, { read: true }) });
      });
    return () => {
      live = false;
    };
    // `rows` is left out: it is read when the versions or `scrubbed` change, and no other
    // re-read of the list reads the two versions again.
  }, [org, namespace, agent, user_id, session_id, memoryKey, older, newer, scrubbed]);

  if (compared.state === "loading") {
    return (
      <p role="status" className="text-sm text-text-muted">
        Reading the two versions
      </p>
    );
  }
  if (compared.state === "failed") return <Alert role="alert" state="danger" size="small" text={compared.message} />;
  const [before, after] = compared.sides;
  const labels = [
    sideLabel(before, labelOf(before.version), "earlier version"),
    sideLabel(after, labelOf(after.version), "later version"),
  ];
  const markers = [marker(before), marker(after)];
  return (
    <div className="space-y-2 rounded-md bg-surface-2 p-2" data-testid="revision-compare">
      {[before, after].map((side, i) => (
        <div key={side.version} className="text-xs text-text-muted [overflow-wrap:anywhere]">
          <span data-testid="revision-compare-header">
            {header(side, labels[i], utc ? listTimeTitle : absoluteTime)}
          </span>
          {markers[i] && (
            <p className="text-text" data-testid="revision-compare-marker">
              {markers[i]}
            </p>
          )}
        </div>
      ))}
      {!markers[0] && !markers[1] && (
        <DiffView
          prev={formatValue(before.read.value)}
          next={formatValue(after.read.value)}
          prevLabel={labels[0]}
          nextLabel={labels[1]}
        />
      )}
      {/* One side has no text: the other is shown whole, with nothing to compare it with. */}
      {!markers[0] !== !markers[1] && (
        <pre className="whitespace-pre-wrap break-words text-sm">
          {formatValue((markers[0] ? after : before).read.value)}
        </pre>
      )}
    </div>
  );
}
