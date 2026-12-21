import { useState } from "react";
import { namespaceWorklist, type NamespaceWorklist } from "../../api";
import { ListState } from "../../components/ui/ListState";
import { TableSkeleton } from "../../components/Skeleton";
import { DegradedNotes } from "../../components/ui/DegradedNotes";
import { useAbortableEffect } from "../../lib/hooks";
import { useIdentity } from "../../lib/state";
import { NOTHING_IN_WHAT_WAS_READ } from "../../lib/worklistWords";
import { KindSection, worklistKindLabel } from "../assistant/cards/WorklistBody";
import { CardSection } from "../assistant/cards/section";

/** The rows each kind shows before its List all. */
const ROWS = 20;

/**
 * The Review queue's Other tab: what waits for a decision in the worklist kinds that have
 * no tab of their own, a section each, as the Ask AI worklist card shows them: why the
 * kind's rows wait, and each row opening where it is settled (the memory drawer, the
 * Stewardship tab, the document's section, the suite).
 */
export function OtherDecisionsPanel({ kinds }: { kinds: string[] }) {
  const identity = useIdentity();
  const [answer, setAnswer] = useState<NamespaceWorklist | null>(null);
  const [error, setError] = useState<unknown>(null);
  const [reload, setReload] = useState(0);
  useAbortableEffect(
    (signal, live) => {
      setError(null);
      namespaceWorklist(identity, { kinds, limit: ROWS, signal })
        .then((r) => live() && setAnswer(r))
        .catch((e) => live() && setError(e));
    },
    [identity.org, identity.namespace, reload],
  );
  if (error)
    return <ListState kind="error" things="what else waits" error={error} onRetry={() => setReload((n) => n + 1)} />;
  if (answer === null) return <TableSkeleton label="Loading what else waits" />;
  const listed = answer.kinds.filter((k) => kinds.includes(k.kind));
  const waiting = listed.filter((k) => k.total > 0);
  // A count cut short before it found any is not a count of 0: its kind is named.
  const cut = listed.filter((k) => k.total === 0 && k.capped);
  const notes = answer.degraded ?? [];
  return (
    <CardSection.Provider value={{ prefix: "other", level: 2 }}>
      <div className="space-y-5">
        <DegradedNotes notes={notes} />
        {cut.map((k) => (
          <p key={k.kind} className="m-0 text-sm text-text-muted">
            {worklistKindLabel(k.kind)}: the count was cut short before it found any.
          </p>
        ))}
        {waiting.length === 0 && cut.length === 0 ? (
          <p className="m-0 text-sm text-text-muted" role="status">
            {/* A kind that went unread is not known to be one where nothing waits. */}
            {notes.length > 0 ? NOTHING_IN_WHAT_WAS_READ : "Nothing else waits for a decision."}
          </p>
        ) : (
          waiting.map((k) => (
            <KindSection
              key={k.kind}
              kind={k}
              namespace={identity.namespace}
              answer={answer}
              shownNotes={notes}
              blocked={null}
            />
          ))
        )}
      </div>
    </CardSection.Provider>
  );
}
