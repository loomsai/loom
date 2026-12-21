import { Fragment, useId, useRef, useState, type ReactNode } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { vectorSearchSet, vectorSearchStatus, type VectorSearchMethod, type VectorSearchStatus } from "../api";
import { toast, toastError } from "../components/Toast";
import { ListTime } from "../components/ui/ListTime";
import { parseChTime } from "../lib/chTime";
import { fmtInt } from "../lib/format";
import { useAbortableEffect, useVisiblePoll } from "../lib/hooks";
import { BUILT, LAST_VERIFIED, deadRowsPart, modelPart, partsPart } from "../lib/indexStateWords";
import { oneOf } from "../lib/oneOf";
import { isOpAbsent } from "../lib/opAbsent";
import { useOpReason } from "../lib/useOpReason";

// The two methods, in the words the command line and the docs use for them.
const METHODS = ["brute_force", "hnsw"] as const;
const LABEL: Record<VectorSearchMethod, string> = { brute_force: "Brute force (full scan)", hnsw: "HNSW index" };

// How often the status is read again while the index builds.
const BUILDING_POLL_MS = 10_000;

/** A byte count as the server and the command line print it: `1.3 GiB`. */
function size(bytes: number): string {
  let value = bytes;
  for (const unit of ["B", "KiB", "MiB", "GiB"]) {
    if (value < 1024) return unit === "B" ? `${value} B` : `${value.toFixed(1)} ${unit}`;
    value /= 1024;
  }
  return `${value.toFixed(1)} TiB`;
}

/** A recall as the count of every 1,000 true top-ten results a method found. */
const perThousand = (recall: number) => fmtInt(Math.round(recall * 1000));

/** A time in milliseconds, to one decimal. */
const ms = (value: number) => String(Math.round(value * 10) / 10);

/** What brute force does, and what it found in the benchmark when the benchmark has a row. */
function bruteForceText(status: VectorSearchStatus): string {
  const does = "Compares your query with every chunk in this namespace.";
  const row = status.reference;
  if (!row) return does;
  return `${does} In the benchmark it found ${perThousand(row.recall_brute_force)} of every 1,000 true top-ten results.`;
}

/** What the index does, what it found and took in the benchmark beside brute force, and
 *  what an index of this namespace costs: every figure is the server's. */
function hnswText(status: VectorSearchStatus): string {
  const row = status.reference;
  const measured = row
    ? `In the benchmark at ${fmtInt(row.chunks)} chunks it found ${perThousand(row.recall_hnsw)} of every 1,000 true top-ten results, and a search took ${ms(row.p95_hnsw_ms)} ms against ${ms(row.p95_brute_force_ms)} ms for brute force (p95, default search, synthetic vectors).`
    : "The benchmark has no row at this vector width. The build checks recall on this namespace's own vectors before it serves a search.";
  const cost = status.estimate;
  const minutes = Math.max(1, Math.round(cost.build_seconds / 60));
  return (
    `Takes candidates from a graph index and ranks them exactly. ${measured} ` +
    `For this namespace: about ${size(cost.storage_bytes)} more storage, ${size(cost.memory_bytes)} of ClickHouse memory and about ${minutes} ${minutes === 1 ? "minute" : "minutes"} to build. ` +
    "Searches with a tag, date, class, format or source filter keep using brute force."
  );
}

/** The state of the namespace's index in words; "" for a namespace with none. What a ready
 *  index is built of is the line under it (`IndexLine`), outside the announced sentence. */
