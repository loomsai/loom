/**
 * The connected sources a passage search can also ask now (`live_sources` of
 * `knowledge.search`), and what they answered. The picker lists the person's own
 * connected sources that keep no copy and are of a kind with a search of its own, in the
 * places the panel searches: what `knowledge.source.list` answers, and the server
 * decides, so a picked source it cannot search reads `skipped`. The results show each
 * hit and one line per source in the server's words; no count, status or reason is
 * worked out here. Nothing is kept between visits.
 */
import { useEffect, useId, useState } from "react";
import { Checkbox } from "@clickhouse/click-ui/Checkbox";
import { Icon } from "@clickhouse/click-ui/Icon";
import type { KnowledgeLive, LiveSourceOutcome, LiveSourceRef } from "../api";
import { listKnowledgeSources } from "../api/knowledgeSources";
import { ExternalLink } from "../components/ui/ExternalLink";
import { ListRow } from "../components/ui/ListRow";
import { useLoaderDelay } from "../components/ui/Loading";
import { SectionHeading } from "../components/ui/SectionHeading";
import { inTurn } from "../lib/inTurn";
import { displayLink } from "../lib/displayLink";
import type { KnowledgeSource } from "../lib/knowledgeSources";

// The most sources one search names (`live_sources` of `knowledge.search`).
const MAX_LIVE_SOURCES = 3;
// The places read: the panel's and the first nine others it searches. A source in a
// further place is named on the command line.
const PLACES_READ = 10;
const READS_AT_ONCE = 4;
// The kinds with a search of their own.
const SEARCHED_KINDS = new Set(["gdrive", "notion", "linear"]);

function searchable(s: KnowledgeSource): boolean {
  return (
    s.owned_by_caller === true &&
    s.credential_mode === "connected" &&
    s.access === "mirrored" &&
    SEARCHED_KINDS.has(s.kind)
  );
}

/** The searchable sources of `places`, in the places' order. A place whose list could
 *  not be read lists none. */
async function readSources(org: string, places: string[], signal: AbortSignal): Promise<LiveSourceRef[]> {
  const read = await inTurn(places, READS_AT_ONCE, async (namespace) => {
    try {
      const list = await listKnowledgeSources({ org, namespace }, { signal });
      return list.sources.filter(searchable).map((s) => ({ namespace, name: s.name }));
    } catch {
      // The sources read elsewhere are listed.
      return [];
    }
  });
  return read.flat();
}

/** Shown while the lists are read; mounted per read, so each waits before it shows. */
function LoadingSources() {
  return useLoaderDelay() ? (
    <div className="flex items-center gap-2 text-xs text-text-muted">
      <Icon name="loading-animated" size="sm" aria-hidden="true" />
      <span>Loading live sources</span>
    </div>
  ) : null;
}

const same = (a: LiveSourceRef, b: LiveSourceRef) => a.namespace === b.namespace && a.name === b.name;

export function LiveSourcePicker({
  org,
  places,
  placeLabel,
  picked,
  onChange,
}: {
  org: string;
  /** The places the panel searches, its own first. */
  places: string[];
  /** A place's name; its namespace when the panel names no place. */
  placeLabel?: (namespace: string) => string;
  /** The sources picked, in the order picked. */
  picked: LiveSourceRef[];
  onChange: (picked: LiveSourceRef[]) => void;
}) {
  const key = JSON.stringify(places.slice(0, PLACES_READ));
  const [state, setState] = useState<{ org: string; key: string; sources: LiveSourceRef[] } | null>(null);
  // Read when the panel opens and when its places change.
  useEffect(() => {
    const ctl = new AbortController();
    void readSources(org, JSON.parse(key) as string[], ctl.signal).then((sources) => {
      if (!ctl.signal.aborted) setState({ org, key, sources });
    });
    return () => ctl.abort();
  }, [org, key]);
  const noteId = useId();
  // A list read for other places never shows under these.
  const sources = state?.org === org && state.key === key ? state.sources : null;
  if (sources === null) return <LoadingSources />;
  // Every read failed, or no source qualifies: the panel works without the control.
  if (!sources.length) return null;
  const full = picked.length >= MAX_LIVE_SOURCES;
  return (
    <fieldset className="m-0 min-w-0 border-0 p-0">
      <legend className="mb-1.5 block p-0 text-xs font-medium text-text-muted">Live sources</legend>
      <div className="flex flex-wrap gap-x-4 gap-y-2">
        {sources.map((s) => {
          const on = picked.some((p) => same(p, s));
          const refused = full && !on;
          return (
            <Checkbox
              key={`${s.namespace}\n${s.name}`}
              label={`${s.name} in ${placeLabel ? placeLabel(s.namespace) : s.namespace}`}
              checked={on}
              disabled={refused}
              aria-describedby={refused ? noteId : undefined}
              onCheckedChange={() => onChange(on ? picked.filter((p) => !same(p, s)) : [...picked, s])}
            />
          );
        })}
      </div>
      {full && (
        <p id={noteId} className="mt-1.5 text-xs text-text-muted">
          At most three
        </p>
      )}
    </fieldset>
  );
}

