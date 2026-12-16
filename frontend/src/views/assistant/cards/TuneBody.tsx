import { useId, useRef, useState } from "react";
import { Button } from "@clickhouse/click-ui/Button";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import {
  decideOntologyDraft,
  saveNamespaceGuide,
  type NamespaceTune,
  type TuneApply,
  type TuneApplyResult,
  type TuneApplyStatus,
  type TuneProposal,
} from "../../../api";
import { confirmAction } from "../../../components/ConfirmDialog";
import { CopyButton } from "../../../components/CopyButton";
import { toast, toastError } from "../../../components/Toast";
import { Unavailable } from "../../../components/ui";
import { GuideDialog } from "../../../flows/GuideDialog";
import { TuneApplyDialog, tuneApplies } from "../../../flows/TuneApplyDialog";
import { announceAssistant } from "../../../lib/assistantDockRuntime";
import { useNamespaceRoleRead } from "../../../lib/namespaceRole";
import { callReason } from "../../../lib/callReason";
import { canCall } from "../../../lib/canCall";
import { useStore } from "../../../lib/state";
import { ReviewChanges } from "../ReviewChanges";

/** "Read again to apply": a card restored from History shows what was read then, so a draft
 *  is applied only from a read made now. */
export const staleReason = (readAt: number | undefined) =>
  `Read again to apply; this read is from ${readAt ? new Date(readAt).toLocaleString() : "an earlier visit"}.`;

/** What `namespace.tune_apply` answered for a draft, as the card says it. */
const STATUS_WORDS: Record<TuneApplyStatus, string> = {
  applied: "Applied",
  noop: "Already in place",
  refused: "Refused: it changed since the drafts were read",
  not_proposed: "No longer proposed",
  not_applicable: "Not applied from this card",
  failed: "Failed",
};

/**
 * The tune card's body: the drafts namespace.tune returned, each with the person's own
 * control. A guide or category draft has a tick box; "Apply selected" opens the review of
 * the ticked drafts, and its confirm sends them, by id, in one namespace.tune_apply (a
 * writer's). Each draft then shows what the answer said in place of its tick box: an applied
 * guide draft can be undone, and one that changed since the read offers to read the drafts
 * again. A guide draft also opens in the guide editor on top of the guide read now. An
 * ontology draft has Accept and Reject, each sending the draft's own
 * namespace.register_ontology write (an admin's). Any other draft is copied, and its "How
 * to apply" says who applies it. The assistant applies nothing. The controls write to the
 * namespace the drafts were read in and follow the person's role there, not in the
 * header's. The outcomes are this card's state: a read again starts without them, and
 * they are not stored with the conversation.
 */
