import type { ReactNode } from "react";
import { Badge } from "@clickhouse/click-ui/Badge";
import type { SearchReference, SearchReferenceHit } from "../../api/reports";
import { CopyButton } from "../../components/CopyButton";
import { PageLink } from "../../components/PageLink";
import { DegradedNoteList } from "../../components/ui/DegradedNotes";
import { ListTime, MetaList, MetaRow, SectionHeading } from "../../components/ui";
import { REQUEST_LINK } from "../../lib/runsWords";
import { versionTime } from "../../lib/versionTime";

const KIND_LABEL: Record<string, string> = { memory: "Memory", document: "Document" };

/** Why a hit carries no mark, and why the list may be shorter than what the caller named:
 *  the server leaves out a hit the reader may not know of, and counts none of them. */
const UNMARKED =
  "A hit is unmarked when its read was not recorded, was recorded after the report was filed, or was another caller's. Hits you may not know are left out.";

/** The revision a hit named: a document's number, a memory's write time read from the
 *  decimal text so no digit is rounded. A hit that named none ("0") shows none. */
function revision(hit: SearchReferenceHit): ReactNode {
  const text = hit.version_text ?? "";
  if (!text || text === "0") return null;
  if (hit.kind === "document") return <span>Revision {text}</span>;
  const written = versionTime(text);
  return written ? <ListTime time={written} /> : <span className="font-mono">{text}</span>;
}

/**
 * What the search behind a report with no target answered, as the report's caller stated
 * it: the op, its request id, the verdict codes it carried and the hits it named. The
 * server confirms none of this, which the heading says. The one thing it adds is the mark
 * on a hit the read record held under that request id when the report was filed.
 *
 * The hits are the ones the server served this reader. An empty list is "No hits to
 * show.", never that the caller named none: a hit the reader may not know of is left out.
 * The request id links to what the request served in `namespace`, the report's.
 */
export function ReportSearch({ search, namespace }: { search: SearchReference; namespace: string }) {
  const hits = search.hits ?? [];
  const degraded = search.degraded ?? [];
  const codes: [string, string | undefined][] = [
    ["Abstain code", search.abstain_code],
    ["Term leg", search.term_leg],
    ["Retrieval risk", search.retrieval_risk],
  ];
  return (
    <section className="space-y-2">
      <SectionHeading label="What the search answered, as the caller reported it" level={3} />
      <MetaList>
        <MetaRow label="Operation" mono>
          {search.op}
        </MetaRow>
        <MetaRow label="Request">
          <span className="flex flex-wrap items-center gap-2">
            <span className="break-all font-mono">{search.request_id}</span>
            <CopyButton
              text={search.request_id}
              label="Copy"
              ariaLabel="Copy the search's request id"
              className="shrink-0"
            />
            <PageLink view="runs" query={{ request: search.request_id }} namespace={namespace} mono={false}>
              {REQUEST_LINK}
            </PageLink>
          </span>
        </MetaRow>
        {codes.map(([label, value]) =>
          value ? (
            <MetaRow key={label} label={label} mono>
              {value}
            </MetaRow>
          ) : null,
        )}
        {degraded.length > 0 && (
          // The row's label names the list, and the block records an earlier search: the bare
          // list, with no lead-in and no status region.
          <MetaRow label="Degraded">
            <DegradedNoteList notes={degraded} />
          </MetaRow>
        )}
        <MetaRow label="Hits">
          {hits.length > 0 ? (
            <ul className="m-0 list-none space-y-1 p-0">
              {hits.map((hit) => (
                <li key={`${hit.kind}:${hit.key}`} className="flex flex-wrap items-center gap-x-2">
                  <span>{KIND_LABEL[hit.kind] ?? hit.kind}</span>
                  <span className="break-all font-mono">{hit.key}</span>
                  {revision(hit)}
                  {hit.recorded === true && <Badge text="In the read record" state="neutral" size="sm" />}
                </li>
              ))}
            </ul>
          ) : (
            "No hits to show."
          )}
        </MetaRow>
      </MetaList>
      <p className="m-0 text-xs text-text-muted">{UNMARKED}</p>
    </section>
  );
}
