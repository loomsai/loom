import { useId, useRef, useState, type MouseEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import type { Identity } from "../api";
import { listQueryHistory, type QueryHistorySource } from "../api/queryHistory";
import { setSchemaCheck, type SchemaCheckItem } from "../api/schemaChecks";
import type { ItemTarget } from "../api/stewardship";
import { IconButton } from "../components/IconButton";
import { toast, toastError } from "../components/Toast";
import { Alert, Loading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { ApiError } from "../lib/errors";
import { asSentence, errorLine } from "../lib/errorWords";
import { isModifiedClick } from "../lib/graphLink";
import { isRecord } from "../lib/guards";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { ABSENT, CONTENT_CHANGED, rowOfRefusal } from "../lib/schemaChecks";
import { navigationHref, useStore } from "../lib/state";

interface Row {
  /** Stable across edits: a row keeps its fields when another is removed. */
  id: number;
  database: string;
  table: string;
  column: string;
  type: string;
}

interface Refusal {
  /** The id of the row the server named; null when it named none. */
  rowId: number | null;
  text: string;
  state: "warning" | "danger";
}

type Sources = { kind: "loading" } | { kind: "error"; line: string } | { kind: "ready"; sources: QueryHistorySource[] };

const NOT_LIVE: Record<ItemTarget["kind"], string> = {
  document:
    "This item takes no schema check: it is not live any more, it belongs to one user, or it is a copy from a connected source.",
  memory: "This memory is not live any more, so it takes no schema check.",
};
const NO_ROW = "Add a column. To remove the check, use Detach.";
const NO_SOURCE = "Choose a source.";
const ROW_UNFILLED = "Fill in the database, table and column of each row.";

/**
 * Attach a schema check to a shared memory or a document, or change the one attached: a
 * registered source of the namespace, and the columns of it the content depends on. The
 * save carries `sha`, the hash of the content on screen, so content that changed since is
 * refused. Only a filled-in row is checked here; names, limits and the source's databases
 * are the server's to refuse.
 */
export function SchemaCheckDialog({
  place,
  target,
  name,
  sha,
  item,
  onSaved,
  onClose,
}: {
  place: Pick<Identity, "org" | "namespace">;
  target: ItemTarget;
  /** The item as its section names it: the document's address or the memory's key. */
  name: string;
  /** The hash of the content on screen. */
  sha: string;
  /** The attached check to change; null to attach one. */
  item: SchemaCheckItem | null;
  /** After a save that changed the check, before the dialog closes. */
  onSaved: () => void;
  onClose: () => void;
}) {
  const id = useId();
  const mounted = useMounted();
  const [sources, setSources] = useState<Sources>({ kind: "loading" });
  const [attempt, setAttempt] = useState(0);
  // The chosen registration's name; "" until one is chosen.
  const [source, setSource] = useState("");
  const nextId = useRef(0);
  const [rows, setRows] = useState<Row[]>(() =>
    (item?.objects ?? [{ database: "", table: "", column: "" }]).map((o) => ({
      id: nextId.current++,
      database: o.database,
      table: o.table,
      column: o.column,
      type: o.type ?? "",
    })),
  );
  const [busy, setBusy] = useState(false);
  // A second click lands before the first one's render: the ref refuses it.
  const sending = useRef(false);
  // What the last refused save said, and the row the server named, by the row's id: the rows
  // may have changed while the save was out.
  const [refusal, setRefusal] = useState<Refusal | null>(null);

  useAbortableEffect(
    async (signal, live) => {
      try {
        const got = await listQueryHistory(place, { signal });
        if (!live()) return;
        setSources({ kind: "ready", sources: got.sources });
        // The stored name is chosen only while a live registration holds it.
        if (item && got.sources.some((s) => s.name === item.source)) setSource((cur) => cur || item.source);
      } catch (e) {
        if (live()) setSources({ kind: "error", line: `Couldn't load sources: ${errorLine(e, { read: true })}` });
      }
    },
    [place.org, place.namespace, attempt],
  );

  const registered = sources.kind === "ready" ? sources.sources : [];
  const chosen = registered.find((s) => s.name === source);
  const edit = (rowId: number, patch: Partial<Row>) => {
    setRows((rs) => rs.map((r) => (r.id === rowId ? { ...r, ...patch } : r)));
    setRefusal(null);
  };
  const addRow = () => {
    setRows((rs) => {
      const last = rs.at(-1);
      return [
        ...rs,
        { id: nextId.current++, database: last?.database ?? "", table: last?.table ?? "", column: "", type: "" },
      ];
    });
    setRefusal(null);
  };

  const saveReason =
    rows.length === 0
      ? NO_ROW
      : !chosen
        ? NO_SOURCE
        : rows.some((r) => !r.database || !r.table.trim() || !r.column.trim())
          ? ROW_UNFILLED
          : null;

  const save = async () => {
    if (saveReason || sending.current) return;
    sending.current = true;
    setBusy(true);
    setRefusal(null);
    // The rows as sent: a refusal names a row by its place among these.
    const sent = rows;
    try {
      const saved = await setSchemaCheck(place, target, {
        ifMatchSha256: sha,
        source,
        objects: sent.map((r) => ({
          database: r.database,
          table: r.table.trim(),
          column: r.column.trim(),
          type: r.type.trim(),
        })),
      });
      if (saved.changed) {
        toast(item ? "Check changed" : "Check attached", "ok");
        onSaved();
      } else {
        toast("Nothing changed: this check is already attached.", "info");
      }
      // Closed while the call was out: the panel has read again, and nothing is left to close.
      if (mounted.current) onClose();
    } catch (e) {
      // Closed while the call was out: the form that would show the refusal is gone.
      if (!mounted.current) {
        toastError(item ? "Couldn't change the check" : "Couldn't attach the check", e);
        return;
      }
      setRefusal(refused(e, target.kind, sent));
    } finally {
      sending.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  // Beside its row while the form holds that row; over the rows otherwise.
  const beside = refusal !== null && rows.some((r) => r.id === refusal.rowId);
  const over = refusal && !beside ? refusal : null;
  return (
    <Modal
      open
      onOpenChange={(v) => !v && onClose()}
      title={`Schema check · ${name}`}
      description="The tables and columns this content depends on, in a registered source."
      className="w-full max-w-[760px]"
    >
      {sources.kind === "loading" && <Loading label="Loading sources" />}
      {sources.kind === "error" && (
        <div className="space-y-2">
          <Alert role="alert" state="danger" text={sources.line} />
          <Button
            type="secondary"
            htmlType="button"
            onClick={() => {
              setSources({ kind: "loading" });
              setAttempt((n) => n + 1);
            }}
          >
            Retry
          </Button>
        </div>
      )}
      {sources.kind === "ready" && registered.length === 0 && (
        <>
          <p className="m-0 text-sm text-text-muted">
            No source is registered for this namespace. Register one under Query history in the Library.{" "}
            <Link
              href={navigationHref("knowledge", {}, place.namespace)}
              size="sm"
              // A plain click opens the Library here; a modified one is the browser's.
              onClick={(e: MouseEvent) => {
                if (isModifiedClick(e)) return;
                e.preventDefault();
                onClose();
                useStore.getState().navigate("knowledge", { query: {}, namespace: place.namespace });
              }}
            >
              Open the Library
            </Link>
          </p>
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={onClose}>
              Close
            </Button>
          </ModalFooter>
        </>
      )}
      {sources.kind === "ready" && registered.length > 0 && (
        <form
          noValidate
          className="space-y-4"
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          {item && !registered.some((s) => s.name === item.source) && (
            <Alert
              state="warning"
              size="small"
              text={`The source ${item.source} is no longer registered. Choose another, or register it again under that name.`}
            />
          )}
          <Select
            id={`${id}source`}
            label="Source"
            value={source || undefined}
            onSelect={(v) => {
              setSource(v);
              setRefusal(null);
            }}
            placeholder="Select a source…"
          >
            {registered.map((s) => (
              <Select.Item key={s.name} value={s.name}>
                {s.query_log === false ? `${s.name} (schema checks only)` : s.name}
              </Select.Item>
            ))}
          </Select>
          {over && <Alert role="alert" state={over.state} size="small" text={over.text} />}
          <div className="space-y-3">
            {rows.map((r, i) => {
              const said = refusal && refusal.rowId === r.id ? refusal.text : null;
              const errorId = `${id}row-${r.id}-error`;
              // The chosen registration's databases, and the row's own when it is not one of them.
              const offered = chosen?.databases ?? [];
              const databases = r.database && !offered.includes(r.database) ? [...offered, r.database] : offered;
              return (
                <fieldset
                  key={r.id}
                  className="m-0 grid min-w-0 grid-cols-2 items-start gap-2 border-0 p-0 sm:grid-cols-[1fr_1fr_1fr_1fr_auto]"
                >
                  <legend className="sr-only">{`Row ${i + 1}`}</legend>
                  <Select
                    id={`${id}row-${r.id}-database`}
                    label="Database"
                    value={r.database || undefined}
                    onSelect={(v) => edit(r.id, { database: v })}
                    placeholder={chosen ? "Select…" : "Choose a source first"}
                    disabled={databases.length === 0}
                    error={said ? <span id={errorId}>{said}</span> : undefined}
                    triggerProps={said ? { "aria-invalid": true, "aria-describedby": errorId } : undefined}
                  >
                    {databases.map((d) => (
                      <Select.Item key={d} value={d}>
                        {d}
                      </Select.Item>
                    ))}
                  </Select>
                  <TextField
                    id={`${id}row-${r.id}-table`}
                    label="Table"
                    value={r.table}
                    onChange={(v) => edit(r.id, { table: v })}
                    className="font-mono"
                  />
                  <TextField
                    id={`${id}row-${r.id}-column`}
                    label="Column"
                    value={r.column}
                    onChange={(v) => edit(r.id, { column: v })}
                    className="font-mono"
                  />
                  <TextField
                    id={`${id}row-${r.id}-type`}
                    label="Type"
                    value={r.type}
                    onChange={(v) => edit(r.id, { type: v })}
                    placeholder="Any type"
                    className="font-mono"
                    aria-describedby={`${id}type-hint`}
                  />
                  <IconButton
                    icon="trash"
                    label={`Remove row ${i + 1}`}
                    className="sm:mt-6"
                    onClick={() => {
                      setRows((rs) => rs.filter((x) => x.id !== r.id));
                      setRefusal(null);
                    }}
                  />
                </fieldset>
              );
            })}
            <p id={`${id}type-hint`} className="m-0 text-xs text-text-muted">
              Leave the type empty to check only that the column exists. Give a type family (String, UInt, Int, Float,
              DateTime, UUID, JSON, Array(X)) or an exact type.
            </p>
            <Button type="secondary" htmlType="button" iconLeft="plus" onClick={addRow}>
              Add a column
            </Button>
          </div>
          <p className="m-0 text-sm text-text-muted">The source's name is shown to everyone who reads this item.</p>
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={onClose}>
              Cancel
            </Button>
            <Unavailable reason={saveReason}>
              <BusyButton type="primary" htmlType="submit" busy={busy}>
                {item ? "Save changes" : "Attach check"}
              </BusyButton>
            </Unavailable>
          </ModalFooter>
        </form>
      )}
    </Modal>
  );
}

/** A refused save in words, and the row of `sent` it belongs beside when the server named one. */
function refused(e: unknown, kind: ItemTarget["kind"], sent: Row[]): Refusal {
  if (e instanceof ApiError && e.status === 409) return { rowId: null, text: CONTENT_CHANGED, state: "warning" };
  if (e instanceof ApiError && e.status === 404 && e.code === "RESOURCE_NOT_FOUND")
    return { rowId: null, text: NOT_LIVE[kind], state: "danger" };
  if (isOpAbsent(e)) return { rowId: null, text: ABSENT, state: "danger" };
  const beside = (row: number | null, text: string): Refusal => ({
    rowId: row === null ? null : (sent[row]?.id ?? null),
    text,
    state: "danger",
  });
  if (!(e instanceof ApiError) || e.status !== 422) return beside(null, errorLine(e));
  // A refusal of the request's shape carries its field apart from its message, as a path:
  // `["objects", 1, "type"]` is a row's, `["objects"]` the list's.
  const first: unknown = Array.isArray(e.detail.errors) ? e.detail.errors[0] : null;
  if (isRecord(first) && Array.isArray(first.loc)) {
    const [field, row] = first.loc;
    return beside(
      field === "objects" && typeof row === "number" ? row : null,
      asSentence(`${first.loc.join(".")}: ${String(first.msg)}`),
    );
  }
  return beside(rowOfRefusal(e.serverMessage), errorLine(e));
}
