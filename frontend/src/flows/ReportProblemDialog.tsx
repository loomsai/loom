import { useEffect, useRef, useState, type MouseEvent } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { getMemory, type Identity } from "../api";
import { getKnowledge } from "../api/knowledge";
import {
  CLOSED_STATES,
  CORRECTION_MAX,
  type NewReport,
  type NewReportSearch,
  PROBLEM_MAX,
  type ReportKind,
  submitReport,
} from "../api/reports";
import type { ItemTarget, ReviewedWrite } from "../api/stewardship";
import { Alert } from "../components/ui/Alert";
import { Loading } from "../components/ui/Loading";
import { Unavailable } from "../components/ui/Unavailable";
import { ChoiceGroup, type ChoiceOption } from "../components/ui/ChoiceGroup";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { isModifiedClick } from "../lib/graphLink";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsentNotMissing } from "../lib/opAbsent";
import { CITES_CHECK_RESULT } from "../lib/reportWords";
import { navigationHref, useStore } from "../lib/state";
import { randomId } from "../views/assistant/conversations";

const FIRST_LINE = "Asks the namespace's administrators to correct this. Nothing changes now.";
const MISSING_TITLE = "Report missing knowledge";
const MISSING_FIRST_LINE = "Asks the namespace's administrators to add this. Nothing changes now.";
const AS_NOW = "This report is about the item as it reads now.";
const CHANGED_SINCE_RUN = "This item changed since the run read it.";
const FILED = "Problem report filed";
const ALREADY = "You already reported this";
const CLOSED =
  "Nothing was filed: a report you filed in these words before is closed. Describe the problem in other words to file a new one.";
const CHANGED =
  "This item changed since it was read. Nothing was filed: close this, read the item again, then report what is wrong with it.";
const NO_REPORTS = "Reports are not available on this deployment yet.";
const GONE = {
  memory: "This memory is gone: it was deleted, renamed or replaced. A report names an item that can be read.",
  document: "This document is gone: it was deleted or moved. A report names an item that can be read.",
};

type Kind = Exclude<ReportKind, "missing">;
const KINDS: readonly ChoiceOption<Kind>[] = [
  { value: "incorrect", label: "Incorrect", hint: "It was never right." },
  { value: "outdated", label: "Out of date", hint: "It was right once and no longer is." },
];

/** What a report names: the memory row or the document copy, and the revision of it. */
type Named = Pick<
  NewReport,
  | "target_kind"
  | "target_key"
  | "agent"
  | "user_id"
  | "session_id"
  | "target_version"
  | "target_sha256"
  | "target_doc_id"
>;

/** The item as the dialog read it: what a report of it names, and its revision as text. */
interface ReadNow {
  named: Named;
  revision: string;
}

export interface ReportProblemProps {
  /** The namespace that holds the item: the report is filed there. */
  place: Pick<Identity, "org" | "namespace">;
  target: ItemTarget;
  /** What the item is called where the dialog opens; its key or address without one. An
   *  imported copy's address is a hash, so its row passes the document's title. */
  name?: string;
  /** What names the write on screen. A write that names no revision is read when the
   *  dialog opens: a memory with no `version`, a document with no `docId`. A passage hit
   *  carries its revision and no `docId`; a run's read list holds what the run read, never
   *  what the item holds now, so its host names neither. A memory write with a `sha256` and
   *  no `version` is text the host shows without its exact version: the row read must hold
   *  that hash, or nothing is filed. */
  read: { write: ReviewedWrite };
  /** The user and session of a memory row that is not the namespace's shared one. */
  owner?: { user_id: string; session_id: string };
  /** A report from a run's read list: the run's id when the run's namespace holds the
   *  item, and the revisions the run read. `read` is null when the record cannot show that
   *  the item changed: for a memory, and for a document with a read on record without its
   *  revision. */
  run?: { id?: string; read: readonly string[] | null };
  /** The `result_id` of a schema check result the report cites as evidence: the form says
   *  so, because a report sends no reference its filer was not shown. */
  checkResult?: string;
  onClose: () => void;
}

/** A report that knowledge is missing. It names no item: it is filed in the namespace the
 *  search read and names that search, never its query. */
export interface ReportMissingProps {
  place: Pick<Identity, "org" | "namespace">;
  /** The search that found nothing usable. */
  search: NewReportSearch;
  onClose: () => void;
}

/** What a report of missing knowledge names: no item. */
const NO_ITEM: Named = {};

/** What the host's write names, or null when it names no revision. */
function onScreen(target: ItemTarget, write: ReviewedWrite, owner: ReportProblemProps["owner"]): Named | null {
  if (target.kind === "memory" && write.kind === "memory" && write.version)
    return {
      target_kind: "memory",
      target_key: target.key,
      agent: target.agent,
      user_id: owner?.user_id ?? "-",
      session_id: owner?.session_id ?? "-",
      // The decimal text the read served: a number would round it.
      target_version: write.version,
      target_sha256: write.sha256,
    };
  if (target.kind === "document" && write.kind === "document" && write.docId)
    return {
      target_kind: "document",
      target_key: target.uri,
      target_doc_id: write.docId,
      target_version: write.revision,
    };
  return null;
}

