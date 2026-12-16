// Who holds a grant on a skill's namespace: the people and tokens a published skill is
// served to. The list is the namespace's grants as the server answers them: the panel
// counts nobody and says nothing of who may publish.
import { useId, useState } from "react";
import { Alert, Loading, SectionHeading } from "../../components/ui";
import { humanizeError } from "../../lib/errorWords";
import { displaySubject } from "../../lib/grantSubject";
import { allGrants, type GrantsAt } from "../../lib/grantPages";
import { useAbortableEffect } from "../../lib/hooks";
import { useIdentity } from "../../lib/state";
import { useOpReason } from "../../lib/useOpReason";

type Read = { namespace: string } & ({ grants: GrantsAt } | { error: unknown });

/** The grants in force on `namespace`, for a caller who may list them; nothing for one who
 *  may not. */
export function ReachPanel({ namespace }: { namespace: string }) {
  const { org } = useIdentity();
  const hidden = useOpReason("grants.list", namespace) !== null;
  const [read, setRead] = useState<Read | null>(null);
  // A page can hold two panels, the Decision section's and the Archive confirmation's.
  const headingId = useId();

  useAbortableEffect(
    async (signal, live) => {
      if (hidden) return;
      try {
        const grants = await allGrants({ org, namespace }, signal);
        if (live()) setRead({ namespace, grants });
      } catch (e) {
        if (live()) setRead({ namespace, error: e });
      }
    },
    [org, namespace, hidden],
  );

  if (hidden) return null;
  const now = read?.namespace === namespace ? read : null;
  // A grant that waits for approval reads nothing yet.
  const readers = now && "grants" in now ? now.grants.rows.filter((g) => g.status === "active") : [];
  return (
    <section aria-labelledby={headingId}>
      <SectionHeading id={headingId} level={3} label="Who can read this namespace" />
      <p className="m-0 mb-1 text-sm text-text-muted">People who can read this namespace also read its memories.</p>
      {now === null && <Loading label="Reading who can read this namespace" layout="inline" />}
      {now && "error" in now && <Alert role="alert" state="danger" text={humanizeError(now.error, { read: true })} />}
      {now && "grants" in now && (
        <>
          {readers.length === 0 ? (
            <p className="m-0 text-sm text-text-muted">No grant on this namespace is in force.</p>
          ) : (
            <ul
              aria-label="Who can read this namespace"
              // biome-ignore lint/a11y/noNoninteractiveTabindex: a long list scrolls in this box, and the keyboard scrolls it only once it has focus
              tabIndex={0}
              className="m-0 max-h-40 space-y-0.5 overflow-auto text-sm wrap-anywhere"
            >
              {readers.map((g) => (
                <li key={g.subject}>
                  {displaySubject(g.subject)} <span className="text-xs text-text-muted">{g.role}</span>
                </li>
              ))}
            </ul>
          )}
          {now.grants.cut && (
            <p className="m-0 text-xs text-text-muted">The namespace holds more grants than are listed here.</p>
          )}
        </>
      )}
    </section>
  );
}
