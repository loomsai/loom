// The notice of a Library write its revision guard refused: the document live now, the
// note the server sent, and what the person can do next. Nothing was stored, so the form that
// sent it keeps what was typed.
import { Button } from "@clickhouse/click-ui/Button";
import { relativeTime } from "../lib/format";
import { type WriteConflict, writerLabel } from "../lib/guardedWrite";
import { CopyButton } from "./CopyButton";
import { Alert } from "./ui/Alert";
import { Modal, ModalFooter } from "./ui/Modal";

/** The write the guard refused. */
export type GuardedAct = "add" | "replace" | "edit" | "delete";

const NOTHING_DONE: Record<GuardedAct, string> = {
  add: "Nothing was added.",
  replace: "Nothing was replaced.",
  edit: "Nothing was saved.",
  delete: "Nothing was deleted.",
};

/** What the person finds in place of the document they opened. A delete, and a dialog as
 *  it opens, find it changed against the list row they acted from. */
function found(act: GuardedAct, { sourceUri, current }: WriteConflict, atOpen: boolean): string {
  if (!current) return `${sourceUri} is no longer in the Library.`;
  if (act === "add") return `A document already exists at ${sourceUri}.`;
  return atOpen || act === "delete"
    ? `${sourceUri} changed since the list was read.`
    : `${sourceUri} changed since you opened it.`;
}

/** "Live now: revision 7 by dana (person), 5m ago.", each part when known. */
function liveLine({ revision, actor, written_at }: NonNullable<WriteConflict["current"]>): string {
  const who = writerLabel(actor);
  const when = relativeTime(written_at);
  const what = revision > 0 ? `revision ${revision}` : "a revision with no number";
  return `Live now: ${what}${who ? ` by ${who}` : ""}${when ? `, ${when}` : ""}.`;
}

export function WriteConflictNotice({
  act,
  conflict,
  atOpen = false,
  unsaved,
  onReload,
  onReplace,
  addAs,
}: {
  act: GuardedAct;
  conflict: WriteConflict;
  /** Found as the dialog opened, before anything was sent: the notice does not say nothing
   *  was stored. */
  atOpen?: boolean;
  /** The person's text the write carried, to copy before a Reload leaves it. */
  unsaved?: string;
  /** Shows the document as it is now. */
  onReload?: () => void;
  /** An Add's: writes over the live document instead. */
  onReplace?: () => void;
  /** An Add's: a free address, and the act that adds there. */
  addAs?: { uri: string; add: () => void };
}) {
  const { current, note } = conflict;
  return (
    <Alert
      role="alert"
      state="warning"
      size="small"
      text={
        <div className="flex flex-col gap-1.5">
          <strong>
            {found(act, conflict, atOpen)}
            {!atOpen && ` ${NOTHING_DONE[act]}`}
          </strong>
          {current && <p className="m-0">{liveLine(current)}</p>}
          {note && <p className="m-0">{note}</p>}
          <div className="flex flex-wrap items-center gap-2">
            {onReload && (
              <Button type="secondary" htmlType="button" onClick={onReload}>
                Reload
              </Button>
            )}
            {onReplace && (
              <Button type="secondary" htmlType="button" onClick={onReplace}>
                Replace it
              </Button>
            )}
            {addAs && (
              <Button type="secondary" htmlType="button" onClick={addAs.add}>
                {`Add as ${addAs.uri}`}
              </Button>
            )}
            {unsaved && <CopyButton text={unsaved} label="Copy your text" className="shrink-0" />}
          </div>
        </div>
      }
    />
  );
}

/** The notice of a write with no dialog of its own (a Delete), over the page. */
export function WriteConflictDialog({
  title,
  act,
  conflict,
  onReload,
  onClose,
}: {
  title: string;
  act: GuardedAct;
  conflict: WriteConflict;
  onReload: () => void;
  onClose: () => void;
}) {
  return (
    <Modal open onOpenChange={(v) => !v && onClose()} title={title} className="w-full max-w-[540px]">
      <WriteConflictNotice act={act} conflict={conflict} onReload={onReload} />
      <ModalFooter>
        <Button type="secondary" htmlType="button" onClick={onClose}>
          Close
        </Button>
      </ModalFooter>
    </Modal>
  );
}
