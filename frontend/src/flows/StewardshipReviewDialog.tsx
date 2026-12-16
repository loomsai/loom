import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { getMemory, type MemoryDetail } from "../api";
import { getKnowledge, type KnowledgeDocument } from "../api/knowledge";
import { CLOSED_STATES, PROBLEM_MAX } from "../api/reports";
import {
  getStewardship,
  reportCorrection,
  reviewStewardship,
  type ItemTarget,
  type ReviewedWrite,
  type ReviewResult,
  type StewardshipReview,
} from "../api/stewardship";
import { Alert, Loading } from "../components/ui";
import { ChoiceGroup, type ChoiceOption } from "../components/ui/ChoiceGroup";
import { ListTime } from "../components/ui/ListTime";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { toast } from "../components/Toast";
import { ApiError } from "../lib/errors";
import { errorLine } from "../lib/errorWords";
import { formatValue } from "../lib/format";
import { useAbortableEffect, useMounted } from "../lib/hooks";
import { isOpAbsent, isOpAbsentNotMissing } from "../lib/opAbsent";
import { ABSENT, coverageLine, DOCUMENT_REVIEW_COVERS, resultLabel, stewardName, targetName } from "../lib/stewardship";

const CHOICES: readonly ChoiceOption<ReviewResult>[] = [
  {
    value: "confirmed",
    label: "Still right",
    hint: "Records your review of this content and marks the memory verified by you.",
  },
  {
    value: "correction_requested",
    label: "Needs a correction",
    hint: "Records that this content needs a correction and removes its verification. What you write below is filed as a report on this content for the namespace's admins.",
  },
  {
    value: "needs_evidence",
    label: "Needs evidence",
    hint: "Records that this content needs evidence and removes its verification. A review holds no text: add the source to the memory if you have it, or tell a writer of this namespace.",
  },
];

// A document has no verification: its review records the result and nothing else.
const DOCUMENT_CHOICES: readonly ChoiceOption<ReviewResult>[] = [
  { value: "confirmed", label: "Still right", hint: "Records your review of this content." },
  {
    value: "correction_requested",
    label: "Needs a correction",
    hint: "Records that this content needs a correction. What you write below is filed as a report on this content for the namespace's admins.",
  },
  {
    value: "needs_evidence",
    label: "Needs evidence",
    hint: "Records that this content needs evidence. A review holds no text: add the source to the document if you have it, or tell a writer of this namespace.",
  },
];

// Before a server that serves no reports a correction request records the review alone, so
// its hint says where the fix goes instead.
const UNREPORTED_HINT = {
  memory:
    "Records that this content needs a correction and removes its verification. A review holds no text: edit the memory if you know the fix, or tell a writer of this namespace.",
  document:
    "Records that this content needs a correction. A review holds no text: replace the document's content if you know the fix, or tell a writer of this namespace.",
};
const unreported = (options: readonly ChoiceOption<ReviewResult>[], hint: string) =>
  options.map((o) => (o.value === "correction_requested" ? { ...o, hint } : o));

const CHANGED = "This content changed while you were reading. Read it again, then record your review.";
const NO_HASH = "This content takes no review here: the server sent no content hash with it.";
const NO_REPORTS =
  "Reports are not available on this deployment yet. Nothing was recorded: a review can still be recorded without one.";
const CLOSED_REPORT =
  "A report you filed in these words before is closed. Nothing was recorded: say what is wrong now in other words to file a new report.";

/** Who verified the content shown, in one line. */
function attestation(memory: MemoryDetail): string {
  if (memory.verification === "human" || memory.verification === "process")
    return `Verified by ${stewardName((memory.verified_by ?? "").replace(/^(human|process):/, ""))}.`;
  return memory.verification === "stale" ? "Edited since it was verified." : "Not verified.";
}

const reviewer = (by: string) => stewardName(by.replace(/^(human|process):/, ""));

/** The content under review as it was read: its text, the hash served with it (null when the
 *  server sent none, which offers no review), what names that write to a report, and the
 *  lines under it. */
interface Shown {
  text: string;
  sha: string | null;
  write: ReviewedWrite;
  notes: string[];
}

/** What a read found: the content, or null for an item with nothing live to read. */
function shownMemory(memory: MemoryDetail): Shown | null {
  if (!memory.found) return null;
  const sha = memory.content_sha256 || null;
  return {
    text: formatValue(memory.value),
    sha,
    write: { kind: "memory", version: memory.version_text ?? undefined, sha256: sha ?? "" },
    notes: [attestation(memory)],
  };
}

