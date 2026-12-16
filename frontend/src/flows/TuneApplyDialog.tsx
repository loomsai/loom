import { useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { applyTune, type TuneApplyResult, type TuneProposal } from "../api";
import { DiffView } from "../components/DiffView";
import { Alert } from "../components/ui";
import { Modal, ModalFooter } from "../components/ui/Modal";
import { humanizeError } from "../lib/errorWords";
import { randomId } from "../views/assistant/conversations";

/** The targets `namespace.tune_apply` writes, as the dialog says them. */
const TARGET_WORDS = { "namespace.guide": "Namespace guide", "namespace.category": "Category" } as const;

/** A draft `namespace.tune_apply` writes. */
export type AppliedDraft = TuneProposal & { target: keyof typeof TARGET_WORDS };

/** Whether `namespace.tune_apply` writes this draft: a guide or a category whose write is a
 *  Loom op with its whole arguments. Any other draft is applied by its own route. */
export function tuneApplies(p: TuneProposal): p is AppliedDraft {
  return p.target in TARGET_WORDS && (p.apply.via ?? "op") === "op" && p.apply.args_complete;
}

/**
 * The review before the tune card's ticked drafts are applied: each draft's target, title,
 * current and proposed text, and whether it can be undone. Apply sends one
 * `namespace.tune_apply` naming the drafts by id, never by value, under the person's token.
 *
 * The idempotency key is made when the dialog opens and kept while it stays open: a retry
 * after a lost answer is the same request and shows the first call's outcomes, and a dialog
 * opened again is a new request. A call that fails keeps the dialog open with the reason.
 */
export function TuneApplyDialog({
  org,
  namespace,
  drafts,
  onApplied,
  onClose,
}: {
  org: string;
  namespace: string;
  /** The ticked drafts, in the card's order. */
  drafts: AppliedDraft[];
  onApplied: (results: TuneApplyResult[]) => void;
  onClose: () => void;
}) {
  const [key] = useState(randomId);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const apply = async () => {
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      const r = await applyTune({ org, namespace }, drafts, key);
      onApplied(r.results);
    } catch (e) {
      setError(`Applying the drafts failed: ${humanizeError(e, { bare: true })}`);
      setBusy(false);
    }
  };

  return (
    <Modal
      open
      onOpenChange={(v) => !v && !busy && onClose()}
      title={`Apply ${drafts.length} ${drafts.length === 1 ? "draft" : "drafts"} to ${namespace}?`}
      description="Loom applies each draft only if it would still propose it now."
      className="w-full max-w-[720px]"
    >
      {/* A named, focusable region: a keyboard reaches and scrolls the drafts above the actions. */}
      <section
        // biome-ignore lint/a11y/noNoninteractiveTabindex: a scrolling region takes focus so its drafts scroll from the keyboard
        tabIndex={0}
        aria-label="Drafts to apply"
        className="max-h-[60vh] overflow-y-auto"
      >
        <ul className="space-y-4">
          {drafts.map((p) => (
            <li key={p.id} className="space-y-2 text-sm" data-draft={p.id}>
              <p className="break-words font-semibold text-text">{p.title}</p>
              <p className="text-xs text-text-muted">{TARGET_WORDS[p.target]}</p>
              {p.target === "namespace.guide" ? (
                <DiffView prev={p.current} next={p.proposed} prevLabel="Current" nextLabel="Proposed" />
              ) : (
                <dl className="grid grid-cols-[max-content_1fr] gap-x-3 gap-y-1 text-xs">
                  <dt className="text-text-muted">Name</dt>
                  <dd className="break-all font-mono">{String(p.apply.args.name ?? "")}</dd>
                  <dt className="text-text-muted">Current</dt>
                  <dd className="break-words">{p.current || "(none)"}</dd>
                  <dt className="text-text-muted">Proposed</dt>
                  <dd className="break-words">{String(p.apply.args.description ?? "")}</dd>
                </dl>
              )}
              <p className="text-xs text-text-muted">
                {p.target === "namespace.guide" ? "Undo: available" : "No undo: corrected by registering it again"}
              </p>
            </li>
          ))}
        </ul>
      </section>
      {error && <Alert role="alert" state="danger" text={error} />}
      <ModalFooter>
        <Button type="secondary" htmlType="button" disabled={busy} onClick={onClose}>
          Cancel
        </Button>
        <Button type="primary" htmlType="button" disabled={busy} loading={busy} onClick={() => void apply()}>
          Apply
        </Button>
      </ModalFooter>
    </Modal>
  );
}
