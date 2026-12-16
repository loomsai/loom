// The Memories page's review of a bulk change of the rows ticked on it (a delete, an
// expiry, a label, a lock or a lowered confidence): a preview of exactly those rows, each
// read under its own writer, with the pinned, verified and file-rule ones marked, then the
// write of the rows the preview answered, each at the version it showed, and what happened
// to each. Opened on a label, a lock or a lowering, it offers the three as one choice. The
// server marks, computes and refuses; the dialog shows its answers, in its words, and holds
// the preview only while it is open.
import { useEffect, useId, useMemo, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  applyMemories,
  type Identity,
  type MemoryApplyResult,
  type MemoryApplyRow,
  type MemoryApplyWrite,
} from "../api";
import { Alert, Unavailable } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { APPLY_NOTHING, CHANGE_WORDS, LOCK_REASON_HINT, applyTo, changeSummary } from "../lib/bulkChangeWords";
import { displayAgent, fmtInt } from "../lib/format";
import { randomId } from "../views/assistant/conversations";
import { ApplyChangeFields, CHANGE_START, changeBlock, changeMissing, isChange } from "./ApplyChangeFields";
import {
  type ApplyAction,
  type ApplyShown,
  ApplyRowsTable,
  AtExpiry,
  EXPIRE_IN,
  HOUR,
  NO_VERSIONS,
  type OnExpire,
  expireBlock,
  outcomeOf,
} from "./ApplyRowsTable";

/** The most writers one review takes: at most this many previews and writes. */
const MAX_WRITERS = 10;
/** The server's caps on the keys of one preview and the rows of one write. */
const KEYS_A_CALL = 500;
const ROWS_A_CALL = 1000;
/** How long a preview may be applied: after it, the rows were read too long ago. */
const PREVIEW_GOOD_MS = 10 * 60_000;
const TOO_MANY = "Select rows of at most ten writers.";
const STALE = "This preview is more than ten minutes old.";
const LISTED_BEFORE = "Changed since it was listed. Close the review, read it and tick it again.";
/** A row refused because it was written again, or went, after the preview read it. */
const CHANGED = /^(PRECONDITION_FAILED|NOT_FOUND)/;
const WORDS = {
  delete: { verb: "Delete", will: "will be deleted", did: "deleted" },
  expire: { verb: "Expire", will: "set to expire", did: "set to expire" },
};

/** Who a row is acted on as: the namespace it was read in and its own agent, user and
 *  session. */
export interface ReviewWriter {
  namespace: string;
  agent: string;
  user_id: string;
  session_id: string;
}

/** A row ticked on the page. */
export interface ReviewRow {
  /** The page's id of the row: two writers can hold one key. */
  id: string;
  memory_key: string;
  /** Null for a row that names no writer to act as, or one the caller cannot write: no
   *  call is sent for it. */
  writer: ReviewWriter | null;
  /** Why the caller cannot write the row, where the role on its namespace falls short. */
  refused?: string;
  /** The version the page listed, as text: the row is written only at that version. */
  listed?: string;
}

interface Group {
  writer: ReviewWriter;
  rows: ReviewRow[];
}

/** One write: the rows one writer's preview answered as changeable, with the key a retry
 *  sends again. */
interface Call {
  writer: ReviewWriter;
  key: string;
  body: MemoryApplyWrite;
  /** The page's id of each row the call names, by its key. */
  idOf: Map<string, string>;
}

interface Preview {
  /** What the server answered for each row, by the page's id; a row with no answer has no
   *  live row under its writer. */
  answered: Map<string, MemoryApplyRow>;
  marked: { pinned: number; verified: number; has_files: number };
  /** The writes, in the order sent; null when a row to write carries no version. */
  calls: Call[] | null;
}

/** The rows that name a writer, by writer, in the order first seen. */
function groupsOf(rows: ReviewRow[]): Group[] {
  const groups = new Map<string, Group>();
  for (const row of rows) {
    const w = row.writer;
    if (w === null) continue;
    const key = JSON.stringify([w.namespace, w.agent, w.user_id, w.session_id]);
    const group = groups.get(key);
    if (group) group.rows.push(row);
    else groups.set(key, { writer: w, rows: [row] });
  }
  return [...groups.values()];
}