function shownDocument(doc: KnowledgeDocument): Shown | null {
  if (!doc.found) return null;
  const partial = coverageLine(doc.coverage);
  return {
    // The title is part of what the hash covers, so it is part of what is read.
    text: doc.title ? `${doc.title}\n\n${doc.content ?? ""}` : (doc.content ?? ""),
    sha: doc.content_sha256 || null,
    write: { kind: "document", docId: doc.doc_id ?? "", revision: doc.revision ?? 0 },
    notes: [DOCUMENT_REVIEW_COVERS, ...(partial ? [partial] : [])],
  };
}

/**
 * A person's review of one item under stewardship: a shared memory or a document of the
 * namespace. It reads the item and shows its whole content, what the review covers and the
 * reviews recorded so far; the person picks one result and records it. The review binds the
 * hash of the text on screen and no other: when the content changed meanwhile the server
 * refuses, the old text and the choice are taken away, and the choices come back with the
 * new text, so the person reads before choosing again. A document served without a hash
 * shows its text and offers no review.
 *
 * A correction request asks what is wrong and files those words as a report on the write
 * that was read, then records the review: a refused report records no review, and one
 * refused because the content changed reads it again as a refused review does. Words the
 * reviewer used about the item before return that report: one that is resolved or
 * dismissed records no review and asks what is wrong now. Before a server that serves no
 * reports the request says so, and the review is recorded alone on the next press.
 *
 * Its caller opens it only for a person who can write the namespace; the server refuses
 * anyone else.
 */
