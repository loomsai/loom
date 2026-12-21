import { useId, useRef, useState, type FormEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import { getMemory } from "../../api";
import { getKnowledge } from "../../api/knowledge";
import { REASON_MAX, updateReport, type ReportDetail, type ReportResolution } from "../../api/reports";
import { toast } from "../../components/Toast";
import { Alert, ChoiceGroup, fieldError, ListTime, Loading, MetaList, MetaRow, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import { Modal, ModalFooter } from "../../components/ui/Modal";
import { ApiError } from "../../lib/errors";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { REPORT_REASON_WORDS, resolveFailureWords, TARGET_UNREADABLE } from "../../lib/reportReasons";
import { reviewDecided } from "../../lib/state";
import {
  CHANGED_ELSEWHERE,
  RESOLVE_LEAVES_OPEN,
  RESOLVE_NOTE,
  RESOLVE_NOTE_HINT,
  WRITING,
} from "../../lib/reportWords";
import { versionTime } from "../../lib/versionTime";

/** What the read of the reported item answered. `failed` with no error is an answer that
 *  carries no exact revision. */
type Served = { at: "loading" } | { at: "read"; revision: string } | { at: "gone" } | { at: "failed"; error?: unknown };

const HOLDERS = [
  { value: "memory", label: "A memory" },
  { value: "document", label: "A document" },
] as const;
type Holder = (typeof HOLDERS)[number]["value"];

/** The op's bounds: `resolution_key` and `resolution_agent` of `knowledge.reports.update`. */
const KEY_MAX = 512;
const AGENT_MAX = 256;

type Scope = { org: string; namespace: string };

/** An unset part of an identity tuple is stored as '-'. */
const part = (value: string | null | undefined) => value || "-";

/**
 * The revision of the reported item that readers are served now, as the exact text the
 * read answered: a memory's `version_text`, never the number beside it, which is rounded
 * above 2^53, and a document's revision number. A memory is read under the whole identity
 * tuple of the row the report is about; `memory.get` may answer the same user's row under
 * another agent, which is not that row and reads as an item that is gone.
 */
async function servedRevision(scope: Scope, report: ReportDetail, signal: AbortSignal): Promise<Served> {
  const key = report.target_key ?? "";
  if (report.target_kind === "document") {
    const doc = await getKnowledge(scope, key, { signal });
    if (!doc.found) return { at: "gone" };
    return doc.revision == null ? { at: "failed" } : { at: "read", revision: String(doc.revision) };
  }
  const tuple = {
    agent: report.target_agent ?? "",
    user_id: part(report.target_user_id),
    session_id: part(report.target_session_id),
  };
  const row = await getMemory({ ...scope, ...tuple }, key, { signal });
  const same =
    row.agent === tuple.agent && part(row.user_id) === tuple.user_id && part(row.session_id) === tuple.session_id;
  if (!row.found || !same) return { at: "gone" };
  return row.version_text ? { at: "read", revision: row.version_text } : { at: "failed" };
}

/** A revision as a person reads it: a memory's as the time its row was written, with the
 *  version's digits beside it; a document's, and text that is no write time, as it is. */
function Revision({ memory, text }: { memory: boolean; text: string }) {
  const written = memory ? versionTime(text) : null;
  if (!written) return <span className="font-mono">{text || "—"}</span>;
  return (
    <span className="flex flex-wrap items-baseline gap-x-2">
      <ListTime time={written} />
      <span className="font-mono text-text-muted">{text}</span>
    </span>
  );
}

export interface ReportResolveDialogProps {
  org: string;
  namespace: string;
  /** The report as the dialog under this one read it. */
  report: ReportDetail;
  /** A correction the report's dialog lists is open: a resolve leaves it so, which the
   *  form says. */
  correctionOpen: boolean;
  /** Read the report again, and the list behind it. Settles when the report's read does. */
  onChanged: () => Promise<void>;
  onClose: () => void;
}

/**
 * Resolve one report, in the form its target chooses.
 *
 * A report about a memory or a document is resolved with the revision readers are served
 * now. The dialog reads the item once, under the caller's token, and sends the revision the
 * read answered, so nobody types one. It shows no content of the item. It sends nothing
 * when the read fails, finds no row, finds a row under another identity tuple or carries no
 * exact revision, and it compares the served revision with the reported one as text, for
 * equality only: whether a revision is published and accepted is the server's rule.
 *
 * A report with no target is resolved with a reference to what now holds the knowledge: a
 * memory at a key (the namespace's shared copy, or the row of one agent) or a document at
 * an address. The dialog reads nothing first: the server reads the item and its revision.
 *
 * Both forms take an optional note, sent trimmed as the resolve's `reason` when it is not
 * empty: the report shows it to its reporter with the resolution.
 *
 * Every resolve names the version of the report on screen. One runs at a time, and nothing
 * is sent again without a press. A refusal is one alert in the dialog, in the words of the
 * rule the server names (`resolveFailureWords`), and the dialog stays open with what was
 * typed. After a version conflict the report is read again and the next press names its
 * new version; a report that was not found closes the dialog.
 */
export function ReportResolveDialog({
  org,
  namespace,
  report,
  correctionOpen,
  onChanged,
  onClose,
}: ReportResolveDialogProps) {
  const isItem = !!report.target_kind;
  const memory = report.target_kind === "memory";
  const reported = report.target_version_text ?? "";
  const [served, setServed] = useState<Served>({ at: "loading" });
  // Bumped to read the item again: by Retry, and after a resolve named a revision that
  // readers are no longer served.
  const [again, setAgain] = useState(0);
  const [holder, setHolder] = useState<Holder>("memory");
  const [key, setKey] = useState("");
  const [agent, setAgent] = useState("");
  const [address, setAddress] = useState("");
  const [note, setNote] = useState("");
  // The field error shows from the first press on.
  const [checked, setChecked] = useState(false);
  const [busy, setBusy] = useState(false);
  const [line, setLine] = useState<string | null>(null);
  // Set before the first render that shows `busy`: a second press in the same turn sends nothing.
  const inFlight = useRef(false);
  const mounted = useMounted();
  const id = useId();

  useAbortableEffect(
    async (signal, live) => {
      if (!isItem) return;
      setServed({ at: "loading" });
      try {
        const answer = await servedRevision({ org, namespace }, report, signal);
        if (live()) setServed(answer);
      } catch (error) {
        if (live()) setServed({ at: "failed", error });
      }
    },
    // The row the report is about, not the report's version: a report read again is the same item.
    [
      org,
      namespace,
      report.target_kind,
      report.target_key,
      report.target_agent,
      report.target_user_id,
      report.target_session_id,
      again,
    ],
  );

  const send = async (resolution: ReportResolution) => {
    if (inFlight.current) return;
    inFlight.current = true;
    setBusy(true);
    setLine(null);
    const reason = note.trim();
    try {
      await updateReport({ org, namespace }, report.report_id, {
        action: "resolve",
        ...resolution,
        ...(reason ? { reason } : {}),
        expected_version: report.version,
      });
      reviewDecided();
      // Said only on the report it is about: the dialog under this one may have left it.
      if (mounted.current) {
        toast("Resolved", "ok");
        onClose();
      }
      await onChanged();
    } catch (e) {
      const refusal = e instanceof ApiError ? e : null;
      if (refusal?.status === 404) {
        // The report is not there: the dialog under this one says so once it has read.
        if (mounted.current) onClose();
        await onChanged();
      } else if (refusal?.status === 409 && refusal.code === "PRECONDITION_FAILED") {
        // The report is at another version: it is read again and shown, and nothing is resent.
        setLine(CHANGED_ELSEWHERE);
        await onChanged();
      } else {
        setLine(resolveFailureWords(e, isItem ? "item" : "reference"));
        // The revision on screen is no longer the served one: it is read again, not resent.
        if (refusal?.detail.reason === "not_served_revision") setAgain((n) => n + 1);
      }
    } finally {
      inFlight.current = false;
      if (mounted.current) setBusy(false);
    }
  };

  const unchanged = served.at === "read" && served.revision === reported;
  // Why the item's form sends nothing; null when it can send.
  const unsendable = !isItem
    ? null
    : served.at === "loading"
      ? "Wait for the item to be read."
      : served.at === "gone"
        ? TARGET_UNREADABLE
        : served.at === "failed"
          ? "The item could not be read."
          : unchanged
            ? REPORT_REASON_WORDS.not_newer
            : null;

  const named = (holder === "memory" ? key : address).trim();
  const fieldId = `${id}${holder}`;
  const submit = (e: FormEvent) => {
    e.preventDefault();
    if (busy) return;
    if (isItem) {
      if (served.at === "read" && !unchanged) void send({ resolution_revision: served.revision });
      return;
    }
    if (!named) {
      setChecked(true);
      document.getElementById(fieldId)?.focus();
      return;
    }
    const under = agent.trim();
    void send(
      holder === "document"
        ? { resolution_kind: "document", resolution_key: named }
        : under
          ? { resolution_kind: "memory", resolution_key: named, resolution_agent: under }
          : { resolution_kind: "shared", resolution_key: named },
    );
  };

  return (
    <Modal
      open
      // Escape, Close and a press beside the dialog do nothing while the write runs.
      onOpenChange={(open) => !open && !busy && onClose()}
      title="Resolve this report"
      description={
        isItem
          ? "Record the revision that corrected the reported item."
          : "Name the memory or document that now holds the knowledge."
      }
      className="w-full max-w-[520px]"
      // Over the report's own dialog.
      layer="confirm"
      // The item's form has one field, and it is optional: the reader starts at the dialog,
      // where the two revisions are read first, not in the note.
      initialFocus={isItem ? "dialog" : "first"}
    >
      <form noValidate className="space-y-4" onSubmit={submit}>
        {/* In view when the dialog opens, so a status and no alert. */}
        {correctionOpen && <Alert role="status" state="warning" text={RESOLVE_LEAVES_OPEN} />}
        {isItem ? (
          <>
            <MetaList>
              <MetaRow label="Reported revision">
                <Revision memory={memory} text={reported} />
              </MetaRow>
              <MetaRow label="Served now">
                {served.at === "loading" ? (
                  <Loading label="Reading the item" layout="inline" />
                ) : served.at === "read" ? (
                  <Revision memory={memory} text={served.revision} />
                ) : (
                  "—"
                )}
              </MetaRow>
            </MetaList>
            <p className="m-0 text-sm">
              Resolving records the revision readers are served now as the one that corrected the item.
            </p>
            {served.at === "gone" && <Alert state="info" text={TARGET_UNREADABLE} />}
            {unchanged && <Alert state="info" text={REPORT_REASON_WORDS.not_newer} />}
            {served.at === "failed" && (
              <div role="alert" className="space-y-3">
                <p className="m-0 text-sm">
                  Couldn't read the item:{" "}
                  {served.error === undefined
                    ? "the answer names no exact revision."
                    : errorLine(served.error, { read: true })}
                </p>
                <Button type="secondary" htmlType="button" onClick={() => setAgain((n) => n + 1)}>
                  Retry
                </Button>
              </div>
            )}
          </>
        ) : (
          <>
            <ChoiceGroup
              label="What now holds the knowledge?"
              value={holder}
              onChange={(next) => {
                setHolder(next);
                setChecked(false);
              }}
              options={HOLDERS}
              disabled={busy}
              inline
            />
            {holder === "memory" ? (
              <>
                <TextField
                  id={fieldId}
                  type="text"
                  label="Key"
                  value={key}
                  onChange={setKey}
                  readOnly={busy}
                  maxLength={KEY_MAX}
                  autoComplete="off"
                  spellCheck={false}
                  {...fieldError(`${id}error`, checked && !named ? "Enter the key." : null)}
                />
                <div>
                  <TextField
                    type="text"
                    label="Agent"
                    value={agent}
                    onChange={setAgent}
                    readOnly={busy}
                    maxLength={AGENT_MAX}
                    autoComplete="off"
                    spellCheck={false}
                    aria-describedby={`${id}hint`}
                  />
                  <p id={`${id}hint`} className="m-0 mt-1 text-xs text-text-muted">
                    Leave empty for a fact shared with every agent
                  </p>
                </div>
              </>
            ) : (
              <TextField
                id={fieldId}
                type="text"
                label="Address"
                value={address}
                onChange={setAddress}
                readOnly={busy}
                maxLength={KEY_MAX}
                autoComplete="off"
                spellCheck={false}
                {...fieldError(`${id}error`, checked && !named ? "Enter the address." : null)}
              />
            )}
          </>
        )}
        <div>
          <TextAreaField
            label={RESOLVE_NOTE}
            value={note}
            onChange={setNote}
            readOnly={busy}
            maxLength={REASON_MAX}
            rows={2}
            aria-describedby={`${id}note`}
          />
          <p id={`${id}note`} className="m-0 mt-1 text-xs text-text-muted">
            {RESOLVE_NOTE_HINT}
          </p>
        </div>
        {line && <Alert role="alert" state="danger" text={line} />}
        <ModalFooter>
          <Unavailable reason={busy ? WRITING : null}>
            <Button type="secondary" htmlType="button" onClick={onClose}>
              Cancel
            </Button>
          </Unavailable>
          <Unavailable reason={unsendable}>
            <BusyButton type="primary" htmlType="submit" busy={busy}>
              Resolve
            </BusyButton>
          </Unavailable>
        </ModalFooter>
      </form>
    </Modal>
  );
}
