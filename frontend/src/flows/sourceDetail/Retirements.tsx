import { MetaList, MetaRow, SectionHeading } from "../../components/ui";
import { relativeTime } from "../../lib/format";
import { digestPrefix, mechanismWords, type SourceRetirements } from "../../lib/knowledgeSources";
import { causeWords } from "../../lib/legalHolds";

/** The panel's heading. */
export const RETIREMENTS_HEADING = "Retirements";

/**
 * How a source's documents were retired and removed over the server's window, for an
 * admin of its namespace: each way a retirement was decided with its cause, count and
 * newest time, then the newest listing decision (when, how many items it listed, the first
 * characters of its digest and of the reader profile's digest, how many it retired).
 */
export function Retirements({ retirements, kind }: { retirements: SourceRetirements; kind: string }) {
  const last = retirements.last_listing;
  return (
    <section>
      <SectionHeading label={RETIREMENTS_HEADING} level={4} caption={`Last ${retirements.days} days`} />
      {retirements.counts.length === 0 ? (
        <p className="text-sm text-text-muted">No document was retired or removed.</p>
      ) : (
        <ul className="mt-1 divide-y divide-border">
          {retirements.counts.map((c) => (
            <li key={`${c.mechanism}:${c.cause}`} className="flex items-center gap-2 py-1.5 text-xs">
              <span className="min-w-0 flex-1 break-words">
                {mechanismWords(c.mechanism)} · {causeWords(c.cause, kind)}
              </span>
              <span className="tabular-nums">{c.count.toLocaleString()}</span>
              <span className="text-text-muted">{relativeTime(c.last_at)}</span>
            </li>
          ))}
        </ul>
      )}
      {last && (
        <MetaList className="mt-2">
          <MetaRow label="Last listing">
            {relativeTime(last.at)}: {last.listing_count.toLocaleString()} listed, {last.retired.toLocaleString()}{" "}
            retired
          </MetaRow>
          <MetaRow label="Listing digest" mono>
            {digestPrefix(last.listing_digest)}
          </MetaRow>
          <MetaRow label="Profile digest" mono>
            {digestPrefix(last.profile_digest)}
          </MetaRow>
        </MetaList>
      )}
    </section>
  );
}