export function StewardshipReviewDialog({
  org,
  namespace,
  target,
  onClose,
  onReviewed,
}: {
  org: string;
  namespace: string;
  target: ItemTarget;
  onClose: () => void;
  onReviewed?: () => void;
}) {
  const mounted = useMounted();
  // undefined while the content is read; null for an item with nothing live to read.
  const [content, setContent] = useState<Shown | null | undefined>(undefined);
  const [reviews, setReviews] = useState<StewardshipReview[]>([]);
  const [readError, setReadError] = useState<unknown>(null);
  const [choice, setChoice] = useState<ReviewResult | "">("");
  const [changed, setChanged] = useState(false);
  const [failure, setFailure] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  // What a correction request says is wrong, and whether this server answered that it
  // serves no reports.
  const [problem, setProblem] = useState("");
  const [noReports, setNoReports] = useState(false);
  // Bumped to read the content again after the server refused the hash on screen.
  const [again, setAgain] = useState(0);
  const scope = { org, namespace };
  const document = target.kind === "document";
  const options = document ? DOCUMENT_CHOICES : CHOICES;
  const name = targetName(target);

  useAbortableEffect(
    (signal, live) => {
      const read =
        target.kind === "document"
          ? getKnowledge(scope, target.uri, { signal }).then(shownDocument)
          : // The shared row the target names: a review is of no one user's or session's row.
            getMemory({ org, namespace, agent: target.agent, user_id: "-", session_id: "-" }, target.key, {
              signal,
            }).then(shownMemory);
      Promise.all([read, getStewardship(scope, target, { signal })])
        .then(([c, s]) => {
          if (!live()) return;
          setContent(c);
          setReviews(s.reviews ?? []);
        })
        .catch((e: unknown) => live() && setReadError(e));
    },
    [org, namespace, target.kind, name, target.kind === "memory" ? target.agent : "", again],
  );

  const shown = content ?? null;
  const reporting = choice === "correction_requested" && !noReports;
  const words = problem.trim();
  const record = async () => {
    // The hash sent is the one served with the text on screen, never one read later.
    const sha = shown?.sha;
    if (!shown || !sha || !choice || busy || (reporting && !words)) return;
    setBusy(true);
    setFailure(null);
    // Whose refusal a failure is: the report's is never worded as the review's.
    let reported = false;
    try {
      // The report first: a review that asks for a correction always has its report, and
      // a refused report records no review.
      if (reporting) {
        const report = await reportCorrection(scope, target, shown.write, words);
        // Words the reviewer used about this item before answer with that report and file
        // nothing. A closed one asks nothing of a maintainer, so no review is recorded on it.
        if (CLOSED_STATES.includes(report.state)) {
          if (mounted.current) setFailure(CLOSED_REPORT);
          return;
        }
      }
      reported = true;
      await reviewStewardship(scope, target, choice, sha);
      onReviewed?.();
      if (!mounted.current) return;
      toast(reporting ? "Review recorded and report filed" : "Review recorded", "ok");
      onClose();
    } catch (e) {
      if (!mounted.current) return;
      if (e instanceof ApiError && e.code === "PRECONDITION_FAILED") {
        // The refused text goes at once: no choice can be made on it while the new text
        // is read.
        setContent(undefined);
        setChanged(true);
        setChoice("");
        setAgain((n) => n + 1);
      } else if (reported) setFailure(isOpAbsent(e) ? ABSENT : errorLine(e));
      else if (isOpAbsentNotMissing(e)) setNoReports(true);
      else setFailure(errorLine(e));
    } finally {
      if (mounted.current) setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(open) => !open && !busy && onClose()}
      title={`Review · ${name}`}
      description="Read the content, then record what you found."
      className="w-full max-w-[640px]"
      initialFocus="dialog"
    >
      <div className="space-y-4">
        {readError ? (
          isOpAbsent(readError) ? (
            <p className="m-0 text-sm text-text-muted">{ABSENT}</p>
          ) : (
            <Alert
              role="alert"
              state="danger"
              text={`Couldn't load the review: ${errorLine(readError, { read: true })}`}
            />
          )
        ) : content === undefined ? (
          <Loading label="Loading the content" />
        ) : !shown ? (
          <p className="m-0 text-sm">
            {document
              ? "This item is unavailable: the document was deleted or moved. A namespace admin can end its stewardship."
              : "This item is unavailable: the memory was deleted, renamed or replaced. A namespace admin can end its stewardship."}
          </p>
        ) : (
          <>
            {changed && <Alert role="alert" state="warning" text={CHANGED} />}
            {/* A named, focusable region: a keyboard reaches and scrolls the whole text. */}
            <section
              // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its text scrolls from the keyboard
              tabIndex={0}
              aria-label="Content under review"
              className="max-h-[40vh] overflow-y-auto rounded border border-border p-3"
            >
              <pre className="m-0 whitespace-pre-wrap break-words font-mono text-sm">{shown.text}</pre>
            </section>
            {shown.notes.map((note) => (
              <p key={note} className="m-0 text-sm text-text-muted">
                {note}
              </p>
            ))}
            {reviews.length > 0 && (
              <ul aria-label="Reviews" className="m-0 list-none space-y-1 p-0 text-sm">
                {reviews.map((r) => (
                  <li key={`${r.reviewed_at}/${r.reviewed_by}`}>
                    {resultLabel(r.result)} by {reviewer(r.reviewed_by)}, <ListTime time={r.reviewed_at} />
                    {r.of_current_content === false && <span className="text-text-muted"> · of earlier content</span>}
                  </li>
                ))}
              </ul>
            )}
            {shown.sha ? (
              <>
                <p className="m-0 text-xs text-text-muted">
                  {document
                    ? "A review records the result and sets the next review date."
                    : "Verify attests the content. A review also records the result and sets the next review date."}
                </p>
                <ChoiceGroup<ReviewResult | "">
                  label="Your review"
                  value={choice}
                  onChange={(v) => {
                    setChoice(v);
                    setChanged(false);
                  }}
                  options={noReports ? unreported(options, UNREPORTED_HINT[target.kind]) : options}
                  disabled={busy}
                />
                {reporting && (
                  <TextAreaField
                    id="stewardship-review-problem"
                    label="What needs correcting (required)"
                    value={problem}
                    onChange={setProblem}
                    rows={3}
                    maxLength={PROBLEM_MAX}
                    disabled={busy}
                  />
                )}
                {noReports && choice === "correction_requested" && (
                  <Alert role="status" state="info" text={NO_REPORTS} />
                )}
              </>
            ) : (
              <p className="m-0 text-sm">{NO_HASH}</p>
            )}
          </>
        )}
        {failure && <Alert role="alert" state="danger" text={failure} />}
      </div>
      {shown?.sha && (
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={onClose} disabled={busy}>
            Cancel
          </Button>
          <Button
            type="primary"
            htmlType="button"
            onClick={() => void record()}
            disabled={busy || !choice || (reporting && !words)}
            loading={busy}
          >
            Record review
          </Button>
        </ModalFooter>
      )}
    </Modal>
  );
}
