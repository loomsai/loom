import { useState } from "react";
import { sqlAccess, type SqlAccess, type SqlAccessScope } from "../api/sqlAccess";
import { SkeletonText } from "../components/Skeleton";
import { ListTime, LoadingSkeleton, Summary } from "../components/ui";
import { Modal } from "../components/ui/Modal";
import { asSentence, humanizeError } from "../lib/errorWords";
import { useAbortableEffect } from "../lib/hooks";
import { isOpAbsent } from "../lib/opAbsent";
import { useOpReason } from "../lib/useOpReason";

const LABEL = "SQL read access";

// The views of the SQL surface by their short names, in the order the server lists them.
const VIEWS = ["memories", "memory_history", "conversations", "agent_events", "usage_daily", "runs"];

// How a grant covers the namespace, in words.
const COVERS: Record<SqlAccessScope, string> = {
  namespace: "This namespace, by name",
  organization: "Every namespace of the organization",
  deployment: "The whole deployment",
};

/** The views the listed users hold between them, in the surface's order; a view this
 *  build does not know comes last. */
function viewsHeld(answer: SqlAccess): string[] {
  const held = new Set(answer.grants.flatMap((g) => g.views ?? []));
  return [...VIEWS.filter((v) => held.has(v)), ...[...held].filter((v) => !VIEWS.includes(v))];
}

/** What the line says after its label: `none`, the count of SQL users with their views,
 *  or the server's statement for an answer the count alone would misstate (views that
 *  were not read or that nobody holds, a restricted namespace, a list that stops). */
export function sqlAccessSummary(answer: SqlAccess): string {
  const plain =
    !answer.views_unread && !answer.restricted && !answer.restricted_in_configuration_only && !answer.truncated;
  if (plain && answer.total === 0) return "none";
  const views = viewsHeld(answer);
  if (!plain || views.length === 0) return answer.statement;
  return `${answer.total} SQL ${answer.total === 1 ? "user" : "users"} (${views.join(", ")})`;
}

/** What the read answered: null while it is out, "absent" from a server that does not
 *  serve the operation, the error's words when it gave no answer. */
type Read = SqlAccess | "absent" | { failed: string } | null;

/** Who reads a namespace through the SQL views, on one line: `SQL read access: none`, or
 *  the SQL users and their views. Opened, it shows the server's statement and one row for
 *  each grant: its views, how it covers the namespace and when it was last changed, with
 *  the user's name where the server gives one (a caller who administers the namespace).
 *  Read-only: grants are made with `loom sql-access`. A caller with no known role on the
 *  namespace sees no line. A server that does not serve the operation shows no line, or a
 *  sentence that says so where the line starts open. */
export function SqlAccessLine({
  org,
  namespace,
  startOpen = false,
}: {
  org: string;
  namespace: string;
  startOpen?: boolean;
}) {
  const reads = useOpReason("insights.sql_access", namespace) === null;
  const [read, setRead] = useState<Read>(null);

  useAbortableEffect(
    (signal, live) => {
      setRead(null);
      if (!reads) return;
      sqlAccess({ org, namespace }, { signal })
        .then((answer) => live() && setRead(answer))
        .catch(
          (e) =>
            live() &&
            setRead(isOpAbsent(e) ? "absent" : { failed: asSentence(humanizeError(e, { bare: true, read: true })) }),
        );
    },
    [org, namespace, reads],
  );

  if (!reads) return null;
  if (read === "absent") {
    // The row menu's dialog holds this line alone, so there it says why it has no answer.
    return startOpen ? <p className="m-0 text-sm">This server does not report {LABEL}.</p> : null;
  }
  if (read === null) {
    return (
      <LoadingSkeleton label={`Loading ${LABEL}`}>
        <SkeletonText lines={1} />
      </LoadingSkeleton>
    );
  }
  if ("failed" in read) {
    return (
      <p role="alert" className="m-0 text-sm">
        {LABEL} could not be read. {read.failed}
      </p>
    );
  }
  const summary = sqlAccessSummary(read);
  const line = `${LABEL}: ${summary}`;
  if (read.grants.length === 0) return <p className="m-0 text-sm">{line}</p>;
  const named = read.grants.some((g) => g.user !== null);
  return (
    <details className="rounded-lg border border-border" open={startOpen}>
      <Summary className="px-3 py-2.5 text-sm">{line}</Summary>
      <div className="space-y-2 px-3 pb-3">
        {/* The line already says the statement when the count alone would misstate it. */}
        {summary !== read.statement && <p className="m-0 text-sm">{read.statement}</p>}
        <div className="overflow-x-auto">
          <table className="native-table text-sm">
            <caption className="sr-only">SQL users granted {namespace}</caption>
            <thead>
              <tr>
                {named && <th scope="col">SQL user</th>}
                <th scope="col">Views</th>
                <th scope="col">Covers</th>
                <th scope="col">Last changed</th>
              </tr>
            </thead>
            <tbody>
              {read.grants.map((grant, i) => (
                // A grant with no name has no key of its own; the list is read whole.
                <tr key={grant.user ?? i}>
                  {named && <td className="break-all font-mono">{grant.user}</td>}
                  <td>
                    {grant.views === null ? "Not read" : grant.views.length > 0 ? grant.views.join(", ") : "None"}
                  </td>
                  <td>{COVERS[grant.scope] ?? grant.scope}</td>
                  <td>
                    <ListTime time={grant.updated_at} quiet />
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="m-0 text-xs text-text-muted">
          An operator grants and revokes SQL access with <code>loom sql-access</code>.
        </p>
      </div>
    </details>
  );
}

/** The line in a dialog of its own, opened: what a member who does not administer the
 *  namespace opens from its row's menu. */
export function SqlAccessDialog({
  org,
  namespace,
  onOpenChange,
}: {
  org: string;
  namespace: string;
  onOpenChange: (open: boolean) => void;
}) {
  return (
    <Modal open={true} onOpenChange={onOpenChange} title={`${LABEL} · ${namespace}`} className="w-full max-w-[600px]">
      <SqlAccessLine org={org} namespace={namespace} startOpen />
    </Modal>
  );
}
