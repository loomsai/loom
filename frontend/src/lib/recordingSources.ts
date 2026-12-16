import { useEffect, useState } from "react";
import { listKnowledgeSources } from "../api/knowledgeSources";

/** The recording sources of some places, by namespace, then by source name: whether the
 *  source's recording links are on, null from a server that does not say. A place whose
 *  list could not be read, or has not answered yet, is absent. */
export type RecordingSources = ReadonlyMap<string, ReadonlyMap<string, boolean | null>>;

const NONE: RecordingSources = new Map();

async function recordingSourcesOf(
  org: string,
  namespace: string,
  signal: AbortSignal,
): Promise<[string, ReadonlyMap<string, boolean | null>] | null> {
  try {
    const list = await listKnowledgeSources({ org, namespace }, { signal });
    const found = list.sources.filter((s) => s.kind === "recording");
    return [namespace, new Map(found.map((s) => [s.name, s.recording_links ?? null]))];
  } catch {
    return null; // its rows read as any other document's
  }
}

/** The recording sources of `namespaces` in `org`, one source list read per place, read
 *  again only when the set of places changes. */
export function useRecordingSources(org: string, namespaces: readonly string[]): RecordingSources {
  const key = [...new Set(namespaces)].sort().join("\n");
  const [read, setRead] = useState<{ key: string; sources: RecordingSources }>({ key: "", sources: NONE });
  useEffect(() => {
    if (!key) return;
    const ctl = new AbortController();
    Promise.all(key.split("\n").map((ns) => recordingSourcesOf(org, ns, ctl.signal))).then((places) => {
      if (!ctl.signal.aborted) setRead({ key: `${org}\n${key}`, sources: new Map(places.filter((p) => p !== null)) });
    });
    return () => ctl.abort();
  }, [org, key]);
  // An answer for other places never shows under these.
  return read.key === `${org}\n${key}` ? read.sources : NONE;
}
