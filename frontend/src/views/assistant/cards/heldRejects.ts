// The tune card's rejects, held while their Undo toast is on screen. A toast with an action
// has no clock (components/Toast.tsx), so a reject is held for the toast's lifetime and never
// a timer's, and Undo is true for as long as it shows. A draft names no stored entry, so no
// later write could undo a sent reject: it is held instead. Each batch is settled once: by
// Undo, which sends nothing, or by the first of these, which sends it one write at a time:
// its toast leaving, a read of its card, the card going away, and the page going away. A
// later decision of a name drops it from every batch, so no held reject is sent after it.
import { decideOntologyDraft, type TuneProposal } from "../../../api";
import { dismissToast } from "../../../components/Toast";

export interface HeldBatch {
  /** The card's turn: a read of the card sends its batches first. */
  turnId: string;
  /** Read again as the batch is sent: a decision made meanwhile takes its draft out. A draft
   *  leaves once its write landed, so a read of the card waits for it until then. */
  drafts: TuneProposal[];
  toastId: number;
  /** A write that failed: its draft gets its buttons back. */
  failed: (p: TuneProposal, e: unknown) => void;
  /** Its send, once started: a later send, and a read of its card, wait for it. */
  sending?: Promise<void>;
}

/** Every batch held or being sent; a batch leaves once settled. */
const batches = new Set<HeldBatch>();

/** The name a draft decides, in the namespace it was read in. */
export function draftKey(p: TuneProposal): string {
  const a = p.apply.args;
  return JSON.stringify([a.org, a.namespace, a.kind, a.name]);
}

export function hold(batch: HeldBatch): void {
  batches.add(batch);
}

/** The batches turn `turnId` holds or is sending. */
export const heldOf = (turnId: string) => [...batches].filter((b) => b.turnId === turnId);

/** The draft of `key` is decided again: no batch sends its reject any more. */
export function release(key: string): void {
  for (const b of batches) b.drafts = b.drafts.filter((p) => draftKey(p) !== key);
}

/** Undo: the batch is dropped unsent; its drafts, or null when it was settled already. */
export function undo(batch: HeldBatch): TuneProposal[] | null {
  if (batch.sending || !batches.delete(batch)) return null;
  return batch.drafts;
}

/** Send `batch`'s rejects, one at a time, and remove its toast. A batch already being sent
 *  answers that send, and one dropped by Undo or the page going sends nothing. */
export function send(batch: HeldBatch): Promise<void> {
  if (!batch.sending && batches.has(batch)) {
    batch.sending = sendEach(batch);
    // Set first: the toast's `onLeave` sends the batch again, which answers this send.
    dismissToast(batch.toastId);
  }
  return batch.sending ?? Promise.resolve();
}

async function sendEach(batch: HeldBatch): Promise<void> {
  try {
    while (batch.drafts.length > 0) {
      const p = batch.drafts[0];
      try {
        if (p.reject) await decideOntologyDraft(p.reject);
      } catch (e) {
        batch.failed(p, e);
      }
      batch.drafts = batch.drafts.filter((d) => d !== p);
    }
  } finally {
    batches.delete(batch);
  }
}

// A page's keepalive requests share 64 KiB of body.
const KEEPALIVE_BYTES = 64 * 1024;

/** The page is going: every held reject is started at once with keepalive, in order until
 *  the keepalive budget is used (a reject not sent costs its draft coming back on the next
 *  read), and its toast is removed, so a page restored from the back-forward cache shows no
 *  Undo for writes already sent. */
function sendOnPageHide(): void {
  // A batch being sent goes on as it is.
  const writes = [...batches]
    .filter((batch) => !batch.sending)
    .flatMap((batch) => {
      batches.delete(batch);
      dismissToast(batch.toastId);
      return batch.drafts.flatMap((p) => (p.reject ? [p.reject] : []));
    });
  let room = KEEPALIVE_BYTES;
  for (const write of writes) {
    // The body sent: the args and the dashboard's `consumer`.
    room -= new Blob([JSON.stringify(write.args)]).size + 32;
    if (room < 0) return;
    decideOntologyDraft(write, { keepalive: true }).catch(() => {
      // The page is gone: the draft comes back on the next read.
    });
  }
}

window.addEventListener("pagehide", sendOnPageHide);
