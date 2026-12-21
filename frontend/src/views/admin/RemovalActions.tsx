import { lazy, Suspense, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { listErasures, type ErasureListRow } from "../../api/admin";
import { getKnowledge, liveOf } from "../../api/knowledge";
import {
  DECLINE_REASON_MAX,
  updateReport,
  type ReportDetail,
  type ReportWritten,
  type ResolutionAction,
} from "../../api/reports";
import { speakerScopeNamespaces } from "../../api/speakerErasure";
import { confirmAction } from "../../components/ConfirmDialog";
import { toast } from "../../components/Toast";
import { Alert, ChoiceGroup, Unavailable } from "../../components/ui";
import { BusyButton } from "../../components/ui/BusyButton";
import type { ExcludeOutcome } from "../../flows/ExcludeDialog";
import { ApiError } from "../../lib/errors";
import type { DocumentRuleProbe } from "../../lib/sourceExclusion";
import { errorLine, humanizeError } from "../../lib/errorWords";
import { listTime } from "../../lib/format";
import { useAbortableEffect, useMounted } from "../../lib/hooks";
import { EXCLUDE_FROM_SOURCE, excludeConfirm, sourceOfTags } from "../../lib/knowledgeSources";
import {
  CHANGED_ELSEWHERE,
  DECLINE,
  DECLINE_HINT,
  DECLINE_REASON,
  DONE_BY_ERASURE,
  NO_SPEAKER_ERASURE,
  NO_VERIFIED_EMAIL,
  olderErasuresUnread,
  PICK_ERASURE,
  removalNoun,
  SEND_DECLINE,
  START_SPEAKER_PREVIEW,
  TAKEN_BY_ERASURE,
  takenUntilRemoved,
  WRITING,
} from "../../lib/reportWords";
import { useStore } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";

// The exclusion dialog, with its rules client, loads when an admin presses its action.
const ExcludeDialog = lazy(() => import("../../flows/ExcludeDialog").then((m) => ({ default: m.ExcludeDialog })));

/** The newest speaker erasures Done by a speaker erasure… offers. */
const ERASURES_OFFERED = 10;
/** Erasures read per page while looking for them, and the pages one search reads at most. */
const ERASURE_PAGE = 100;
const ERASURE_PAGES = 10;

/** What the search for the namespace's speaker erasures found, and whether it stopped at
 *  ERASURE_PAGES with older erasures left unread. */
interface SpeakerErasures {
  rows: ErasureListRow[];
  cutShort: boolean;
}

/** The namespace's newest speaker erasures, at most ERASURES_OFFERED: the org's list is read
 *  a page at a time, newest first, until that many are found, it ends, or ERASURE_PAGES pages
 *  are read, so the erasures of other namespaces hide none of this namespace's among the
 *  org's newest, and one click never reads the org's whole list. */
async function speakerErasuresOf(org: string, namespace: string): Promise<SpeakerErasures> {
  const found: ErasureListRow[] = [];
  let cursor: string | undefined;
  let pages = 0;
  do {
    const page = await listErasures({ org }, { limit: ERASURE_PAGE, cursor });
    pages += 1;
    found.push(
      ...page.rows.filter(
        (r) => r.scope_type === "speaker" && speakerScopeNamespaces(r.scope_value).includes(namespace),
      ),
    );
    cursor = page.next_cursor ?? undefined;
  } while (cursor && found.length < ERASURES_OFFERED && pages < ERASURE_PAGES);
  return { rows: found.slice(0, ERASURES_OFFERED), cutShort: !!cursor && found.length < ERASURES_OFFERED };
}

/** The document the request's action works on: its title and the source it is a copy of
 *  ("" for an upload, which no source excludes). */
interface Doc {
  title: string;
  source: string;
}

/** What ExcludeDialog opens on: the document rule's dry run, or its refusal's words. */
interface Excluding extends DocumentRuleProbe {
  source: string;
  doc: { source_uri: string; title: string };
}

/** What an ExcludeDialog outcome records on the request. */
function actionOf(outcome: ExcludeOutcome): ResolutionAction {
  if (outcome.kind === "excluded") return { kind: "excluded" };
  return { kind: outcome.kind, ref: outcome.rule_id };
}

/**
 * What an admin does about a removal request while it waits: start a speaker preview of
 * the requester's words, exclude the meeting or thread from its source (or delete it for
 * good, or never read its series), decline it with a reason the requester reads, or record
 * a speaker erasure started from the Erasures tab of Holds and erasures. Each records what
 * was done as the request's `resolution_action`; the server answers `taken` until Loom has
 * removed the item or the erasure finished, and resolves the request then.
 */
export function RemovalActions({
  org,
  namespace,
  report,
  onChanged,
}: {
  org: string;
  namespace: string;
  report: ReportDetail;
  /** The report on screen may be out of date: read it again, and the list behind it. */
  onChanged: () => Promise<void>;
}) {
  const updateReason = useOpReason("knowledge.reports.update", namespace);
  const previewReason = useOpReason("erasure.speaker_preview", namespace);
  const erasuresReason = useOpReason("erasure.list", namespace);
  const mounted = useMounted();
  const place = { org, namespace };
  const address = (report.target_kind === "document" ? report.target_key : report.cited_document) ?? "";
  const noun = removalNoun(report);
  const [doc, setDoc] = useState<Doc | null>(null);
  const [form, setForm] = useState<"decline" | "erasure" | null>(null);
  const [reason, setReason] = useState("");
  const [erasures, setErasures] = useState<SpeakerErasures | null>(null);
  const [picked, setPicked] = useState("");
  const [excluding, setExcluding] = useState<Excluding | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [line, setLine] = useState<{ text: string; danger: boolean } | null>(null);

  // The document the actions work on, read as the Library reads a row: its title and its source.
  useAbortableEffect(
    async (signal, live) => {
      setDoc(null);
      if (!address) return;
      try {
        const d = await getKnowledge(place, address, { signal });
        if (!live() || !d.found) return;
        const now = liveOf(d);
        setDoc({ title: now.title || address, source: sourceOfTags(now.tags) });
      } catch {
        // No such button then: the other actions stay.
      }
    },
    [org, namespace, address],
  );

  /** Records what was done; a `taken` answer says what resolves the request. */
  const record = async (change: Parameters<typeof updateReport>[2], taken: string) => {
    setBusy(change.action ?? "update");
    setLine(null);
    try {
      const written: ReportWritten = await updateReport(place, report.report_id, change);
      if (!mounted.current) return;
      if (written.state === "taken") setLine({ text: taken, danger: false });
      else toast(written.state === "dismissed" ? "Declined" : "Resolved", "ok");
      setForm(null);
      await onChanged();
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.status === 409 && e.code === "PRECONDITION_FAILED") {
        setLine({ text: CHANGED_ELSEWHERE, danger: true });
        await onChanged();
      } else {
        // `removal_not_recorded` and the other refusals in the server's words.
        setLine({ text: errorLine(e), danger: true });
      }
    } finally {
      if (mounted.current) setBusy(null);
    }
  };
  const resolve = (action: ResolutionAction, taken: string) =>
    record({ action: "resolve", resolution_action: action, expected_version: report.version }, taken);

  const startPreview = () => {
    const email = report.requester_email ?? "";
    useStore.getState().setSpeakerErasureStart({
      namespace,
      emails: email ? [email] : [],
      requester: email,
      reportId: report.report_id,
    });
    useStore.getState().navigate("admin:legal_holds", { query: { tab: "erasures" }, namespace });
  };

  // The Library's Exclude from its source…: the document rule's dry run, then the dialog with
  // Delete for good now chosen; a source that takes no rule asks to exclude, restorably.
  const exclude = async () => {
    if (!doc?.source) return;
    const { probeDocumentRule, sendExclusion } = await import("../../lib/sourceExclusion");
    const target = { source_uri: address, title: doc.title };
    setBusy("exclude");
    const probe = await probeDocumentRule(place, doc.source, target);
    if (!mounted.current) return;
    setBusy(null);
    if (probe) return setExcluding({ ...probe, source: doc.source, doc: target });
    if (!(await confirmAction(excludeConfirm(doc.source, doc.title)))) return;
    if (await sendExclusion(place, doc.source, target, "exclude")) await resolve({ kind: "excluded" }, "");
  };

  const openErasures = async () => {
    setForm(form === "erasure" ? null : "erasure");
    setLine(null);
    if (erasures !== null) return;
    try {
      const here = await speakerErasuresOf(org, namespace);
      if (!mounted.current) return;
      setErasures(here);
      setPicked(here.rows[0]?.erasure_id ?? "");
    } catch (e) {
      if (mounted.current) setLine({ text: humanizeError(e, { read: true }), danger: true });
    }
  };

  const locked = busy !== null;
  const lockedReason = locked ? WRITING : null;

  return (
    <div className="space-y-3">
      <div className="flex flex-wrap gap-2">
        <Unavailable reason={previewReason ?? updateReason ?? lockedReason}>
          <Button type="secondary" htmlType="button" onClick={startPreview}>
            {START_SPEAKER_PREVIEW}
          </Button>
        </Unavailable>
        {doc?.source && (
          <Unavailable reason={updateReason ?? lockedReason}>
            <BusyButton type="secondary" htmlType="button" busy={busy === "exclude"} onClick={() => void exclude()}>
              {EXCLUDE_FROM_SOURCE}
            </BusyButton>
          </Unavailable>
        )}
        <Unavailable reason={updateReason ?? lockedReason}>
          <Button
            type="secondary"
            htmlType="button"
            aria-expanded={form === "decline"}
            onClick={() => {
              setForm(form === "decline" ? null : "decline");
              setReason("");
              setLine(null);
            }}
          >
            {DECLINE}
          </Button>
        </Unavailable>
        <Unavailable reason={updateReason ?? erasuresReason ?? lockedReason}>
          <Button
            type="secondary"
            htmlType="button"
            aria-expanded={form === "erasure"}
            onClick={() => void openErasures()}
          >
            {DONE_BY_ERASURE}
          </Button>
        </Unavailable>
      </div>
      {!report.requester_email && <p className="m-0 text-xs text-text-muted">{NO_VERIFIED_EMAIL}</p>}
      {form === "decline" && (
        <form
          className="space-y-3"
          noValidate
          onSubmit={(e) => {
            e.preventDefault();
            const typed = reason.trim();
            if (typed)
              void record(
                {
                  action: "dismiss",
                  resolution_action: { kind: "declined", reason: typed },
                  expected_version: report.version,
                },
                "",
              );
          }}
        >
          <TextAreaField
            label={DECLINE_REASON}
            value={reason}
            onChange={setReason}
            readOnly={locked}
            maxLength={DECLINE_REASON_MAX}
            rows={3}
          />
          <p className="m-0 text-xs text-text-muted">{DECLINE_HINT}</p>
          <div className="flex justify-end">
            <BusyButton type="danger" htmlType="submit" busy={busy === "dismiss"} disabled={!reason.trim()}>
              {SEND_DECLINE}
            </BusyButton>
          </div>
        </form>
      )}
      {form === "erasure" && erasures !== null && (
        <form
          className="space-y-3"
          noValidate
          onSubmit={(e) => {
            e.preventDefault();
            if (picked) void resolve({ kind: "speaker_erasure", ref: picked }, TAKEN_BY_ERASURE);
          }}
        >
          {erasures.cutShort && (
            <p className="m-0 text-sm text-text-muted">{olderErasuresUnread(ERASURE_PAGE * ERASURE_PAGES)}</p>
          )}
          {erasures.rows.length === 0 ? (
            !erasures.cutShort && <p className="m-0 text-sm text-text-muted">{NO_SPEAKER_ERASURE}</p>
          ) : (
            <>
              <ChoiceGroup
                label={PICK_ERASURE}
                value={picked}
                onChange={setPicked}
                disabled={locked}
                options={erasures.rows.map((r) => ({
                  value: r.erasure_id,
                  label: `${listTime(r.requested_at)} · ${r.status} · ${r.erasure_id.slice(0, 8)}`,
                }))}
              />
              <div className="flex justify-end">
                <BusyButton type="primary" htmlType="submit" busy={busy === "resolve"} disabled={!picked}>
                  Record erasure
                </BusyButton>
              </div>
            </>
          )}
        </form>
      )}
      {line && (
        <Alert role={line.danger ? "alert" : "status"} state={line.danger ? "danger" : "info"} text={line.text} />
      )}
      {excluding && (
        <Suspense fallback={null}>
          <ExcludeDialog
            place={place}
            source={excluding.source}
            doc={excluding.doc}
            probe={excluding.probe}
            probeError={excluding.probeError}
            initialChoice="delete"
            onDone={(outcome) => void resolve(actionOf(outcome), takenUntilRemoved(noun))}
            onClose={() => setExcluding(null)}
          />
        </Suspense>
      )}
    </div>
  );
}
