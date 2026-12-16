// The newest correction a worklist card was read with, as the card keeps it beside the
// worklist's answer: a stored card draws it without a read.
import type { CorrectionRow } from "../../../api/corrections";

export interface LastCorrectionRead {
  /** The newest correction the caller may read; null when the list is empty. Absent when
   *  the read did not ask: the worklist did not list the `correction` kind for the caller. */
  last_correction?: CorrectionRow | null;
  /** The list could not be read. */
  last_correction_unread?: true;
}
