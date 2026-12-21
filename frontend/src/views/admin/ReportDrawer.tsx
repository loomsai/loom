import { lazy, Suspense, useEffect, useId, useRef, useState, type ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { Link } from "@clickhouse/click-ui/Link";
import { getReport, type ReportDetail } from "../../api/reports";
import { AgentBadge, NameBadge } from "../../components/AgentBadge";
import { CopyButton } from "../../components/CopyButton";
import { PageLink, referencePage } from "../../components/PageLink";
import { Alert, ListTime, Loading, MetaList, MetaRow, SectionHeading, Tip } from "../../components/ui";
import { Modal } from "../../components/ui/Modal";
import { errorLine } from "../../lib/errorWords";
import { useAbortableEffect } from "../../lib/hooks";
import { focusViewHeading } from "../../lib/place";
import { kindLabel, noItemWords, removalAsk, requesterOutcome, stateLabel, stateTone } from "../../lib/reportWords";
import { REVISION_RUNS_RELEASE_BEHIND, RUNS_OF_REVISION } from "../../lib/runsWords";
import { useStore } from "../../lib/state";
import { versionTime } from "../../lib/versionTime";
import { ReportActions } from "./ReportActions";
import { ReportCorrections, useReportCorrections } from "./ReportCorrections";
import { ReportSearch } from "./ReportSearch";
import { useReportNames } from "./reportNames";

// The served revisions of the item a report is about load when the section first opens.
const ServedRevisions = lazy(() => import("../../flows/ServedRevisions").then((m) => ({ default: m.ServedRevisions })));

// The server withholds the words written about an item, which may quote it, in two cases:
// the caller cannot read the item now, or it is a mirrored document that changed since the
// report. Each has its own sentence: "cannot be read" would be untrue of the second.
const WORDS_UNREADABLE =
  "The reporter's words and the maintainer's reason are not shown while the item cannot be read.";
const WORDS_CHANGED =
  "The reporter's words and the maintainer's reason are not shown: the document changed since the report was filed.";
const REASON_UNREADABLE = "The maintainer's reason is not shown while the item cannot be read.";
const REASON_CHANGED = "The maintainer's reason is not shown: the document changed since the report was filed.";

/** The states a maintainer's reason must exist in: an empty one there was withheld, or
 *  cleared by an erasure, which reads the same. */
const REASONED = new Set(["needs_evidence", "dismissed"]);
const REASON_LABEL: Record<string, string> = { needs_evidence: "Evidence asked for", dismissed: "Dismissed because" };

const TEXT = "m-0 whitespace-pre-wrap break-words text-sm";

export interface ReportDrawerProps {
  org: string;
  namespace: string;
  /** The report the address names, or null for none. */
  reportId: string | null;
  onClose: () => void;
  /** Open another report in this one's place. */
  onOpen: (reportId: string) => void;
  /** Told whether the notice for a report that was not found stands in the dialog's place. */
  onMissing?: (missing: boolean) => void;
  /** Told that the open report was written, or that a refused act may mean it changed
   *  elsewhere: what lists it may be out of date. */
  onChanged?: () => void;
}

/**
 * One problem report in a dialog over the list: what was reported, about which item and
 * revision, by whom, the corrections opened on it (`ReportCorrections`), what a maintainer
 * decided, and the acts the caller may take on it (`ReportActions`). It reads when a report
 * is named, when another is, on Retry, after a write from the memory drawer, after an act
 * and after a refused act that may mean the report changed elsewhere.
 *
 * The page shows what the server answers and derives nothing from it: a withheld field has
 * its sentence, and a report that does not exist and one the caller may not read are one
 * notice above the list, never a dialog. While the memory drawer is open the dialog is
 * closed, since it would cover the drawer; the address keeps the report, so it opens again
 * when the drawer closes.
 */
export function ReportDrawer({ org, namespace, reportId, onClose, onOpen, onMissing, onChanged }: ReportDrawerProps) {
  const inspectedMemoryKey = useStore((s) => s.inspectedMemoryKey);
  // Bumped by every write the memory drawer makes: the item may have changed under the report.
  const memoriesVersion = useStore((s) => s.memoriesVersion);
  // The newest answer, with the id it is for; `report` is null for one that was not found.
  const [read, setRead] = useState<{ id: string; report: ReportDetail | null } | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [retry, setRetry] = useState(0);

  const load = (id: string, signal?: AbortSignal) =>
    getReport({ org, namespace }, id, { signal }).then((r) => ({ id, report: r.found ? (r.report ?? null) : null }));

  // Two reads of the open report can be in flight at once (one after a memory write or a
  // Retry, one after an act). Each takes a number, and only the newest one's answer is drawn:
  // an older read that answers late would put the report back as it was before the act.
  const newest = useRef(0);
  useAbortableEffect(
    (signal, live) => {
      const mine = ++newest.current;
      setError(null);
      if (!reportId) return void setRead(null);
      load(reportId, signal)
        .then((answer) => live() && newest.current === mine && setRead(answer))
        .catch((e: unknown) => live() && newest.current === mine && setError(e));
    },
    [org, namespace, reportId, retry, memoriesVersion],
  );

  // The report the dialog is on now: an answer about another one is dropped.
  const place = `${org}/${namespace}/${reportId ?? ""}`;
  const current = useRef(place);
  current.current = place;
  /** Read the open report again after an act on it or a refusal that may mean it changed,
   *  with the report on screen meanwhile. An act on a report the dialog has left reads nothing. */
  const reread = async () => {
    if (!reportId || current.current !== place) return;
    const mine = ++newest.current;
    const drawn = () => current.current === place && newest.current === mine;
    try {
      const answer = await load(reportId);
      if (drawn()) {
        // The failure on screen, if any, is an older read's.
        setError(null);
        setRead(answer);
      }
    } catch (e) {
      if (drawn()) setError(e);
    }
  };

  // Another report's answer is not this one's: it reads as loading.
  const answer = reportId && read?.id === reportId ? read : null;
  const missing = !error && answer !== null && answer.report === null;
  // The notice is no dialog: the list under it keeps its keys.
  useEffect(() => {
    onMissing?.(missing);
  }, [missing, onMissing]);

  if (!reportId) return null;
  // One state for a report that is not there and one the caller may not read, and nothing
  // of the address in it.
  if (missing)
    return (
      <Alert
        role="status"
        state="info"
        text="This report does not exist, or it is not yours."
        dismissible
        onDismiss={() => {
          onClose();
          // The button pressed leaves with the notice.
          focusViewHeading();
        }}
      />
    );
  return (
    <Modal
      open={!inspectedMemoryKey}
      onOpenChange={(open) => !open && onClose()}
      title="Problem report"
      description="What was reported, and what was decided about it."
      className="w-full max-w-[720px]"
      // The reader starts at the report, not on its first link.
      initialFocus="dialog"
    >
      {error ? (
        <div role="alert" className="space-y-3">
          <p className="m-0 text-sm">Couldn't load this report: {errorLine(error, { read: true })}</p>
          <Button type="secondary" htmlType="button" onClick={() => setRetry((n) => n + 1)}>
            Retry
          </Button>
        </div>
      ) : answer?.report ? (
        <ReportBody
          report={answer.report}
          org={org}
          namespace={namespace}
          onOpen={onOpen}
          onChanged={() => {
            onChanged?.();
            return reread();
          }}
        />
      ) : (
        <Loading label="Loading report" />
      )}
    </Modal>
  );
}

/** A reported revision in words, the same on every surface of the Reports tab. A memory's
 *  is the time its row was written (`time`, ISO), read from the decimal text so no digit
 *  is rounded, and the text itself where it is no write time; a document's is its number.
 *  Null where there is none to show. */
export function revisionWords(
  kind: string | undefined,
  text: string,
): { time: string } | { words: string; mono: boolean } | null {
  if (kind === "document") return text ? { words: `Revision ${text}`, mono: false } : null;
  const written = versionTime(text);
  if (written) return { time: written };
  return text && text !== "0" ? { words: text, mono: true } : null;
}

/** The revision a report was filed about, drawn from `revisionWords`; `quiet` as
 *  `ListTime` takes it, for a table row. */
export function reportedRevision(kind: string | undefined, text: string, quiet?: boolean): ReactNode {
  const revision = revisionWords(kind, text);
  if (revision === null) return null;
  if ("time" in revision) return <ListTime time={revision.time} quiet={quiet} />;
  return revision.mono ? <span className="font-mono">{revision.words}</span> : revision.words;
}

/** What a report was resolved with: the revision that corrected the item, drawn as the
 *  reported one is, or the maintainer's words, as written. */
function resolvedWith(kind: string | undefined, text: string): ReactNode {
  if (kind === "document" && /^\d+$/.test(text)) return `Revision ${text}`;
  const written = kind === "memory" ? versionTime(text) : null;
  return written ? <ListTime time={written} /> : text;
}

const REFERENCE_LABEL: Record<string, string> = {
  memory: "Memory",
  shared: "Shared memory",
  document: "Document",
};

/** No read serves a shared copy by its key, so a shared reference opens the memory at the
 *  key under any agent: the tip says what opens, which is not the copy the label names. */
const SHARED_OPENS = "Open the memory at this key";

/** What a report with no target was resolved with: the memory or document that holds the
 *  knowledge, and the revision the server read there, a memory's as its write time. The
 *  key opens the item with `open`; a kind this build does not know has none. */
function resolvedBy(report: ReportDetail, open: (() => void) | null): ReactNode {
  const kind = report.resolution_kind;
  if (!kind) return null;
  const text = report.resolution_revision ?? "";
  const written = kind === "document" ? null : versionTime(text);
  return (
    <span className="flex flex-wrap items-center gap-x-2">
      <span>{REFERENCE_LABEL[kind] ?? kind}</span>
      {open ? (
        <Tip content={SHARED_OPENS} disabled={kind !== "shared"}>
          <Link
            component="button"
            type="button"
            size="sm"
            weight="mono"
            className="max-w-full break-all text-left"
            onClick={open}
          >
            {report.resolution_key}
          </Link>
        </Tip>
      ) : (
        <span className="break-all font-mono">{report.resolution_key}</span>
      )}
      {report.resolution_agent && <AgentBadge agent={report.resolution_agent} />}
      {written ? <ListTime time={written} /> : /^[1-9]\d*$/.test(text) && <span>Revision {text}</span>}
    </span>
  );
}

/** The runs that were served the revisions of the item a report names, folded until a person
 *  opens it and folded again for every report and for a report that changed: the read is made
 *  on the first open, by the report's id. A server that does not know the read says so under
 *  the heading, which stays since the person pressed it. */
function RevisionRuns({ namespace, reportId }: { namespace: string; reportId: string }) {
  const [open, setOpen] = useState(false);
  // The body stays mounted once opened: folding the section again keeps its answer.
  const [opened, setOpened] = useState(false);
  const [absent, setAbsent] = useState(false);
  const heading = useId();
  const body = useId();
  return (
    <section aria-labelledby={heading} className="space-y-1">
      <SectionHeading
        id={heading}
        level={3}
        label={RUNS_OF_REVISION}
        fold={{
          open,
          onToggle: () => {
            setOpened(true);
            setOpen(!open);
          },
          controls: body,
        }}
      />
      <div id={body} hidden={!open}>
        {absent ? (
          <p className="m-0 text-sm text-text-muted">{REVISION_RUNS_RELEASE_BEHIND}</p>
        ) : (
          opened && (
            <Suspense fallback={null}>
              <ServedRevisions namespace={namespace} reportId={reportId} onAbsent={() => setAbsent(true)} />
            </Suspense>
          )
        )}
      </div>
    </section>
  );
}

function ReportBody({
  report,
  org,
  namespace,
  onOpen,
  onChanged,
}: {
  report: ReportDetail;
  org: string;
  namespace: string;
  onOpen: (reportId: string) => void;
  onChanged: () => Promise<void>;
}) {
  const inspect = useStore((s) => s.inspect);
  const openDocument = useStore((s) => s.openDocument);
  const corrections = useReportCorrections(org, namespace, report.report_id);
  // A related report is served by its id: it is linked by what it is about.
  const relatedName = useReportNames(org, namespace, (report.related ?? []).length > 0);
  // Only a correction the read listed as open warns: a failed, absent, pending or refused
  // read says nothing of one.
  const correctionOpen = corrections.read.at === "read" && corrections.read.rows.some((row) => row.state === "open");
  const key = report.target_key ?? "";
  const noItem = noItemWords(report);
  const readable = report.target_readable !== false;
  const changed = report.target_changed === true;
  const isDocument = report.target_kind === "document";
  // The reported revision of an item whose address is shown.
  const reported = noItem === null ? reportedRevision(report.target_kind, report.target_version_text ?? "") : null;

  let item: ReactNode;
  if (noItem !== null) item = noItem;
  else if (!isDocument && report.target_agent)
    // The whole identity the server served, exactly: the row the report is about, and no
    // other holder of the key.
    item = (
      <Link
        component="button"
        type="button"
        size="sm"
        weight="mono"
        className="max-w-full break-all text-left"
        onClick={() =>
          inspect(key, {
            agent: report.target_agent,
            userId: report.target_user_id,
            sessionId: report.target_session_id,
            namespace,
            exact: true,
          })
        }
      >
        {key}
      </Link>
    );
  else if (isDocument && readable)
    item = (
      <Link
        component="button"
        type="button"
        size="sm"
        weight="mono"
        className="max-w-full break-all text-left"
        onClick={() => openDocument(key)}
      >
        {key}
      </Link>
    );
  else item = <span className="break-all font-mono">{key}</span>;

  const evidence = report.evidence ?? [];
  const related = report.related ?? [];
  const reason = report.reason ?? "";
  // A reason that must exist and is not there, under words that are shown: said. Under
  // withheld words the sentence above already says it.
  const reasonWithheld =
    !reason && REASONED.has(report.state) && !!report.problem
      ? !readable
        ? REASON_UNREADABLE
        : changed && isDocument
          ? REASON_CHANGED
          : null
      : null;
  // What the key of a reference opens. A memory reference names the row under its agent and
  // no user or session: that row is opened, and no other holder of the key.
  const named = report.resolution_key ?? "";
  const openReference =
    report.resolution_kind === "memory"
      ? () => inspect(named, { agent: report.resolution_agent, userId: "-", sessionId: "-", namespace, exact: true })
      : report.resolution_kind === "shared"
        ? () => inspect(named, { agent: "*", namespace })
        : report.resolution_kind === "document"
          ? () => openDocument(named)
          : null;
  const resolution =
    resolvedBy(report, openReference) ??
    (report.resolution_revision ? resolvedWith(report.target_kind, report.resolution_revision) : null);
  const reasonLabel = REASON_LABEL[report.state] ?? "Reason";
  // A removal request: what it asks, what was done as its requester reads it, and to its
  // admins who asked and the document a decision cites.
  const removal = report.kind === "remove";
  const outcome = requesterOutcome(report);

  return (
    <div className="space-y-4">
      <MetaList>
        <MetaRow label="Kind">{kindLabel(report.kind)}</MetaRow>
        <MetaRow label="State">
          <Badge text={stateLabel(report.state)} state={stateTone(report.state)} size="sm" />
        </MetaRow>
        <MetaRow label="Report">
          <span className="flex flex-wrap items-center gap-2">
            <span className="break-all font-mono">{report.report_id}</span>
            <CopyButton text={report.report_id} label="Copy" ariaLabel="Copy the report's id" className="shrink-0" />
          </span>
        </MetaRow>
        <MetaRow label="Reporter">{report.reporter ? <NameBadge name={report.reporter} /> : "—"}</MetaRow>
        <MetaRow label="Assignee">{report.assignee ? <NameBadge name={report.assignee} /> : "Nobody"}</MetaRow>
        <MetaRow label="Filed">
          <ListTime time={report.created_at} />
        </MetaRow>
        <MetaRow label="Changed">
          <ListTime time={report.updated_at} />
        </MetaRow>
        <MetaRow label="Item">{item}</MetaRow>
        {reported && <MetaRow label="Reported revision">{reported}</MetaRow>}
        {removal && <MetaRow label="Asks to">{removalAsk(report)}</MetaRow>}
        {removal && !!report.requester_email && (
          <MetaRow label="Requester email">
            <span className="break-all">{report.requester_email}</span>
          </MetaRow>
        )}
        {removal && !!report.cited_document && (
          <MetaRow label="Cited document">
            <Link
              component="button"
              type="button"
              size="sm"
              weight="mono"
              className="max-w-full break-all text-left"
              onClick={() => openDocument(report.cited_document ?? "")}
            >
              {report.cited_document}
            </Link>
          </MetaRow>
        )}
      </MetaList>
      {outcome && <Alert role="status" state="info" text={outcome} />}
      {!readable ? (
        <Alert state="info" text="This item was deleted, or you cannot read it." />
      ) : changed ? (
        <Alert state="info" text="This item changed after the report was filed." />
      ) : null}
      {/* One report's form is not another's: a report opened in this one's place starts with none. */}
      <ReportActions
        key={report.report_id}
        org={org}
        namespace={namespace}
        report={report}
        correctionOpen={correctionOpen}
        onChanged={onChanged}
      />
      {removal ? (
        // A request's note, which its requester may leave out.
        report.problem && (
          <section className="space-y-1">
            <SectionHeading label="Note" level={3} />
            <p className={TEXT}>{report.problem}</p>
          </section>
        )
      ) : (
        <section className="space-y-1">
          <SectionHeading label="Problem" level={3} />
          {report.problem ? (
            <p className={TEXT}>{report.problem}</p>
          ) : (
            <p className="m-0 text-sm text-text-muted">{readable ? WORDS_CHANGED : WORDS_UNREADABLE}</p>
          )}
        </section>
      )}
      {report.suggested_correction && (
        <section className="space-y-1">
          <SectionHeading label="Suggested correction" level={3} />
          <p className={TEXT}>{report.suggested_correction}</p>
        </section>
      )}
      {report.search && <ReportSearch search={report.search} namespace={namespace} />}
      {(evidence.length > 0 || !!report.run_id) && (
        <section className="space-y-1">
          <SectionHeading label="Evidence" level={3} />
          <ul className="m-0 list-none space-y-1 p-0 text-xs">
            {evidence.map((ref) => {
              // A run's reference opens the run; a kind no page opens stays text.
              const page = referencePage(ref);
              return (
                <li key={ref} className="break-all font-mono">
                  {page ? (
                    <PageLink view={page.view} query={page.query} namespace={namespace}>
                      {ref}
                    </PageLink>
                  ) : (
                    ref
                  )}
                </li>
              );
            })}
            {report.run_id && (
              <li className="break-all">
                Run{" "}
                <PageLink view="runs" query={{ run: report.run_id }} namespace={namespace}>
                  {report.run_id}
                </PageLink>
              </li>
            )}
          </ul>
        </section>
      )}
      {/* One report's section is not another's, and the answer read for a report is not the
          answer for it once it changed: a report opened in this one's place, or changed by an
          act, starts folded and reads again when opened. The key is not the actions' above: two
          children of one parent share no key. */}
      {reported && (
        <RevisionRuns
          key={`runs:${report.report_id}:${report.updated_at}`}
          namespace={namespace}
          reportId={report.report_id}
        />
      )}
      {related.length > 0 && (
        <section className="space-y-1">
          <SectionHeading label="Related reports" level={3} />
          <ul className="m-0 list-none space-y-1 p-0">
            {related.map((id) => (
              <li key={id}>
                {/* Opened in this dialog's place: reading another report is not a navigation. */}
                <Link
                  component="button"
                  type="button"
                  size="sm"
                  className="max-w-full text-left [overflow-wrap:anywhere]"
                  onClick={() => onOpen(id)}
                >
                  {relatedName(id)}
                </Link>
              </li>
            ))}
          </ul>
        </section>
      )}
      <ReportCorrections
        namespace={namespace}
        reportId={report.report_id}
        read={corrections.read}
        onRetry={corrections.retry}
      />
      {(!!reason || !!reasonWithheld || !!resolution) && (
        <section className="space-y-1">
          <SectionHeading label="What was decided" level={3} />
          <dl className="m-0 space-y-2 text-sm">
            {(!!reason || !!reasonWithheld) && (
              <div>
                <dt className="text-xs text-text-muted">{reasonLabel}</dt>
                {reason ? (
                  <dd className="m-0 whitespace-pre-wrap break-words">{reason}</dd>
                ) : (
                  <dd className="m-0 text-text-muted">{reasonWithheld}</dd>
                )}
              </div>
            )}
            {resolution && (
              <div>
                <dt className="text-xs text-text-muted">Resolved with</dt>
                <dd className="m-0 break-words">{resolution}</dd>
              </div>
            )}
          </dl>
        </section>
      )}
    </div>
  );
}