function stateText(status: VectorSearchStatus): string {
  // A queued build copies no chunks yet, and a held one keeps its copied chunks while
  // searches scan: each shows its sentence, not a build's progress.
  const waiting = status.reason === "queued" || status.reason === "held";
  if (status.state === "building" && !waiting) {
    return `Building: ${fmtInt(status.chunks_indexed)} of ${fmtInt(status.chunks_live)} chunks. Searches use brute force until the index is ready.`;
  }
  if (status.state === "ready" && status.serving) {
    const recall = status.checked_recall;
    const checked =
      typeof recall === "number"
        ? ` Checked on 30 of this namespace's own chunks: ${Math.round(recall * 300)} of 300 true results found.`
        : "";
    const counted = COUNTED_BY[status.memory_counted_by ?? ""] ?? "";
    return `Ready.${checked} The index takes ${size(status.index_bytes ?? 0)} on disk and ${size(status.memory_bytes ?? 0)} of ClickHouse memory${counted}.`;
  }
  // An index no search reads: queued, held, ready, failed, or turned off for the deployment.
  if (status.method === "hnsw") {
    const scan = "Searches use brute force";
    const detail = status.detail ?? "";
    // The server's sentence, which for some reasons already says what searches use.
    return detail.includes(scan) ? detail : `${detail} ${scan}.`.trim();
  }
  return "";
}

// How the server counted a ready index's memory, after the figure; a server one release
// behind says nothing.
const COUNTED_BY: Record<string, string> = {
  observed: " loaded (observed)",
  block_capacity: " loaded (block model)",
};

/** A ready index on one line under its state: the embedding model with the vector width,
 *  when it was built and last verified, its parts and the share of its rows that are dead.
 *  A number is drawn as answered, zero included, and a part whose field the answer lacks is
 *  left out. An index that is not ready, and an answer with none of the fields, draw nothing. */
function IndexLine({ status }: { status: VectorSearchStatus }) {
  if (status.state !== "ready") return null;
  const parts: { text: string; time?: string | null }[] = [];
  if (status.embedding_model && typeof status.embedding_dim === "number" && status.embedding_dim > 0) {
    parts.push({ text: modelPart(status.embedding_model, status.embedding_dim) });
  }
  // `ListTime` draws nothing for a time it cannot read, so its lead-in takes the same test.
  if (parseChTime(status.built_at)) parts.push({ text: BUILT, time: status.built_at });
  if (parseChTime(status.verified_at)) parts.push({ text: LAST_VERIFIED, time: status.verified_at });
  if (typeof status.parts === "number") parts.push({ text: partsPart(status.parts) });
  if (typeof status.dead_share === "number") parts.push({ text: deadRowsPart(status.dead_share) });
  if (parts.length === 0) return null;
  return (
    <p className="m-0 break-words text-xs text-text-muted" data-testid="vector-search-index">
      {parts.map(({ text, time }, i) => (
        <Fragment key={text}>
          {i > 0 && " · "}
          {text}
          {time && (
            <>
              {" "}
              <ListTime time={time} />
            </>
          )}
        </Fragment>
      ))}
    </p>
  );
}

/** What the status read answered: null while it is out, "absent" from a server that does
 *  not serve the operation, "failed" when it gave no answer. */
type Read = VectorSearchStatus | "absent" | "failed" | null;

/** A namespace's document vector search method, in the settings dialog: brute force or an
 *  HNSW index, each with what it found and took in the benchmark, and what an index of
 *  this namespace costs. Under the state of a ready index, one line says what it is built
 *  of, when it was built and last verified, its parts and its dead rows. A pick sends
 *  nothing; the index is built or removed from its own button, never by the dialog's
 *  saves. A namespace with no documents, a server that does not serve the operations and a
 *  caller who may not read the status show `empty`. */