/** The item as it reads now; null for one that is gone. */
async function readNow(
  place: ReportProblemProps["place"],
  target: ItemTarget,
  write: ReviewedWrite,
  owner: ReportProblemProps["owner"],
  signal: AbortSignal,
): Promise<ReadNow | null> {
  if (target.kind === "document") {
    const doc = await getKnowledge(place, target.uri, { signal });
    if (!doc.found) return null;
    const revision = doc.revision ?? 0;
    return {
      named: {
        target_kind: "document",
        target_key: target.uri,
        // The copy that is served now. With the revision a passage was read from, the
        // server refuses the report when that copy holds another revision.
        target_doc_id: doc.doc_id ?? "",
        target_version: (write.kind === "document" && write.revision) || revision,
      },
      revision: String(revision),
    };
  }
  const row = await getMemory({ ...place, agent: target.agent, ...owner }, target.key, { signal });
  if (!row.found) return null;
  return {
    named: {
      target_kind: "memory",
      target_key: target.key,
      // The row the read found: under agent `*` it is some agent's.
      agent: row.agent || target.agent,
      user_id: row.user_id || "-",
      session_id: row.session_id || "-",
      target_version: row.version_text ?? undefined,
      target_sha256: row.content_sha256 || undefined,
    },
    revision: row.version_text ?? "",
  };
}

/**
 * A person's report that a memory or a document is incorrect or out of date. It files one
 * report in the namespace that holds the item, about the revision on screen, and writes
 * nothing else: the item stays as it is until an administrator of that namespace acts.
 *
 * Opened with a search and no item, it reports that knowledge is missing: it asks what is
 * missing, reads nothing, and files the report with the search as its host names it.
 *
 * After the submit it says what the server answered: a report that is filed, a report the
 * person filed before in the same words that is taken or waits for evidence, or nothing
 * filed because that earlier report is closed. A report the server refuses because the
 * item changed is said and never sent again with a newer revision. A failure keeps what
 * was typed.
 *
 * One idempotency key covers one report: a second press, or a retry after a lost answer,
 * files nothing more. Other words are another report and take another key.
 *
 * Its caller opens it only for a person who can write the namespace; the server refuses
 * anyone else.
 */
