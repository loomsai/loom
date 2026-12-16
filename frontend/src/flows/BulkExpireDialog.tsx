// The Memories page's bulk expire: a filter over one agent's memories, how long until they
// expire and what each does then, a preview of what the server would expire with the
// pinned, verified and file-rule rows marked, and the write of the rows that were
// previewed, each at the version the preview showed. The server selects, marks and
// refuses; the dialog shows its answer, in its words, and holds the preview only while it
// is open.
import { useId, useMemo, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Label } from "@clickhouse/click-ui/Label";
import { Select } from "@clickhouse/click-ui/Select";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  applyMemories,
  type Identity,
  type MemoryApplyBody,
  type MemoryApplyFilter,
  type MemoryApplyResult,
} from "../api";
import { Alert, Unavailable, fieldError } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { EXPIRE_IN_HINT } from "../lib/bulkChangeWords";
import { RULE_TYPES } from "../lib/copyRules";
import { humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { fmtInt } from "../lib/format";
import { isRecord } from "../lib/guards";
import {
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

/** The most rows one call selects: the server's cap. */
const ROW_CAP = 1000;
/** The Type select's value for no type. */
const ANY_TYPE = "any";
const ROWS_NAME = "Memories the filter selects";
const TRUNCATED = `More than ${fmtInt(ROW_CAP)} match; narrow the filter.`;

interface Form {
  agent: string;
  tag: string;
  type: string;
  keyPrefix: string;
  /** The day a memory was created before, as the date input holds it. */
  before: string;
  reason: string;
  ttl: number;
  onExpire: OnExpire;
  leavePinned: boolean;
  leaveVerified: boolean;
  leaveFiles: boolean;
}

type Field = "agent" | "tag" | "type" | "keyPrefix" | "before" | "reason";

/** The form field each input of the request is typed in. */
const FIELD_OF: Record<string, Field> = {
  agent: "agent",
  reason: "reason",
  "target.filter.tags_all": "tag",
  "target.filter.memory_type": "type",
  "target.filter.key_prefix": "keyPrefix",
  "target.filter.created_before": "before",
};

/** Why the last call changed nothing, on the field it is about. */
interface Refusal {
  field: Field | null;
  text: string;
}

/** A refusal in the server's words. A validation refusal lists the inputs it failed on
 *  (`server/transport/http.py`): the first one's words are shown on its field, or with the
 *  input's name when the form has no field for it. A preview writes nothing, so with `read`
 *  the line never says that work may have been saved. */
function refusalOf(e: unknown, read: boolean): Refusal {
  const first = e instanceof ApiError && Array.isArray(e.detail.errors) ? e.detail.errors[0] : null;
  if (!(e instanceof ApiError) || !isRecord(first) || !Array.isArray(first.loc) || typeof first.msg !== "string")
    return { field: null, text: humanizeError(e, { read }) };
  const input = first.loc.join(".");
  const named = Object.keys(FIELD_OF).find((name) => input === name || input.startsWith(`${name}.`));
  const said = new ApiError({
    status: e.status,
    code: e.code,
    requestId: e.requestId,
    detail: e.detail,
    message: named || !input ? first.msg : `${input}: ${first.msg}`,
  });
  return {
    field: named ? FIELD_OF[named] : null,
    text: humanizeError(said, { bare: named !== undefined, read }),
  };
}

/** What Preview still needs, or null when the request can be sent. */
function missing(f: Form): string | null {
  if (!f.agent.trim()) return "Enter the agent whose memories to expire.";
  if (!f.tag.trim() && !f.type && !f.keyPrefix.trim() && !f.before)
    return "A filter needs a tag, a type, a key prefix or a date.";
  return f.reason.trim() ? null : "Enter a reason.";
}

/** The preview request the form states. A ticked box sends its predicate as `false`; an
 *  unticked one sends none. No user and no session: the server's defaults. */
function requestOf(f: Form): MemoryApplyBody {
  const tag = f.tag.trim();
  const prefix = f.keyPrefix.trim();
  const filter: MemoryApplyFilter = {
    ...(tag ? { tags_all: [tag] } : {}),
    ...(f.type ? { memory_type: f.type } : {}),
    ...(prefix ? { key_prefix: prefix } : {}),
    // The start of the chosen day in UTC.
    ...(f.before ? { created_before: `${f.before}T00:00:00Z` } : {}),
    ...(f.leavePinned ? { pinned: false } : {}),
    ...(f.leaveVerified ? { verified: false } : {}),
    ...(f.leaveFiles ? { has_files: false } : {}),
  };
  return {
    agent: f.agent.trim(),
    target: { filter },
    action: "expire",
    expire: expireBlock(f.ttl, f.onExpire),
    reason: f.reason.trim(),
    limit: ROW_CAP,
    dry_run: true,
  };
}

/** Which rows a request left out, so its totals do not count them; null when none. */
function leftOut(filter: MemoryApplyFilter): string | null {
  const marks = [filter.pinned === false && "pinned", filter.verified === false && "verified"].filter(Boolean);
  const kinds = [
    marks.length > 0 && `${marks.join(" and ")} memories`,
    filter.has_files === false && "memories with file rules",
  ].filter(Boolean);
  if (kinds.length === 0) return null;
  const said = kinds.join(" and ");
  return `${said[0].toUpperCase()}${said.slice(1)} are left out and not counted.`;
}

/** What a preview says above its rows. */
function previewLines({ request, answer }: Preview): string[] {
  if (answer.matched === 0) return ["No memory matches."];
  const marked = answer.protected;
  const matched = fmtInt(answer.matched);
  const totals = marked
    ? `${matched} match: ${fmtInt(marked.pinned)} pinned, ${fmtInt(marked.verified)} verified, ${fmtInt(marked.has_files)} with file rules`
    : `${matched} match; this server does not mark protected rows`;
  return [totals, leftOut(request.target.filter), answer.truncated && TRUNCATED].filter(
    (line): line is string => !!line,
  );
}

const resultLine = (r: MemoryApplyResult) =>
  `${fmtInt(r.applied)} set to expire, ${fmtInt(r.refused)} refused, ${fmtInt(r.noop)} unchanged, ${fmtInt(r.failed)} failed`;

/** The previewed request and the server's answer to it. */
interface Preview {
  request: MemoryApplyBody;
  answer: MemoryApplyResult;
}

/** The previewed rows the write names: the ones that would expire, each at the version the
 *  preview showed. Null when a row carries no version: a server one release behind. */
function rowsToWrite(answer: MemoryApplyResult): Array<{ memory_key: string; version: string }> | null {
  const rows = [];
  for (const row of answer.rows) {
    if (row.status !== "would_apply") continue;
    if (!row.version_text) return null;
    rows.push({ memory_key: row.memory_key, version: row.version_text });
  }
  return rows;
}

export function BulkExpireDialog({
  identity,
  agents,
  agent,
  onClose,
  onExpired,
}: {
  /** The page's org and namespace. */
  identity: Pick<Identity, "org" | "namespace">;
  /** The agents the page has seen, as suggestions. */
  agents: readonly string[];
  /** The agent the dialog starts with; "" for none. */
  agent: string;
  onClose: () => void;
  /** A write was sent: the page's list reads again. */
  onExpired: () => void;
}) {
  const id = useId();
  const [form, setForm] = useState<Form>({
    agent,
    tag: "",
    type: "",
    keyPrefix: "",
    before: "",
    reason: "",
    ttl: 24 * HOUR,
    onExpire: "",
    leavePinned: true,
    leaveVerified: true,
    leaveFiles: false,
  });
  const [preview, setPreview] = useState<Preview | null>(null);
  // The answer of the write: it takes the form's and the preview's place.
  const [result, setResult] = useState<MemoryApplyResult | null>(null);
  const [busy, setBusy] = useState<"preview" | "write" | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);

  const runPreview = async (of: Form) => {
    if (busy !== null || missing(of)) return;
    const request = requestOf(of);
    setBusy("preview");
    setRefusal(null);
    try {
      const answer = await applyMemories(identity, request);
      setPreview({ request, answer });
    } catch (e) {
      setPreview(null);
      setRefusal(refusalOf(e, true));
    } finally {
      setBusy(null);
    }
  };

  // Any field but a box: the preview was of another request, so it and the write go.
  const edit = (patch: Partial<Form>) => {
    setForm((was) => ({ ...was, ...patch }));
    setPreview(null);
    setRefusal(null);
  };
  // A box changed under a preview previews again at once. No box is editable while a call
  // is out, so one preview is read at a time.
  const leave = (patch: Partial<Form>) => {
    const next = { ...form, ...patch };
    setForm(next);
    setRefusal(null);
    if (preview !== null) void runPreview(next);
  };

  const write = async () => {
    const named = preview === null ? null : rowsToWrite(preview.answer);
    if (busy !== null || preview === null || named === null) return;
    const { agent: of, action, expire, reason } = preview.request;
    setBusy("write");
    setRefusal(null);
    try {
      // The answer lists exactly the rows named: a row written since the preview is
      // refused in the server's words, and no other row is taken in.
      setResult(
        await applyMemories(identity, { agent: of, action, expire, reason, target: { rows: named }, dry_run: false }),
      );
    } catch (e) {
      setRefusal(refusalOf(e, false));
    } finally {
      setBusy(null);
      // A write cut short may have expired some rows, so the list reads again either way.
      onExpired();
    }
  };

  const rows = useMemo<ApplyShown[]>(() => {
    if (preview === null) return [];
    return (result ?? preview.answer).rows.map((row) => ({
      id: row.memory_key,
      row,
      outcome: outcomeOf(row, "expire"),
    }));
  }, [preview, result]);
  const lines = result !== null ? [resultLine(result)] : preview !== null ? previewLines(preview) : [];
  const answer = preview?.answer ?? null;
  // The write is offered only for a whole set with something to expire in it.
  const writeReason =
    answer === null
      ? null
      : answer.truncated
        ? TRUNCATED
        : answer.would_apply === 0
          ? "Every match is refused or unchanged."
          : rowsToWrite(answer) === null
            ? NO_VERSIONS
            : null;
  const offered = answer !== null && answer.matched > 0;
  const locked = busy !== null;
  const refused = (field: Field | null) => (refusal?.field === field ? refusal.text : null);

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !locked && onClose()}
      title="Expire by filter"
      className="w-full max-w-[720px]"
    >
      <form
        noValidate
        className="space-y-4"
        onSubmit={(e) => {
          e.preventDefault();
          if (!locked) void runPreview(form);
        }}
      >
        {result === null && (
          <>
            <div>
              <TextField
                id={`${id}agent`}
                label="Agent"
                value={form.agent}
                onChange={(v) => edit({ agent: v })}
                readOnly={locked}
                list={`${id}agents`}
                autoComplete="off"
                {...fieldError(`${id}agent-error`, refused("agent"))}
                aria-describedby={refused("agent") ? `${id}agent-hint ${id}agent-error` : `${id}agent-hint`}
              />
              <datalist id={`${id}agents`}>
                {agents.map((a) => (
                  <option key={a} value={a} />
                ))}
              </datalist>
              <p id={`${id}agent-hint`} className="mt-1 text-xs text-text-muted">
                Selects this agent's memories that are filed under no user and no session.
              </p>
            </div>
            <fieldset className="m-0 min-w-0 space-y-3 border-0 p-0">
              <legend className="mb-1 p-0 text-sm font-semibold">Select by</legend>
              <p className="m-0 text-xs text-text-muted">
                At least one of these. A memory is selected when it meets every one set.
              </p>
              <TextField
                id={`${id}tag`}
                label="Tag"
                value={form.tag}
                onChange={(v) => edit({ tag: v })}
                readOnly={locked}
                {...fieldError(`${id}tag-error`, refused("tag"))}
              />
              <Select
                id={`${id}type`}
                label="Type"
                value={form.type || ANY_TYPE}
                onSelect={(v) => edit({ type: v === ANY_TYPE ? "" : v })}
                disabled={locked}
                error={refused("type") ? <span id={`${id}type-error`}>{refused("type")}</span> : undefined}
                triggerProps={
                  refused("type") ? { "aria-invalid": true, "aria-describedby": `${id}type-error` } : undefined
                }
              >
                <Select.Item value={ANY_TYPE}>Any type</Select.Item>
                {RULE_TYPES.map((t) => (
                  <Select.Item key={t} value={t}>
                    {t}
                  </Select.Item>
                ))}
              </Select>
              <TextField
                id={`${id}prefix`}
                label="Key prefix"
                value={form.keyPrefix}
                onChange={(v) => edit({ keyPrefix: v })}
                readOnly={locked}
                className="font-mono"
                {...fieldError(`${id}prefix-error`, refused("keyPrefix"))}
              />
              <div>
                <Label htmlFor={`${id}before`} className="mb-1 block">
                  Created before
                </Label>
                <input
                  id={`${id}before`}
                  type="date"
                  value={form.before}
                  readOnly={locked}
                  aria-invalid={refused("before") ? true : undefined}
                  aria-describedby={refused("before") ? `${id}before-hint ${id}before-error` : `${id}before-hint`}
                  onChange={(e) => edit({ before: e.target.value })}
                />
                <p id={`${id}before-hint`} className="mt-1 text-xs text-text-muted">
                  Selects memories created before the start of this day in UTC.
                </p>
                {refused("before") && (
                  <p id={`${id}before-error`} className="mt-1 text-xs text-danger">
                    {refused("before")}
                  </p>
                )}
              </div>
            </fieldset>
            <TextField
              id={`${id}reason`}
              label="Reason"
              value={form.reason}
              onChange={(v) => edit({ reason: v })}
              readOnly={locked}
              maxLength={512}
              {...fieldError(`${id}reason-error`, refused("reason"))}
            />
            <div>
              <Select
                id={`${id}ttl`}
                label="Expire in"
                value={String(form.ttl)}
                onSelect={(v) => edit({ ttl: Number(v) })}
                disabled={locked}
                triggerProps={{ "aria-describedby": `${id}ttl-hint` }}
              >
                {EXPIRE_IN.map((o) => (
                  <Select.Item key={o.seconds} value={String(o.seconds)}>
                    {o.label}
                  </Select.Item>
                ))}
              </Select>
              <p id={`${id}ttl-hint`} className="mt-1 text-xs text-text-muted">
                {EXPIRE_IN_HINT}
              </p>
            </div>
            <AtExpiry
              id={`${id}at-expiry`}
              value={form.onExpire}
              onSelect={(v) => edit({ onExpire: v })}
              disabled={locked}
            />
            <div className="space-y-2">
              <Checkbox
                label="Leave out pinned"
                checked={form.leavePinned}
                disabled={locked}
                onCheckedChange={(c) => leave({ leavePinned: c === true })}
              />
              <Checkbox
                label="Leave out verified"
                checked={form.leaveVerified}
                disabled={locked}
                onCheckedChange={(c) => leave({ leaveVerified: c === true })}
              />
              <Checkbox
                label="Leave out memories with file rules"
                checked={form.leaveFiles}
                disabled={locked}
                onCheckedChange={(c) => leave({ leaveFiles: c === true })}
              />
            </div>
          </>
        )}
        {/* In place before an answer writes into it, so the totals and the result are announced. */}
        <div role="status" className="space-y-1 text-sm">
          {lines.map((line) => (
            <p key={line} className="m-0">
              {line}
            </p>
          ))}
        </div>
        {rows.length > 0 && <ApplyRowsTable name={ROWS_NAME} rows={rows} />}
        {refused(null) && <Alert role="alert" state="danger" text={refused(null) ?? ""} />}
        <ModalFooter>
          {result !== null ? (
            <Button type="primary" htmlType="button" onClick={onClose}>
              Done
            </Button>
          ) : (
            <>
              <Button type="secondary" htmlType="button" onClick={onClose} disabled={locked}>
                Cancel
              </Button>
              <Unavailable reason={missing(form)}>
                <Button
                  type={offered ? "secondary" : "primary"}
                  htmlType="submit"
                  loading={busy === "preview"}
                  disabled={busy === "write"}
                >
                  Preview
                </Button>
              </Unavailable>
              {answer !== null && offered && (
                <Unavailable reason={writeReason}>
                  <Button
                    type="primary"
                    htmlType="button"
                    loading={busy === "write"}
                    disabled={busy === "preview"}
                    onClick={() => void write()}
                  >
                    {`Expire ${fmtInt(answer.would_apply)} ${answer.would_apply === 1 ? "memory" : "memories"}`}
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