export function TuneBody({
  tune,
  fresh,
  readAt,
  onReadAgain,
}: {
  tune: NamespaceTune;
  fresh: boolean;
  readAt?: number;
  /** The card's own "Read again". */
  onReadAgain: () => void;
}) {
  const identity = useStore((s) => s.identity);
  const whoami = useStore((s) => s.whoami);
  const roleRead = useNamespaceRoleRead(tune.namespace);
  const [guideDraft, setGuideDraft] = useState<TuneProposal | null>(null);
  const [ticked, setTicked] = useState<ReadonlySet<string>>(new Set());
  const [reviewing, setReviewing] = useState(false);
  const [outcomes, setOutcomes] = useState<Record<string, TuneApplyResult>>({});
  const [undone, setUndone] = useState<ReadonlySet<string>>(new Set());
  const [decided, setDecided] = useState<Record<string, "Accepted" | "Rejected">>({});
  // The drafts whose Accept or Reject is in flight: each locks only its own buttons.
  const [deciding, setDeciding] = useState<ReadonlySet<string>>(new Set());
  const reasonId = useId();
  // The draft whose outcome takes the focus its removed Accept or Reject button had.
  const focusOutcome = useRef<string | null>(null);
  if (!identity) return null;
  const scope = { org: identity.org, namespace: tune.namespace };
  const stale = fresh ? null : staleReason(readAt);
  const applyReason = stale ?? callReason("namespace.tune_apply", roleRead, whoami, tune.namespace);
  const guideReason = stale ?? callReason("namespace.guide_set", roleRead, whoami, tune.namespace);
  const ontologyReason = stale ?? callReason("namespace.register_ontology", roleRead, whoami, tune.namespace);

  const applicable = tune.proposals.filter(tuneApplies);
  // A draft has its tick box until it has an outcome; a failed one can be sent again.
  const tickable = (p: TuneProposal) => !outcomes[p.id] || outcomes[p.id].status === "failed";
  const selected = applyReason ? [] : applicable.filter((p) => ticked.has(p.id) && tickable(p));

  const tick = (id: string, on: boolean) =>
    setTicked((was) => {
      const next = new Set(was);
      if (on) next.add(id);
      else next.delete(id);
      return next;
    });

  const applied = (results: TuneApplyResult[]) => {
    setOutcomes((was) => ({ ...was, ...Object.fromEntries(results.map((r) => [r.id, r])) }));
    setTicked(new Set());
    setReviewing(false);
    // The outcomes land in the card while the focus goes back to "Apply selected".
    const title = (id: string) => applicable.find((p) => p.id === id)?.title ?? id;
    announceAssistant(results.map((r) => `${title(r.id)}: ${STATUS_WORDS[r.status]}`).join(". "));
  };

  const undo = async (p: TuneProposal, expectedRevision: number) => {
    const ok = await confirmAction({
      title: "Restore the guide as it was before this draft?",
      confirmLabel: "Restore",
    });
    if (!ok) return;
    try {
      // The summary is left out, so the guide keeps the one it has.
      const r = await saveNamespaceGuide(scope.org, scope.namespace, {
        content: p.current,
        expected_revision: expectedRevision,
        note: "Undo of an applied tune draft",
      });
      if (r.conflict) {
        toast("The guide changed since the draft was applied. Open the guide to merge.", "info");
        return;
      }
      setUndone((was) => new Set(was).add(p.id));
      toast("Guide restored", "ok");
    } catch (e) {
      toastError("Restoring the guide failed", e);
    }
  };

  const decide = async (p: TuneProposal, write: TuneApply, word: "Accepted" | "Rejected") => {
    setDeciding((was) => new Set(was).add(p.id));
    try {
      await decideOntologyDraft(write);
      focusOutcome.current = p.id;
      setDecided((was) => ({ ...was, [p.id]: word }));
      announceAssistant(`${p.title}: ${word}`);
    } catch (e) {
      toastError(word === "Accepted" ? "Accepting the draft failed" : "Rejecting the draft failed", e);
    } finally {
      setDeciding((was) => {
        const next = new Set(was);
        next.delete(p.id);
        return next;
      });
    }
  };

  const ontologyActions = (p: TuneProposal, reject: TuneApply) =>
    decided[p.id] ? (
      <p
        className="text-sm font-medium text-text"
        data-testid="tune-outcome"
        tabIndex={-1}
        ref={(el) => {
          // Only when the focus was left nowhere: a person who moved on keeps their place.
          const lost = !document.activeElement || document.activeElement === document.body;
          if (el && focusOutcome.current === p.id && lost) el.focus();
          if (el && focusOutcome.current === p.id) focusOutcome.current = null;
        }}
      >
        {decided[p.id]}
      </p>
    ) : (
      <div className="flex flex-wrap items-start gap-3">
        {(
          [
            ["Accept", p.apply, "Accepted"],
            ["Reject", reject, "Rejected"],
          ] as const
        ).map(([label, write, word]) => (
          <Unavailable key={label} reason={ontologyReason}>
            <Button
              type="secondary"
              htmlType="button"
              disabled={deciding.has(p.id)}
              aria-label={`${label} ${p.proposed}`}
              onClick={() => void decide(p, write, word)}
            >
              {label}
            </Button>
          </Unavailable>
        ))}
      </div>
    );

  const outcome = (p: TuneProposal) => {
    const r = outcomes[p.id];
    if (!r) return null;
    const changed = r.status === "refused" || r.status === "not_proposed";
    const undoOf = r.status === "applied" && !undone.has(p.id) ? r.undo : null;
    return (
      <div className="space-y-1" data-testid="tune-outcome" data-status={r.status}>
        <p className="text-sm font-medium text-text">{undone.has(p.id) ? "Undone" : STATUS_WORDS[r.status]}</p>
        {r.detail && <p className="text-xs text-text-muted break-words">{r.detail}</p>}
        {undoOf && (
          <Unavailable reason={guideReason}>
            <Button
              type="secondary"
              htmlType="button"
              onClick={() => void undo(p, undoOf.expected_revision)}
              aria-label={`Undo ${p.title}`}
            >
              Undo
            </Button>
          </Unavailable>
        )}
        {changed && (
          <Button type="secondary" htmlType="button" onClick={onReadAgain}>
            Refresh drafts
          </Button>
        )}
      </div>
    );
  };

  const actions = (p: TuneProposal) => {
    const a = p.apply;
    if (p.reject) return ontologyActions(p, p.reject);
    if (!tuneApplies(p) && !((a.via ?? "op") === "op" && a.op === "namespace.guide_set"))
      return <CopyButton text={JSON.stringify(a.args, null, 2)} label="Copy the change" className="self-start" />;
    return (
      <div className="flex flex-wrap items-start gap-3">
        {tuneApplies(p) && outcome(p)}
        {tuneApplies(p) && tickable(p) && (
          // A title carries a tag or prefix of any length: its label wraps inside a word
          // where the docked panel is at its narrowest.
          <div className="min-w-0 max-w-full [overflow-wrap:anywhere]">
            <Checkbox
              label={p.title}
              checked={!applyReason && ticked.has(p.id)}
              disabled={!!applyReason}
              aria-describedby={applyReason ? reasonId : undefined}
              onCheckedChange={(c) => tick(p.id, c === true)}
            />
          </div>
        )}
        {a.op === "namespace.guide_set" && (
          <Unavailable reason={guideReason}>
            <Button type="secondary" htmlType="button" onClick={() => setGuideDraft(p)}>
              Review in the guide editor
            </Button>
          </Unavailable>
        )}
      </div>
    );
  };

  return (
    <>
      <ReviewChanges tune={tune} actions={actions} />
      {applicable.length > 0 && (
        <div>
          {/* The disabled tick boxes are described by the same reason the button shows. */}
          {applyReason && (
            <span id={reasonId} className="sr-only">
              {applyReason}
            </span>
          )}
          {/* Never disabled: with nothing ticked it keeps the focus the dialog hands back
              after an apply. Secondary: the panel's one primary is the composer's Ask. */}
          <Unavailable reason={applyReason ?? (selected.length === 0 ? "No draft is ticked." : null)}>
            <Button type="secondary" htmlType="button" onClick={() => setReviewing(true)}>
              {`Apply selected (${selected.length})`}
            </Button>
          </Unavailable>
        </div>
      )}
      {reviewing && selected.length > 0 && (
        <TuneApplyDialog
          org={scope.org}
          namespace={scope.namespace}
          drafts={selected}
          onApplied={applied}
          onClose={() => setReviewing(false)}
        />
      )}
      {guideDraft && (
        <GuideDialog
          open
          onOpenChange={(v) => {
            if (!v) setGuideDraft(null);
          }}
          org={scope.org}
          namespace={scope.namespace}
          canEdit={canCall("namespace.guide_set", roleRead.role, whoami)}
          editReason={callReason("namespace.guide_set", roleRead, whoami, tune.namespace)}
          initialContent={String(guideDraft.apply.args.content ?? guideDraft.proposed)}
          baseRevision={
            typeof guideDraft.apply.args.expected_revision === "number"
              ? guideDraft.apply.args.expected_revision
              : undefined
          }
          initialNote={String(guideDraft.apply.args.note ?? "")}
          onSaved={() => setGuideDraft(null)}
        />
      )}
    </>
  );
}
