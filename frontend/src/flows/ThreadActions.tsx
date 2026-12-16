import { useEffect, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { TextField } from "@clickhouse/click-ui/TextField";
import { createThreadRow, deleteThread, getConversationThread, renameThread, type Identity } from "../api";
import { asSentence, humanizeError } from "../lib/errorWords";
import { ApiError } from "../lib/errors";
import { confirmAction } from "../components/ConfirmDialog";
import { toast, toastErrorLine } from "../components/Toast";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { RowMenu, type RowMenuItem } from "../components/ui/RowMenu";
import { Alert } from "../components/ui";

interface Thread {
  thread_id: string;
  agent: string;
  /** The stored title, "" when none was set; the rename starts from it. */
  title: string;
  /** What the list shows for the thread, which may stand in for a missing title. */
  label: string;
}

/** A thread row's menu: Rename (conversation.update, WRITER) and Delete (an admin's: the
 *  list does not say which sessions a writer wrote, and conversation.delete refuses a writer
 *  any other). Each `…Reason` is why the caller's role cannot use it: the item stays in the
 *  menu, unavailable, with it. */
export function ThreadActions({
  identity,
  thread,
  renameReason,
  deleteReason,
  onChanged,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  thread: Thread;
  renameReason: string | null;
  deleteReason: string | null;
  onChanged: () => void;
}) {
  const [renaming, setRenaming] = useState(false);
  // A reason that appears while it is open closes it, so nothing is sent below the gate.
  useEffect(() => {
    if (renameReason) setRenaming(false);
  }, [renameReason]);
  const name = thread.label || thread.thread_id;

  const remove = async () => {
    if (await deleteSession(identity, thread.agent, thread.thread_id, name)) onChanged();
  };

  const items: RowMenuItem[] = [
    { label: "Rename", icon: "pencil", reason: renameReason, onSelect: () => setRenaming(true) },
    { label: "Delete", icon: "trash", danger: true, reason: deleteReason, onSelect: () => void remove() },
  ];
  return (
    <>
      <RowMenu name={name} items={items} />
      {renaming && (
        <RenameDialog
          identity={identity}
          thread={thread}
          reason={renameReason}
          onClose={(changed) => {
            setRenaming(false);
            if (changed) onChanged();
          }}
        />
      )}
    </>
  );
}

function RenameDialog({
  identity,
  thread,
  reason,
  onClose,
}: {
  identity: Pick<Identity, "org" | "namespace">;
  thread: Thread;
  /** Why the caller cannot rename: the menu closes this dialog when it appears; submit guards
   *  the render before it does. */
  reason: string | null;
  onClose: (changed: boolean) => void;
}) {
  const [title, setTitle] = useState(thread.title);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const submit = async () => {
    if (reason) return;
    setBusy(true);
    try {
      const renamed = await retitle(identity, thread, title.trim());
      toast(renamed ? "Renamed" : "This conversation was deleted", renamed ? "ok" : "info");
      onClose(true);
    } catch (e) {
      setError(humanizeError(e));
      setBusy(false);
    }
  };
  return (
    <Modal open onOpenChange={(v) => !v && onClose(false)} title="Rename conversation" className="w-full max-w-[480px]">
      <form
        onSubmit={(e) => {
          e.preventDefault();
          void submit();
        }}
      >
        <TextField id="thread-title" label="Title" value={title} onChange={setTitle} />
        {error && <Alert role="alert" state="danger" text={error} />}
        <ModalFooter>
          <Button type="secondary" htmlType="button" onClick={() => onClose(false)}>
            Cancel
          </Button>
          <Button type="primary" htmlType="submit" disabled={busy || !title.trim()} loading={busy}>
            Rename
          </Button>
        </ModalFooter>
      </form>
    </Modal>
  );
}

/** Ask, then delete the session for good with one conversation.delete, which spans every
 *  agent's turns, and say how it went. Answers whether the delete was sent. */
export async function deleteSession(
  id: Pick<Identity, "org" | "namespace">,
  agent: string,
  sessionId: string,
  name: string,
): Promise<boolean> {
  const ok = await confirmAction({
    title: "Delete this session?",
    message:
      "Its turns and the turns Loom kept for memory extraction are removed for good. Memories learned from it stay.",
    confirmLabel: "Delete",
    danger: true,
  });
  if (!ok) return false;
  try {
    const r = await deleteThread(id, agent, sessionId);
    // A previous build answers no status: its delete is done.
    if (r.status && r.status !== "completed") toast("Delete did not finish; Loom retries it.", "info");
    else toast(`Deleted "${name}"`, "ok");
  } catch (e) {
    toastErrorLine(deleteFailure(e), e);
  }
  return true;
}

/** The line for a refused delete: a 404 means none of the session is the caller's; a 403
 *  (another writer wrote part of it) and a 503 (an upgrade still rolling out, or earlier
 *  deletes still running) say what to do in the server's words. */
function deleteFailure(e: unknown): string {
  if (e instanceof ApiError) {
    if (e.status === 404) return "This session is not yours to delete.";
    if ((e.status === 403 || e.status === 503) && e.serverMessage) return asSentence(e.serverMessage);
  }
  return `Delete failed: ${humanizeError(e, { bare: true })}`;
}

/** The thread across every agent, one turn of it: whether it is `found`, its `msg_count`,
 *  its `created_at` (null when no row is left) and its `agent` (the row's owner while a
 *  row is left, else the oldest remaining turn's writer). */
const readHead = (id: Pick<Identity, "org" | "namespace">, threadId: string) =>
  getConversationThread(id, "*", threadId, { limit: 1 });

/** Title the thread: update its row as the agent that owns it (not always the last
 *  writer), or write one for a thread built by appends, which has none. When the update
 *  finds the row changed or gone, the head is read and the rename tried once more.
 *  Answers false when the conversation is gone. */
async function retitle(id: Pick<Identity, "org" | "namespace">, thread: Thread, title: string): Promise<boolean> {
  for (let tries = 0; tries < 2; tries++) {
    const head = await readHead(id, thread.thread_id);
    if (!head.found) return false;
    if (!head.created_at) {
      // conversation.create replaces a row written since the read, metadata included;
      // it has no create-if-absent, so that window stays open.
      await createThreadRow(id, thread.agent, thread.thread_id, title);
      return true;
    }
    if ((await renameThread(id, head.agent, thread.thread_id, title)).updated) return true;
  }
  throw new Error("The conversation changed during the rename; try again");
}