// An outcome's status and reason in words, the command line's (`loom knowledge source
// search`); a word a later server sends is shown as sent.
const STATUS_WORDS = new Map([
  ["cut_off", "cut off"],
  ["rate_limited", "rate limited"],
  ["not_found", "not found"],
]);
const REASON_WORDS = new Map([
  ["skipped kind", "not a connected source with its own search"],
  ["skipped owner", "another person's connected source"],
  ["skipped inactive", "not active"],
  ["skipped limit", "over the number of sources one search asks"],
  ["cut_off hits", "the hit budget was spent before it"],
  ["cut_off time", "the search ran out of time"],
]);
// Why no source was searched.
const UNSEARCHED_WORDS = new Map([
  ["not_served", "This deployment or this token serves no live search."],
  ["not_declared", "This search declared no session protection."],
]);

/** What happened to one source, as the server counted it; `not_found` says nothing else. */
function outcomeText(o: LiveSourceOutcome): string {
  const status = STATUS_WORDS.get(o.status) ?? o.status;
  if (o.status === "not_found") return status;
  const why = REASON_WORDS.get(`${o.status} ${o.reason}`) ?? o.reason;
  return `${status}, ${o.hits} hit${o.hits === 1 ? "" : "s"}${why ? ` (${why})` : ""}`;
}

/** What the picked sources answered, under the passages: each hit with its source and a
 *  link to it there, then one line per source. A hit is no Library document and opens
 *  none. `live` is null for an answer with no live section, which is said and never
 *  shown as a search with no hit. */
export function LiveSourceResults({
  live,
  placeLabel,
}: {
  live: KnowledgeLive | null;
  placeLabel?: (namespace: string) => string;
}) {
  const named = (s: LiveSourceRef) => `${s.name} in ${placeLabel ? placeLabel(s.namespace) : s.namespace}`;
  return (
    <section aria-label="Live sources" className="space-y-2">
      <SectionHeading level={2} label="Live sources" />
      {live === null ? (
        <p className="text-xs text-text-muted">This server does not search live sources by name.</p>
      ) : (
        <>
          {live.results.length > 0 && (
            <ul className="space-y-2" aria-label="Live source hits">
              {live.results.map((h) => {
                // Only a link that passed the check becomes an `href`.
                const link = displayLink(h.url);
                const name = h.title || h.url;
                return (
                  <li key={`${h.source.namespace}\n${h.source.name}\n${h.id}`}>
                    <ListRow>
                      <div className="flex flex-wrap items-center gap-2 text-sm">
                        <span className="font-medium break-all">{name}</span>
                        <span className="text-text-muted">{named(h.source)}</span>
                      </div>
                      {h.content && (
                        <p className="mt-1 line-clamp-2 text-sm text-text-muted">
                          {h.content.replace(/\s+/g, " ").trim()}
                        </p>
                      )}
                      {link && (
                        <div className="mt-1 text-xs text-text-muted">
                          <ExternalLink href={link} size="sm">
                            Source link<span className="sr-only">{`: ${name}`}</span>
                          </ExternalLink>
                        </div>
                      )}
                    </ListRow>
                  </li>
                );
              })}
            </ul>
          )}
          <ul className="space-y-0.5 text-xs text-text-muted" aria-label="Live source outcomes">
            {live.sources.map((o) => (
              <li key={`${o.namespace}\n${o.name}`}>{`${named(o)}: ${outcomeText(o)}`}</li>
            ))}
          </ul>
          {live.reason && <p className="text-xs text-text-muted">{UNSEARCHED_WORDS.get(live.reason) ?? live.reason}</p>}
        </>
      )}
    </section>
  );
}