function parts<T>(items: T[], size: number): T[][] {
  const out: T[][] = [];
  for (let i = 0; i < items.length; i += size) out.push(items.slice(i, i + size));
  return out;
}

const memories = (n: number) => `${fmtInt(n)} ${n === 1 ? "memory" : "memories"}`;

function tally(rows: Iterable<MemoryApplyRow>) {
  const n = { would_apply: 0, applied: 0, refused: 0, noop: 0, failed: 0 };
  for (const row of rows) n[row.status] += 1;
  return n;
}

export function ApplyReview({
  identity,
  action: opened,
  rows: selected,
  unavailable,
  onClose,
}: {
  /** The page's org and namespace. */
  identity: Pick<Identity, "org" | "namespace">;
  /** The action the dialog opens on. A label, a lock or a lowering can be changed for
   *  another of the three; a delete or an expiry stays what it is. */
  action: ApplyAction;
  /** The rows ticked when the dialog opened. */
  rows: ReviewRow[];
  /** Why the caller cannot write here, when the role falls short. */
  unavailable: string | null;
  /** `wrote`: a write was sent, so the list and the selection are out of date. */
  onClose: (wrote: boolean) => void;
}) {
  const id = useId();
  const [action, setAction] = useState(opened);
  // A change's words carry its title; a delete's and an expiry's carry their verb.
  const words = isChange(action) ? CHANGE_WORDS[action] : WORDS[action];
  // The rows under review: after a write, Preview again keeps the ones not applied.
  const [rows, setRows] = useState(selected);
  const [form, setForm] = useState({ reason: "", ttl: 24 * HOUR, onExpire: "" as OnExpire });
  // The three changes' fields: each keeps what was typed while another is chosen.
  const [changes, setChanges] = useState(CHANGE_START);
  const [preview, setPreview] = useState<Preview | null>(null);
  // The preview that has outlived PREVIEW_GOOD_MS.
  const [aged, setAged] = useState<Preview | null>(null);
  const [busy, setBusy] = useState<"preview" | "write" | null>(null);
  // Why the last preview was refused, or the last write call failed.
  const [error, setError] = useState<string | null>(null);
  // What each written row's call answered, by the page's id, and how many calls answered.
  const [outcomes, setOutcomes] = useState<Map<string, MemoryApplyRow>>(new Map());
  const [answeredCalls, setAnsweredCalls] = useState(0);
  // A write of the preview on screen was sent.
  const [wrote, setWrote] = useState(false);
  const everWrote = useRef(false);
  const status = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    if (preview === null) return;
    const timer = setTimeout(() => setAged(preview), PREVIEW_GOOD_MS);
    return () => clearTimeout(timer);
  }, [preview]);

  const tooMany = useMemo(() => groupsOf(rows).length > MAX_WRITERS, [rows]);
  const previewReason =
    unavailable ??
    (tooMany ? TOO_MANY : (changeMissing(action, changes) ?? (form.reason.trim() ? null : "Enter a reason.")));

  const runPreview = async (over: ReviewRow[]) => {
    if (busy !== null || previewReason !== null) return;
    const stated = {
      action,
      reason: form.reason.trim(),
      ...(action === "expire" ? { expire: expireBlock(form.ttl, form.onExpire) } : {}),
      ...changeBlock(action, changes),
    };
    setBusy("preview");
    setError(null);
    try {
      const answered = new Map<string, MemoryApplyRow>();
      // A row the caller cannot write is refused here, with why, and counted as refused.
      for (const { id: rowId, memory_key, refused } of over)
        if (refused) answered.set(rowId, { memory_key, status: "refused", detail: refused });
      const marked = { pinned: 0, verified: 0, has_files: 0 };
      const calls: Call[] = [];
      // One key a preview; each write of it adds its place, so no two calls share a key.
      const key = randomId();
      for (const [g, { writer, rows: theirs }] of groupsOf(over).entries()) {
        const { namespace, ...who } = writer;
        const idOf = new Map(theirs.map((r) => [r.memory_key, r.id]));
        const listedOf = new Map(theirs.map((r) => [r.memory_key, r.listed]));
        const would: Array<{ memory_key: string; version: string }> = [];
        const marks = { pinned: 0, verified: 0, has_files: 0 };
        let refusal: string | null = null;
        // One call after the other: a preview is at most ten writers' reads.
        for (const part of parts(theirs, KEYS_A_CALL)) {
          let answer: MemoryApplyResult;
          try {
            answer = await applyMemories(
              { org: identity.org, namespace },
              { ...who, ...stated, target: { keys: part.map((r) => r.memory_key) }, dry_run: true },
            );
          } catch (e) {
            if (namespace === identity.namespace || !(e instanceof ApiError) || e.status !== 403) throw e;
            refusal = humanizeError(e, { bare: true, read: true });
            break;
          }
          for (const row of answer.rows) {
            const rowId = idOf.get(row.memory_key);
            if (rowId === undefined) continue;
            const listed = listedOf.get(row.memory_key);
            // Written again since the page listed it: the person read another version, so
            // the row is kept out of the write, without the confidence a lowering would have
            // left it. A row with no version is left to NO_VERSIONS.
            if (row.status === "would_apply" && listed && row.version_text && row.version_text !== listed) {
              const { confidence: _before, confidence_after: _after, ...read } = row;
              answered.set(rowId, { ...read, status: "refused", detail: LISTED_BEFORE });
              continue;
            }
            answered.set(rowId, row);
            if (row.status === "would_apply")
              would.push({ memory_key: row.memory_key, version: row.version_text ?? "" });
          }
          marks.pinned += answer.protected?.pinned ?? 0;
          marks.verified += answer.protected?.verified ?? 0;
          marks.has_files += answer.protected?.has_files ?? 0;
        }
        if (refusal !== null) {
          // Another namespace that refuses the caller answers for its own rows only: every
          // row of the writer reads refused, in the server's words, whatever an earlier call
          // of it answered, and the other writers' previews stand.
          for (const r of theirs) answered.set(r.id, { memory_key: r.memory_key, status: "refused", detail: refusal });
          continue;
        }
        marked.pinned += marks.pinned;
        marked.verified += marks.verified;
        marked.has_files += marks.has_files;
        for (const [c, part] of parts(would, ROWS_A_CALL).entries())
          calls.push({
            writer,
            key: c === 0 ? `${key}:${g}` : `${key}:${g}:${c}`,
            body: { ...who, ...stated, target: { rows: part }, dry_run: false },
            idOf,
          });
      }
      const versioned = calls.every((call) => call.body.target.rows.every((row) => row.version));
      setPreview({ answered, marked, calls: versioned ? calls : null });
    } catch (e) {
      setPreview(null);
      setError(humanizeError(e, { read: true }));
    } finally {
      setBusy(null);
    }
  };

  // A changed reason, expiry or change: the preview was of another request, so it and the
  // write go.
  const stale = () => {
    setPreview(null);
    setError(null);
  };
  const edit = (patch: Partial<typeof form>) => {
    setForm((was) => ({ ...was, ...patch }));
    stale();
  };

  const counts = useMemo(() => tally(preview?.answered.values() ?? []), [preview]);
  const calls = preview?.calls ?? null;
  const done = wrote && calls !== null && answeredCalls === calls.length;
  // Why the write is not offered. Once its first call is sent, only the role stops the rest.
  const writeReason =
    unavailable ??
    (wrote
      ? null
      : preview !== null && aged === preview
        ? STALE
        : calls === null
          ? NO_VERSIONS
          : counts.would_apply === 0
            ? APPLY_NOTHING
            : null);

  // Sends the calls not yet answered, one after the other. A call that fails stops the
  // run with its error; Retry sends that same call again, key and body, so a call the
  // server did finish answers its stored outcome, and the calls after it follow.
  const write = async () => {
    if (busy !== null || calls === null || done || writeReason !== null) return;
    setBusy("write");
    setError(null);
    setWrote(true);
    everWrote.current = true;
    try {
      for (let at = answeredCalls; at < calls.length; at++) {
        const { writer, key, body, idOf } = calls[at];
        const answer = await applyMemories({ org: identity.org, namespace: writer.namespace }, body, {
          idempotencyKey: key,
        });
        setOutcomes((was) => {
          const next = new Map(was);
          for (const row of answer.rows) {
            const rowId = idOf.get(row.memory_key);
            if (rowId !== undefined) next.set(rowId, row);
          }
          return next;
        });
        setAnsweredCalls(at + 1);
      }
    } catch (e) {
      setError(humanizeError(e));
    } finally {
      setBusy(null);
    }
  };

  const { changed, rest } = useMemo(() => {
    const lists = { changed: [] as ApplyShown[], rest: [] as ApplyShown[] };
    if (preview === null) return lists;
    for (const { id: rowId, memory_key, writer } of rows) {
      const said = outcomes.get(rowId) ?? preview.answered.get(rowId);
      const by = writer && [
        writer.namespace === identity.namespace ? "" : writer.namespace,
        displayAgent(writer.agent),
        writer.user_id === "-" ? "" : `user ${writer.user_id}`,
        writer.session_id === "-" ? "" : `session ${writer.session_id}`,
      ];
      const shown = {
        id: rowId,
        row: said ?? { memory_key },
        writer: by ? by.filter(Boolean).join(" · ") : "",
        outcome: said ? outcomeOf(said, action) : "Not found",
      };
      const moved = outcomes.has(rowId) && said?.status === "refused" && CHANGED.test(said.detail);
      (moved ? lists.changed : lists.rest).push(shown);
    }
    return lists;
  }, [rows, preview, outcomes, action, identity.namespace]);

  // A new preview of the rows the write did not change, with the reason, the expiry and the change kept.
  // A row listed as changed since the preview is reviewed at the version it has now; every
  // other row stays held to the version the page listed.
  const again = () => {
    const moved = new Set(changed.map((shown) => shown.id));
    const left = rows
      .filter((r) => outcomes.get(r.id)?.status !== "applied")
      .map((r) => {
        if (!moved.has(r.id)) return r;
        const { listed: _seen, ...unheld } = r;
        return unheld;
      });
    setRows(left);
    setPreview(null);
    setOutcomes(new Map());
    setAnsweredCalls(0);
    setWrote(false);
    void runPreview(left);
  };

  // The summary of the last write takes the focus once its last call answered.
  useEffect(() => {
    if (done) status.current?.focus();
  }, [done]);

  const lines = (() => {
    if (tooMany) return [TOO_MANY];
    if (preview === null) return [];
    if (preview.answered.size === 0) return ["No row matches."];
    if (wrote) {
      // What each row shows: a written row's outcome, and the preview's answer for the rest.
      const n = tally(rows.flatMap((r) => outcomes.get(r.id) ?? preview.answered.get(r.id) ?? []));
      // A change counts what has answered so far: a row whose call is still out reads
      // `would_apply` and is in no count, and a row the preview did not answer is not changed.
      if ("title" in words)
        return [
          changeSummary(words.did, {
            applied: n.applied,
            of: rows.length,
            not: n.refused + n.failed + rows.filter((r) => !preview.answered.has(r.id)).length,
            same: n.noop,
          }),
        ];
      return [
        `${fmtInt(n.applied)} ${words.did}, ${fmtInt(n.refused)} refused, ${fmtInt(n.noop)} unchanged, ${fmtInt(n.failed)} failed`,
      ];
    }
    const { marked, answered } = preview;
    return [
      `${fmtInt(rows.length)} selected: ${fmtInt(counts.would_apply)} ${words.will}, ${fmtInt(counts.refused)} refused, ` +
        `${fmtInt(counts.noop)} unchanged, ${fmtInt(rows.length - answered.size)} not found; ` +
        `${fmtInt(marked.pinned)} pinned, ${fmtInt(marked.verified)} verified, ${fmtInt(marked.has_files)} with file rules`,
    ];
  })();

  const locked = busy !== null;
  const offered = preview !== null && preview.answered.size > 0;
  const close = () => onClose(everWrote.current);

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !locked && close()}
      title={"title" in words ? words.title(memories(rows.length)) : `${words.verb} ${memories(rows.length)}`}
      className="w-full max-w-[720px]"
    >
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          if (!wrote) void runPreview(rows);
        }}
      >
        {!wrote && (
          <>
            {isChange(action) && (
              <ApplyChangeFields
                id={id}
                action={action}
                form={changes}
                locked={locked}
                onAction={(next) => {
                  setAction(next);
                  stale();
                }}
                onEdit={(patch) => {
                  setChanges((was) => ({ ...was, ...patch }));
                  stale();
                }}
              />
            )}
            <div>
              <TextField
                id={`${id}reason`}
                label="Reason"
                value={form.reason}
                onChange={(v) => edit({ reason: v })}
                readOnly={locked}
                maxLength={512}
                aria-describedby={`${id}reason-hint`}
              />
              <p id={`${id}reason-hint`} className="mt-1 text-xs text-text-muted">
                {action === "expire"
                  ? "A reason is needed. It is stored as each memory's expiry reason."
                  : action === "lock"
                    ? LOCK_REASON_HINT
                    : "A reason is needed."}
              </p>
            </div>
            {action === "expire" && (
              <>
                <Select
                  id={`${id}ttl`}
                  label="Expire in"
                  value={String(form.ttl)}
                  onSelect={(v) => edit({ ttl: Number(v) })}
                  disabled={locked}
                >
                  {EXPIRE_IN.map((o) => (
                    <Select.Item key={o.seconds} value={String(o.seconds)}>
                      {o.label}
                    </Select.Item>
                  ))}
                </Select>
                <AtExpiry
                  id={`${id}at-expiry`}
                  value={form.onExpire}
                  onSelect={(v) => edit({ onExpire: v })}
                  disabled={locked}
                />
              </>
            )}
            {action === "delete" && (
              <p className="m-0 text-sm text-text-muted">
                Deleted memories can be restored for 14 days from Recently deleted.
              </p>
            )}
          </>
        )}
        {/* In place before an answer writes into it, so the totals and the result are announced;
            it takes the focus when a write is done. */}
        <div ref={status} tabIndex={-1} role="status" className="space-y-1 text-sm">
          {lines.map((line) => (
            <p key={line} className="m-0">
              {line}
            </p>
          ))}
        </div>
        {changed.length > 0 && (
          <section aria-labelledby={`${id}changed`} className="space-y-2">
            <div className="flex items-center justify-between gap-2">
              <h3 id={`${id}changed`} className="m-0 text-sm font-semibold">
                Changed since the preview
              </h3>
              {done && (
                <Button type="secondary" htmlType="button" onClick={again}>
                  Preview again
                </Button>
              )}
            </div>
            <ApplyRowsTable name="Changed since the preview" rows={changed} writer />
          </section>
        )}
        {offered && rest.length > 0 && <ApplyRowsTable name="Selected memories" rows={rest} writer />}
        {error && <Alert role="alert" state="danger" text={error} />}
        <ModalFooter>
          {done ? (
            <Button type="primary" htmlType="button" onClick={close}>
              Done
            </Button>
          ) : (
            <>
              <Button type="secondary" htmlType="button" onClick={close} disabled={locked}>
                Cancel
              </Button>
              {!wrote && (
                <Unavailable reason={previewReason}>
                  <Button
                    type={offered ? "secondary" : "primary"}
                    htmlType="submit"
                    loading={busy === "preview"}
                    disabled={busy === "write"}
                  >
                    {preview === null ? "Preview" : "Preview again"}
                  </Button>
                </Unavailable>
              )}
              {offered && (
                <Unavailable reason={writeReason}>
                  <Button
                    type="primary"
                    htmlType="button"
                    loading={busy === "write"}
                    disabled={busy === "preview"}
                    onClick={() => void write()}
                  >
                    {wrote && !locked
                      ? "Retry"
                      : "title" in words
                        ? applyTo(memories(counts.would_apply))
                        : `${words.verb} ${memories(counts.would_apply)}`}
                  </Button>
                </Unavailable>
              )}
            </>
          )}
        </ModalFooter>
      </form>
    </Modal>
  );
}
