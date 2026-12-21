import { useState } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import type { KnowledgeSourceDetail } from "../../lib/knowledgeSources";
import { fmtInt } from "../../lib/format";
import { CopyButton } from "../../components/CopyButton";
import { HeldCases } from "../../components/SuiteHoldNotice";
import { SectionHeading } from "../../components/ui";
import { heldWords } from "../../views/admin/ProposalChecksCell";

/** What the Content section says while a required regression suite holds none of the
 *  source's files. */
export const CONTENT_EMPTY = "No file of this source waits for a regression suite.";

/**
 * What the source's copies hold back: the files a required regression suite holds, as the
 * server listed them to the place's administrator, each with the cases of its text. A
 * source whose copies are in a mirror, and an older server, answer none.
 */
export function Content({ org, namespace, detail }: { org: string; namespace: string; detail: KnowledgeSourceDetail }) {
  const held = detail.sync.checks_held ?? [];
  const heldTotal = detail.sync.checks_held_total ?? 0;
  // The held files whose cases are open, by address. While one is, the list is not a
  // scroll box of its own: a table never sits in a second one.
  const [casesOpen, setCasesOpen] = useState<ReadonlySet<string>>(new Set());
  const showCases = (uri: string, open: boolean) =>
    setCasesOpen((was) => {
      const next = new Set(was);
      if (open) next.add(uri);
      else next.delete(uri);
      return next;
    });
  if (heldTotal === 0) return <p className="text-sm text-text-muted">{CONTENT_EMPTY}</p>;
  return (
    <section>
      <SectionHeading label="Held by a required regression suite" level={4} count={heldTotal} />
      <p className="text-sm text-text-muted">
        These files changed at the source and wait for passing results. The stored revision of each stays served.
      </p>
      <ul className={`mt-1 divide-y divide-border ${casesOpen.size === 0 ? "max-h-64 overflow-y-auto" : ""}`}>
        {held.map((h) => {
          const words = heldWords(h);
          return (
            <li key={h.source_uri} className="space-y-1 py-1.5 text-xs">
              <div className="break-all font-mono">{h.source_uri}</div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span>
                  Suite <span className="break-all font-mono">{h.suite}</span>, revision {fmtInt(h.revision)}
                </span>
                {words && <Badge text={words.text} state={words.state} size="sm" ellipsisContent={false} />}
              </div>
              <div className="flex flex-wrap items-center gap-x-2 gap-y-1">
                <span className="break-all font-mono">{h.content_sha256}</span>
                <CopyButton
                  text={h.content_sha256}
                  label="Copy hash"
                  ariaLabel={`Copy hash of ${h.source_uri}`}
                  className="shrink-0"
                />
              </div>
              {/* The read is the administrator's: the server refuses any other role. */}
              {h.content_sha256 && (
                <HeldCases
                  scope={{ org, namespace }}
                  target={{ sourceUri: h.source_uri }}
                  contentSha256={h.content_sha256}
                  of={h.source_uri}
                  onOpenChange={(open) => showCases(h.source_uri, open)}
                />
              )}
            </li>
          );
        })}
      </ul>
      {heldTotal > held.length && (
        <p className="mt-1 text-xs text-text-muted">and {fmtInt(heldTotal - held.length)} more</p>
      )}
      <p className="mt-1 text-xs text-text-muted">
        An administrator of the namespace records passing results for a hash from a runner, under the document's
        address; the next sync writes the file.
      </p>
    </section>
  );
}
