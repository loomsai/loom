import { useEffect, useRef, useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Button } from "@clickhouse/click-ui/Button";
import { TextAreaField } from "@clickhouse/click-ui/TextAreaField";
import { TextField } from "@clickhouse/click-ui/TextField";
import {
  GUIDE_HISTORY_LIMIT,
  getNamespace,
  getNamespaceGuide,
  guideHistory,
  saveNamespaceGuide,
  type GuideRevision,
  type NamespaceGuide,
} from "../api";
import { PastTimeControl, usePastTime } from "../components/PastTimeControl";
import { NOT_ANSWERED, SINCE } from "../lib/pastTimeWords";
import { toast, toastError } from "../components/Toast";
import { Alert, Loading, Unavailable } from "../components/ui";
import { BusyButton } from "../components/ui/BusyButton";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { RestoreVersionDialog } from "./RestoreVersionDialog";
import { relativeTime } from "../lib/format";
import { humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { GUIDE_NEEDS_A_PERSON, notAPerson, reviewOn } from "../lib/reviewPolicy";
import { useStore } from "../lib/state";

interface Props {
  open: boolean;
  onOpenChange: (v: boolean) => void;
  org: string;
  namespace: string;
  /** A writer or admin edits; everyone else reads. */
  canEdit: boolean;
  /** Why the caller's role cannot edit, when that is known: Edit stays in view, unavailable,
   *  with it. */
  editReason?: string | null;
  /** Open on the editor when the guide's read finds none and the caller can edit (the
   *  Memories header); otherwise on the read view. */
  startEditing?: boolean;
  /** A draft to edit (the assistant's tune card): the dialog opens on the editor with it,
   *  saved on top of the guide it reads. */
  initialContent?: string;
  /** The guide's revision the draft was written against: when the guide read now is another,
   *  the editor opens on the conflict view, the current guide shown beside the draft. */
  baseRevision?: number;
  /** The draft's "What changed" line, which the editor starts with. */
  initialNote?: string;
  onSaved: () => void;
}

/** Why a guide read at a record time takes no edit. */
const PAST_READ_ONLY = "This is the guide as recorded at a past time. Choose Today to edit it.";

/** A first guide starts from the questions a newcomer to the namespace asks. */
const STARTER = `## What this namespace holds

## Keys
- \`<prefix>/<id>\`: …

## Tags
- \`<tag>\`: what it marks

## How to use it
- …
`;

/**
 * A namespace's guide: what it holds and how to use it, the text agents read at session
 * start. Editing works like an agent's save: it names the revision it started from, and
 * when someone saved in between, their text is shown beside the draft to merge before
 * saving again on top of it.
 */
export function GuideDialog({
  open,
  onOpenChange,
  org,
  namespace,
  canEdit,
  editReason = null,
  startEditing,
  initialContent,
  baseRevision,
  initialNote,
  onSaved,
}: Props) {
  const [guide, setGuide] = useState<NamespaceGuide | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [editing, setEditing] = useState(false);
  const [content, setContent] = useState("");
  const [summary, setSummary] = useState("");
  const [note, setNote] = useState("");
  // The guide the draft is saved on top of; after a conflict, the one that refused it.
  const [base, setBase] = useState<NamespaceGuide | null>(null);
  const [conflict, setConflict] = useState(false);
  const [busy, setBusy] = useState(false);
  // The earlier revision being brought back, read whole and confirmed over this dialog.
  const [restoring, setRestoring] = useState<NamespaceGuide | null>(null);
  // A revision's text is being read for that: Restore takes no press meanwhile.
  const [reading, setReading] = useState(false);
  // Counts those reads and what drops one: only the newest's answer opens a confirmation.
  const restoreRead = useRef(0);

  // The record time the guide is read at (`?known_as_of=`); null reads today's.
  const [time, setTime] = usePastTime();
  const at = time.knownAsOf;

  // Under the namespace's review rule the server refuses a guide save by a writer who is
  // not a person. Such a caller's dialog reads the namespace's row with today's guide, so
  // the edit is not offered; a person's dialog makes no added read.
  const whoami = useStore((s) => s.whoami);
  const asksRule = canEdit && notAPerson(whoami);
  const [underReview, setUnderReview] = useState(false);
  // The edit as the dialog offers it: the caller's own, or none under the rule, with why.
  const mayEdit = canEdit && !underReview;
  const reason = canEdit && underReview ? GUIDE_NEEDS_A_PERSON : editReason;

  useAbortableEffect(
    async (signal, live) => {
      setGuide(null);
      setError(null);
      try {
        // A row that cannot be read leaves the edit offered: the server refuses the save.
        const [g, row] = await Promise.all([
          getNamespaceGuide(org, namespace, { knownAsOf: at ?? undefined, signal }),
          asksRule && !at ? getNamespace({ org, namespace }, { signal }).catch(() => null) : null,
        ]);
        if (!live()) return;
        if (at) {
          // The guide of then is read, not written. An answer with no coverage is today's
          // guide from a server that did not read the time: it is not shown.
          setEditing(false);
          if (g.coverage) setGuide(g);
          else setError(NOT_ANSWERED);
          return;
        }
        const refused = reviewOn(row?.review_policy);
        setUnderReview(refused);
        setGuide(g);
        if (refused) return;
        // A draft opens on the editor, on top of the guide read now; one written against an
        // older revision shows that guide beside it to merge first.
        if (initialContent !== undefined && canEdit) {
          startEdit(g, initialContent);
          if (baseRevision !== undefined && g.revision !== baseRevision) setConflict(true);
          return;
        }
        // Someone may have written one since the caller looked: then it is read first.
        if (startEditing && canEdit && !g.found) startEdit(g);
      } catch (e) {
        if (live()) setError(humanizeError(e, { read: true }));
      }
    },
    [org, namespace, at, asksRule],
  );

  // A revision still being read for a restore is dropped: its confirmation would open over
  // the editor, or after the caller lost the role to save it.
  function dropRestoreRead() {
    restoreRead.current += 1;
    setReading(false);
  }

  function startEdit(g: NamespaceGuide, draft?: string) {
    dropRestoreRead();
    setContent(draft ?? (g.found ? g.content : STARTER));
    setSummary(g.summary);
    setNote(draft === undefined ? "" : (initialNote ?? ""));
    setBase(g);
    setConflict(false);
    setEditing(true);
  }

  // The outline as given, give or take whitespace anywhere, is not a guide yet.
  const untouched = content.replace(/\s+/g, "") === STARTER.replace(/\s+/g, "");

  // A reason that appears while the editor or a restore is open closes it, and its save
  // sends nothing.
  useEffect(() => {
    if (!mayEdit || reason) {
      setEditing(false);
      setRestoring(null);
      dropRestoreRead();
    }
  }, [mayEdit, reason]);

  // The history lists a revision without its text: read it, then confirm it.
  const startRestore = async (revision: number) => {
    if (reading) return;
    restoreRead.current += 1;
    const mine = restoreRead.current;
    setReading(true);
    try {
      const earlier = await getNamespaceGuide(org, namespace, { revision });
      if (restoreRead.current !== mine) return;
      if (earlier.found) setRestoring(earlier);
      else toast(`Revision ${revision} holds no text to restore`, "info");
    } catch (e) {
      if (restoreRead.current === mine) toastError(`Couldn't read revision ${revision}`, e, { read: true });
    } finally {
      if (restoreRead.current === mine) setReading(false);
    }
  };

  // An earlier revision's text is saved as the next revision, on top of the guide this
  // dialog read; the summary is not sent, so the current one stays. Throws to keep the
  // confirmation open with the reason.
  const restore = async (earlier: NamespaceGuide) => {
    if (!guide || !mayEdit || reason) return;
    const r = await saveNamespaceGuide(org, namespace, {
      content: earlier.content,
      note: `Restored revision ${earlier.revision}`,
      expected_revision: guide.revision,
    });
    if (r.conflict && r.current) {
      // Someone saved since the guide was read: theirs is shown instead.
      setGuide(r.current);
      toast(`${byline(r.current)} was saved while you read the guide. Nothing was restored.`, "info");
      return;
    }
    if (!r.written) {
      // The text is the guide's own. At another revision than the one read, someone saved
      // it since: that guide is shown, and its history is read again.
      if (r.revision !== guide.revision) {
        try {
          setGuide(await getNamespaceGuide(org, namespace));
        } catch (e) {
          toastError("Couldn't read the guide again", e, { read: true });
        }
      }
      toast(`The guide already reads as revision ${earlier.revision}`, "info");
      return;
    }
    toast(`Restored revision ${earlier.revision} as revision ${r.revision}`, "ok");
    onSaved();
    onOpenChange(false);
  };

  const save = async () => {
    if (!base || untouched || !mayEdit || reason) return;
    setBusy(true);
    try {
      // A summary left as the saved one is not sent, so the server keeps whatever
      // is current: a save after a conflict does not put back an older summary.
      const r = await saveNamespaceGuide(org, namespace, {
        content,
        ...(summary !== base.summary ? { summary } : {}),
        note,
        expected_revision: base.revision,
      });
      if (r.conflict && r.current) {
        if (summary === base.summary) setSummary(r.current.summary);
        setBase(r.current);
        setConflict(true);
        return;
      }
      toast(r.written ? `Saved revision ${r.revision}` : "No change to save", "ok");
      onSaved();
      onOpenChange(false);
    } catch (e) {
      toastError("Save failed", e);
    } finally {
      setBusy(false);
    }
  };

  const close = (v: boolean) => {
    if (!busy) onOpenChange(v);
  };
  return (
    <Modal
      open={open}
      onOpenChange={close}
      title={`Guide for ${namespace}`}
      description="What this namespace holds and how to use it. Agents read it when a session starts."
      className="w-full max-w-[760px]"
    >
      {!editing && (
        <div className="mb-3">
          <PastTimeControl recordOnly time={time} onChange={setTime} coverage={at ? guide?.coverage : null} />
        </div>
      )}
      {error !== null && <Alert role="alert" state="danger" text={error} />}
      {guide === null && error === null && <Loading label="Loading the guide" />}
      {guide !== null && !editing && (
        <div className="space-y-3">
          {guide.found ? (
            <>
              <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
                {at && guide.since && SINCE[guide.since] && (
                  <Badge size="sm" state={SINCE[guide.since].state} text={SINCE[guide.since].text} />
                )}
                <p className="m-0">
                  {byline(guide)}
                  {guide.note && <span className="text-text"> — {guide.note}</span>}
                </p>
              </div>
              {guide.summary && <p className="text-sm text-text">{guide.summary}</p>}
              <pre className="max-h-[50vh] overflow-auto whitespace-pre-wrap break-words rounded border border-border p-3 font-mono text-xs text-text">
                {guide.content}
              </pre>
              {!at && guide.revision > 1 && (
                <GuideHistory
                  org={org}
                  namespace={namespace}
                  current={guide.revision}
                  restore={mayEdit || reason ? startRestore : undefined}
                  restoreReason={mayEdit ? null : reason}
                  restoreBusy={reading}
                />
              )}
            </>
          ) : at ? (
            <p className="text-sm text-text-muted">This namespace had no guide at that time.</p>
          ) : (
            <p className="text-sm text-text-muted">
              No guide yet. Agents that write here follow it once one exists: the key layout, what each tag means and
              which rows to ignore.
            </p>
          )}
          <ModalFooter>
            <Button type="secondary" htmlType="button" onClick={() => close(false)}>
              Close
            </Button>
            {(mayEdit || reason) && (
              <Unavailable reason={at ? PAST_READ_ONLY : mayEdit ? null : reason}>
                <Button type="primary" htmlType="button" onClick={() => startEdit(guide)}>
                  {guide.found ? "Edit" : "Write the guide"}
                </Button>
              </Unavailable>
            )}
          </ModalFooter>
        </div>
      )}
      {editing && base !== null && (
        <form
          onSubmit={(e) => {
            e.preventDefault();
            void save();
          }}
        >
          <div className="space-y-4">
            {conflict && (
              <>
                <Alert
                  role="alert"
                  state="warning"
                  text={`${byline(base)} was saved while you edited. Merge it into your text, then save again.`}
                />
                {base.summary && <p className="text-sm text-text">Their summary: {base.summary}</p>}
                <pre className="max-h-[30vh] overflow-auto whitespace-pre-wrap break-words rounded border border-border p-3 font-mono text-xs text-text">
                  {base.content}
                </pre>
              </>
            )}
            <TextField
              id="guide-summary"
              label="Summary (one line, shown in the namespace list)"
              value={summary}
              onChange={setSummary}
              maxLength={300}
            />
            <TextAreaField
              id="guide-content"
              label="Guide (Markdown)"
              value={content}
              onChange={setContent}
              rows={16}
              maxLength={32000}
            />
            <TextField id="guide-note" label="What changed" value={note} onChange={setNote} maxLength={500} />
          </div>
          <ModalFooter>
            <Button type="secondary" htmlType="button" disabled={busy} onClick={() => close(false)}>
              Cancel
            </Button>
            {/* The outline is questions to answer: saved as it is, every agent session would
                start with it. */}
            <Unavailable reason={untouched ? "Fill in the outline first" : null}>
              <Button type="primary" htmlType="submit" loading={busy} disabled={busy}>
                Save
              </Button>
            </Unavailable>
          </ModalFooter>
        </form>
      )}
      {restoring && (
        <RestoreVersionDialog
          title={`Restore revision ${restoring.revision}`}
          description={`This text becomes the guide of ${namespace}. A new revision is written with it; nothing is deleted.`}
          text={restoring.content}
          onSubmit={() => restore(restoring)}
          onClose={() => setRestoring(null)}
        />
      )}
    </Modal>
  );
}

/** "Revision 3 by …, 2 days ago": who wrote a revision and when, each part when known. */
function byline(g: { revision: number; updated_by: string; updated_at: string | null }): string {
  const by = g.updated_by ? ` by ${g.updated_by}` : "";
  return `Revision ${g.revision}${by}${g.updated_at ? `, ${relativeTime(g.updated_at)}` : ""}`;
}

/** The guide's earlier revisions, read when opened: who changed it, when and why. The
 *  newest one is the guide shown above, so the list starts below it. `restore` brings one
 *  back; with a `restoreReason` it stays in view, unavailable, and while `restoreBusy` (a
 *  revision's text is being read for a restore) it takes no press. */
function GuideHistory({
  org,
  namespace,
  current,
  restore,
  restoreReason,
  restoreBusy = false,
}: {
  org: string;
  namespace: string;
  current: number;
  restore?: (revision: number) => void;
  restoreReason?: string | null;
  restoreBusy?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [revisions, setRevisions] = useState<GuideRevision[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [reads, setReads] = useState(0);
  // Read again when the guide moves to another revision: the list then holds it.
  useAbortableEffect(
    (signal, live) => {
      if (!open) return;
      setError(null);
      guideHistory(org, namespace, GUIDE_HISTORY_LIMIT, { signal })
        .then((r) => live() && setRevisions(r))
        .catch((e) => live() && setError(humanizeError(e, { read: true })));
    },
    [open, reads, org, namespace, current],
  );
  const earlier = revisions?.filter((r) => r.revision !== current) ?? null;
  return (
    <section>
      <Button
        type="empty"
        htmlType="button"
        iconLeft={open ? "chevron-down" : "chevron-right"}
        aria-expanded={open}
        aria-controls="guide-history"
        onClick={() => setOpen((o) => !o)}
      >
        History
      </Button>
      {open && (
        <div id="guide-history" className="mt-1">
          {error && (
            <div className="flex items-center gap-2">
              <Alert role="alert" state="danger" text={error} />
              <Button type="secondary" htmlType="button" onClick={() => setReads((n) => n + 1)}>
                Retry
              </Button>
            </div>
          )}
          {!error && earlier === null && <Loading label="Loading the history" />}
          {!error && earlier && (
            <ul className="space-y-1 text-xs">
              {earlier.map((r) => (
                <li key={r.revision} className="flex flex-wrap items-center gap-x-2">
                  <span className="min-w-0 flex-1">
                    <span className="text-text-muted">{byline(r)}</span>
                    {r.note && <span className="text-text"> — {r.note}</span>}
                  </span>
                  {/* A revision that cleared the guide holds no text to bring back. */}
                  {restore && r.chars > 0 && (
                    <Unavailable reason={restoreReason}>
                      <BusyButton
                        type="empty"
                        htmlType="button"
                        busy={restoreBusy}
                        aria-label={`Restore revision ${r.revision}`}
                        onClick={() => restore(r.revision)}
                      >
                        Restore
                      </BusyButton>
                    </Unavailable>
                  )}
                </li>
              ))}
            </ul>
          )}
          {!error && revisions?.length === GUIDE_HISTORY_LIMIT && (
            <p className="mt-1 text-xs text-text-muted">Only the newest {GUIDE_HISTORY_LIMIT} revisions are read.</p>
          )}
        </div>
      )}
    </section>
  );
}