export function ReportProblemDialog(props: ReportProblemProps | ReportMissingProps) {
  const { place, onClose } = props;
  const mounted = useMounted();
  const item = "target" in props ? props : null;
  const search = "search" in props ? props.search : undefined;
  const target = item?.target;
  const run = item?.run;
  const checkResult = item?.checkResult;
  const held = item ? onScreen(item.target, item.read.write, item.owner) : NO_ITEM;
  // undefined while the item is read; null for an item that is gone.
  const [now, setNow] = useState<ReadNow | null | undefined>(undefined);
  const [readError, setReadError] = useState<unknown>(null);
  const [kind, setKind] = useState<Kind | "">("");
  const [problem, setProblem] = useState("");
  const [correction, setCorrection] = useState("");
  // A submit is out: the button is disabled, so a second press sends nothing.
  const [busy, setBusy] = useState(false);
  // The key of the report last sent, with the body it was sent with.
  const sent = useRef({ body: "", key: "" });
  const [filed, setFiled] = useState<{ id: string; fresh: boolean } | null>(null);
  const [refusal, setRefusal] = useState<"changed" | "closed" | "absent" | null>(null);
  const [failure, setFailure] = useState<string | null>(null);
  const outcome = useRef<HTMLDivElement>(null);
  const address = target ? (target.kind === "document" ? target.uri : target.key) : "";
  const reads = held === null;

  useAbortableEffect(
    async (signal, live) => {
      if (!reads || !item) return;
      try {
        const got = await readNow(place, item.target, item.read.write, item.owner, signal);
        if (!live()) return;
        setNow(got);
        // The host showed another text than the row holds now: the report would be about
        // words its reader did not see.
        const shown = item.read.write.kind === "memory" ? item.read.write.sha256 : "";
        if (got && shown && got.named.target_sha256 !== shown) setRefusal("changed");
      } catch (e) {
        if (live()) setReadError(e);
      }
    },
    [reads, place.org, place.namespace, target?.kind, address, target?.kind === "memory" ? target.agent : ""],
  );

  // The form's controls go with the answer: the link to the report takes the focus.
  useEffect(() => {
    if (filed) outcome.current?.querySelector("a")?.focus();
  }, [filed]);

  const named = held ?? now?.named ?? null;
  const words = problem.trim();
  // A report with no item is of one kind; a report of an item asks which.
  const filedAs: ReportKind | "" = item ? kind : "missing";
  const file = async () => {
    if (!named || !filedAs || !words || busy) return;
    const fix = correction.trim();
    const report: NewReport = {
      ...named,
      kind: filedAs,
      problem: words,
      ...(fix ? { suggested_correction: fix } : {}),
      ...(run?.id ? { run_id: run.id } : {}),
      ...(search ? { search } : {}),
      ...(checkResult ? { evidence: [`schema_check:${checkResult}`] } : {}),
    };
    const body = JSON.stringify(report);
    if (sent.current.body !== body) sent.current = { body, key: randomId() };
    setBusy(true);
    setFailure(null);
    setRefusal(null);
    try {
      const answer = await submitReport(place, report, { idempotencyKey: sent.current.key });
      if (!mounted.current) return;
      // The same words about the same item answer with the report filed before. A closed
      // one asks nothing of an administrator, so nothing is said to be filed.
      if (CLOSED_STATES.includes(answer.state)) setRefusal("closed");
      else setFiled({ id: answer.report_id, fresh: answer.state === "open" });
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.code === "PRECONDITION_FAILED") setRefusal("changed");
      else if (isOpAbsentNotMissing(e)) setRefusal("absent");
      else setFailure(errorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  // The report's address: the Reports tab of the namespace that holds the item.
  const query: Record<string, string> = { tab: "reports", report: filed?.id ?? "" };
  // The revision on screen cannot be reported once the server said the item holds another.
  const gone = target && named === null && now === null ? GONE[target.kind] : null;
  const fileReason = gone ?? (refusal === "changed" ? CHANGED : null);
  const close = (
    <Button type={filed ? "primary" : "secondary"} htmlType="button" onClick={onClose} disabled={busy}>
      {filed || refusal === "absent" ? "Close" : "Cancel"}
    </Button>
  );
  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={item ? `Report a problem · ${item.name ?? address}` : MISSING_TITLE}
      description={item ? FIRST_LINE : MISSING_FIRST_LINE}
      className="w-full max-w-[560px]"
    >
      <div className="space-y-4">
        {filed ? (
          <div ref={outcome} className="space-y-2">
            <Alert role="status" state={filed.fresh ? "success" : "info"} text={filed.fresh ? FILED : ALREADY} />
            <Link
              href={navigationHref("admin:review_queue", query, place.namespace)}
              // A plain click opens the report here; a modified one is the browser's.
              onClick={(e: MouseEvent) => {
                if (isModifiedClick(e)) return;
                e.preventDefault();
                onClose();
                useStore.getState().navigate("admin:review_queue", { query, namespace: place.namespace });
              }}
            >
              Open the report
            </Link>
          </div>
        ) : refusal === "absent" ? (
          <p className="m-0 text-sm text-text-muted">{NO_REPORTS}</p>
        ) : readError ? (
          <Alert role="alert" state="danger" text={`Couldn't read the item: ${errorLine(readError, { read: true })}`} />
        ) : named === null && now === undefined ? (
          <Loading label="Reading the item" />
        ) : named === null ? (
          <p className="m-0 text-sm">{gone}</p>
        ) : (
          <>
            {checkResult && <p className="m-0 text-sm text-text-muted">{CITES_CHECK_RESULT}</p>}
            {run && now && (
              <p className="m-0 text-sm text-text-muted">
                {run.read && !run.read.includes(now.revision) ? `${AS_NOW} ${CHANGED_SINCE_RUN}` : AS_NOW}
              </p>
            )}
            {item && (
              <ChoiceGroup<Kind | "">
                label="What kind of problem"
                value={kind}
                onChange={setKind}
                options={KINDS}
                disabled={busy}
              />
            )}
            <TextAreaField
              id="report-problem-words"
              label={item ? "What is wrong (required)" : "What is missing (required)"}
              value={problem}
              onChange={setProblem}
              rows={3}
              maxLength={PROBLEM_MAX}
              disabled={busy}
            />
            <TextAreaField
              id="report-problem-correction"
              label="What it should say (optional)"
              value={correction}
              onChange={setCorrection}
              rows={3}
              maxLength={CORRECTION_MAX}
              disabled={busy}
            />
            {refusal === "changed" && <Alert role="alert" state="warning" text={CHANGED} />}
            {refusal === "closed" && <Alert role="alert" state="warning" text={CLOSED} />}
            {failure && <Alert role="alert" state="danger" text={failure} />}
          </>
        )}
      </div>
      <ModalFooter>
        {close}
        {!filed && refusal !== "absent" && !readError && (
          <Unavailable reason={fileReason}>
            <Button
              type="primary"
              htmlType="button"
              onClick={() => void file()}
              disabled={busy || (!fileReason && (!named || !filedAs || !words))}
              loading={busy}
            >
              File report
            </Button>
          </Unavailable>
        )}
      </ModalFooter>
    </Modal>
  );
}
