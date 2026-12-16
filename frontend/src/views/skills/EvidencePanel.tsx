// The runs and memories a revision names as what it was built from, as the server answered
// them to this reader: each entry's place, kind, namespace, id and whether its row still
// exists. An entry in a namespace the reader may not read is never drawn: the server
// answers only how many there are.
import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import { Link } from "@clickhouse/click-ui/Link";
import { getMemoryById, type SkillDetail, type SkillEvidenceEntry } from "../../api";
import { SectionHeading } from "../../components/ui";
import { errorLine } from "../../lib/errorWords";
import { sentenceCase } from "../../lib/format";
import { useAbortableEffect } from "../../lib/hooks";
import { useIdentity, useStore } from "../../lib/state";
import { authorName } from "./revision";

/** The page's word for each kind of entry; a kind a later build answers shows by its name. */
const KIND: Record<string, string> = { memory: "Memory", run: "Run" };
export const kindLabel = (kind: string) => KIND[kind] ?? sentenceCase(kind);

/** "1 entry" or "N entries". */
export const entriesCount = (n: number) => `${n.toLocaleString()} ${n === 1 ? "entry" : "entries"}`;

/** Whether the server answered that the entry's row exists. Anything else reads as gone. */
export const isAvailable = (entry: SkillEvidenceEntry) => entry.available === true;

/** How many entries of the answered revision the server left out of the answer. */
export const withheldCount = (count: number, answered: number) => Math.max(0, count - answered);

/** Said when the read by id finds no row in the header's namespace: the memory was deleted,
 *  or what the id names now is a copy elsewhere. The line names neither as the cause. */
const UNOPENED = "This memory can no longer be opened.";

/** A memory's link that did not open the drawer, with why. It holds the entry as the read
 *  answered it, so the line shows under that entry alone: an entry of another read, also
 *  one at the same position, is another object. */
interface Unopened {
  entry: SkillEvidenceEntry;
  text: string;
}

/**
 * The Evidence section of a namespace's skill page. `detail` is the page's read, which
 * asked for evidence: a revision that names none, and an answer from a server that reads
 * no such flag, draw nothing.
 */
export function EvidencePanel({ detail }: { detail: SkillDetail }) {
  const identity = useIdentity();
  const navigate = useStore((s) => s.navigate);
  const inspect = useStore((s) => s.inspect);
  // The memory link pressed last, until its read answered. A later press replaces it: the
  // answer of the one before is dropped, so the drawer opens on the memory pressed last.
  const [asked, setAsked] = useState<{ entry: SkillEvidenceEntry } | null>(null);
  const [unopened, setUnopened] = useState<Unopened | null>(null);

  useAbortableEffect(
    (_signal, live) => {
      if (!asked) return;
      const { entry } = asked;
      const say = (text: string) => live() && setUnopened({ entry, text });
      // The row is only named here, so a high-sensitivity value is not read. The read takes
      // no signal: the client then bounds it, so a read that stalls ends as a failure the
      // line says, and `live` drops the answer of a press that a later one replaced.
      getMemoryById(identity.org, entry.id, { omit_high_value: true })
        .then((row) => {
          if (!live()) return;
          // The drawer reads by key in the header's namespace: a row the read does not find
          // there is not opened.
          if (!row.found || row.namespace !== identity.namespace) say(UNOPENED);
          else inspect(row.memory_key, { agent: row.agent, userId: row.user_id, sessionId: row.session_id });
        })
        .catch((e: unknown) => say(`Couldn't open this memory: ${errorLine(e, { read: true })}`));
    },
    [asked],
  );

  const count = detail.evidence_count ?? 0;
  if (count <= 0) return null;
  const entries = detail.evidence ?? [];
  const withheld = detail.evidence_withheld ? withheldCount(count, entries.length) : 0;
  const contributors = (detail.contributors ?? []).map(authorName).join(", ");

  const openMemory = (entry: SkillEvidenceEntry) => {
    setUnopened(null);
    setAsked({ entry });
  };

  return (
    <section aria-labelledby="skill-evidence" className="space-y-2">
      <SectionHeading id="skill-evidence" level={2} label="Evidence" />
      <p className="m-0 text-sm text-text-muted">
        The runs and memories this revision was built from. It is published only while each still exists.
      </p>
      {entries.length > 0 && (
        <ul aria-label="Evidence entries" className="m-0 list-none space-y-1 p-0">
          {entries.map((entry) => {
            // The drawer and the Runs page read the header's namespace: an entry of another
            // namespace, and one whose row is gone, has no link.
            const linked = isAvailable(entry) && entry.namespace === identity.namespace;
            return (
              <li key={entry.position} className="text-sm">
                <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
                  <span className="tabular-nums text-text-muted">{entry.position}.</span>
                  <span>{kindLabel(entry.kind)}</span>
                  <span className="font-mono text-xs text-text-muted">{entry.namespace}</span>
                  <span className="min-w-0 break-all font-mono text-xs">{entry.id}</span>
                  {isAvailable(entry) ? (
                    <Badge text="Available" state="success" size="sm" />
                  ) : (
                    <Badge text="Gone" state="danger" size="sm" />
                  )}
                  {linked && entry.kind === "memory" && (
                    <Link
                      component="button"
                      type="button"
                      size="sm"
                      aria-label={`Open memory ${entry.id}`}
                      onClick={() => openMemory(entry)}
                    >
                      Open memory
                    </Link>
                  )}
                  {linked && entry.kind === "run" && (
                    <Link
                      component="button"
                      type="button"
                      size="sm"
                      aria-label={`Open run ${entry.id}`}
                      onClick={() => navigate("runs", { query: { run: entry.id } })}
                    >
                      Open run
                    </Link>
                  )}
                </div>
                {unopened?.entry === entry && (
                  <div role="status" className="text-xs text-text-muted">
                    {unopened.text}
                  </div>
                )}
              </li>
            );
          })}
        </ul>
      )}
      {withheld > 0 && (
        <p className="m-0 text-sm text-text-muted">
          {entriesCount(withheld)} {withheld === 1 ? "is" : "are"} in namespaces you cannot read.
          {contributors && ` ${contributors} could read them when they saved this revision.`}
        </p>
      )}
    </section>
  );
}