export function NamespaceVectorSearchControl({
  org,
  namespace,
  empty,
}: {
  org: string;
  namespace: string;
  empty: ReactNode;
}) {
  const reads = useOpReason("knowledge.vector_search_status", namespace) === null;
  // Why the caller cannot set the method, or null: the control stays in view either way.
  const setReason = useOpReason("knowledge.vector_search_set", namespace);
  const [read, setRead] = useState<Read>(null);
  // The method picked and not sent yet.
  const [picked, setPicked] = useState<VectorSearchMethod | null>(null);
  const [busy, setBusy] = useState(false);
  // The newest call's number: an answer to an earlier one never replaces a later one's.
  const calls = useRef(0);
  const reasonId = useId();
  const tradeId = useId();

  useAbortableEffect(
    (signal, live) => {
      if (!reads) return;
      const call = ++calls.current;
      vectorSearchStatus({ org, namespace }, { signal })
        .then((r) => live() && call === calls.current && setRead(r))
        .catch((e) => live() && call === calls.current && setRead(isOpAbsent(e) ? "absent" : "failed"));
    },
    [org, namespace, reads],
  );

  const status = read === "failed" || read === "absent" ? null : read;
  useVisiblePoll(
    () => {
      const call = ++calls.current;
      // A read that fails keeps what the last one answered.
      vectorSearchStatus({ org, namespace })
        .then((r) => call === calls.current && setRead(r))
        .catch(() => undefined);
    },
    BUILDING_POLL_MS,
    // Not while a set is out: its answer is the newer state.
    status?.state === "building" && !busy,
  );

  if (read === "failed") {
    return <p className="m-0 text-xs text-text-muted">The document vector search method could not be read.</p>;
  }
  // Nothing while the read is out; nothing to choose where it cannot be read, from a
  // server without it, or for a namespace that holds no documents and has no index.
  if (reads && read === null) return null;
  if (!status || (status.chunks_live === 0 && status.method !== "hnsw")) return empty;

  const pending = picked && picked !== status.method ? picked : null;
  const shown = pending ?? status.method;
  const canSet = setReason === null;
  // A failed build starts again when `hnsw` is set again.
  const build = pending === "hnsw" || (!pending && status.method === "hnsw" && status.state === "failed");
  // Why the control, or its HNSW entry, cannot be used: the role first, then the refusal.
  const reason = setReason ?? (status.eligible ? "" : (status.refusal ?? ""));

  const set = async (method: VectorSearchMethod) => {
    const call = ++calls.current;
    setBusy(true);
    try {
      const after = await vectorSearchSet({ org, namespace }, method);
      if (call === calls.current) setRead(after);
      setPicked(null);
      toast(method === "hnsw" ? "Index build started" : "Index removed", "ok");
    } catch (e) {
      toastError(method === "hnsw" ? "The index was not built" : "The index was not removed", e);
    } finally {
      setBusy(false);
    }
  };

  return (
    <fieldset className="min-w-0 space-y-2">
      <legend className="mb-1 text-sm text-text">Document vector search</legend>
      <Select
        label="Vector search method"
        value={shown}
        disabled={!canSet || busy}
        triggerProps={{ "aria-describedby": reason ? `${reasonId} ${tradeId}` : tradeId }}
        onSelect={(v) => {
          const next = oneOf(METHODS, v);
          if (next) setPicked(next);
        }}
        options={[
          { value: "brute_force", label: LABEL.brute_force },
          // Refused by the server now; the method a namespace holds stays in the list.
          { value: "hnsw", label: LABEL.hnsw, disabled: !status.eligible && status.method !== "hnsw" },
        ]}
      />
      {reason && (
        <p id={reasonId} className="m-0 text-xs text-text-muted">
          {reason}
        </p>
      )}
      {/* Both methods' trade, in view before a pick and before anything is sent. */}
      <div id={tradeId} className="space-y-2 text-xs leading-relaxed text-text-muted">
        <p className="m-0" data-testid="vector-search-brute-force">
          <span className="font-medium text-text">{LABEL.brute_force}</span>, the default. {bruteForceText(status)}
        </p>
        <p className="m-0" data-testid="vector-search-hnsw">
          <span className="font-medium text-text">{LABEL.hnsw}</span>. {hnswText(status)}
        </p>
      </div>
      {/* In the page from the start, so a screen reader announces each change of state. */}
      <p role="status" className="m-0 text-sm">
        {stateText(status)}
      </p>
      <IndexLine status={status} />
      {canSet && pending === "brute_force" && (
        <p className="m-0 text-sm">The index is removed. Searches use brute force within about 30 seconds.</p>
      )}
      {canSet && build && (
        <Button type="primary" htmlType="button" onClick={() => void set("hnsw")} disabled={busy || !status.eligible}>
          Build index
        </Button>
      )}
      {canSet && pending === "brute_force" && (
        <Button type="secondary" htmlType="button" onClick={() => void set("brute_force")} disabled={busy}>
          Remove index
        </Button>
      )}
    </fieldset>
  );
}
