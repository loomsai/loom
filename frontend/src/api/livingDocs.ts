/** The calls of the living-documents views: the confirm, a document's automatic-anchor
 *  switch, its anchors, its stale history, the documents built from it and the repositories
 *  its namespace describes. Not re-exported by `api.ts`, so they load with the views that
 *  make them. */
import { post } from "../api";
import type { Identity, RequestOpts } from "../api";
import {
  type ConfirmAnswer,
  type ConfirmIn,
  type DerivedIntoOut,
  type DocumentAnchors,
  guardOf,
  type MarkOut,
  type MetadataAnswer,
  type RepoAnchorTotals,
  type RevisionGuard,
} from "./knowledge";

/** The bounds of a confirm as `knowledge.update_metadata` takes it: its note's length, and
 *  how many sections one call confirms. */
export const CONFIRM_NOTE_MAX = 500;
export const CONFIRM_MAX = 50;

/** POST /v1/knowledge.update_metadata with `confirm`: close the marks `confirm` names, with
 *  the person's note, over the guard's revision: a section at the commit read, a built-from
 *  page's source at the revision read, or a mark whose sources are no longer available. All
 *  or nothing: a section's code or a source that changed again since it was read is a
 *  conflict, and nothing is written. */
export async function confirmSections(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  body: { confirm: ConfirmIn[]; note: string } & RevisionGuard,
): Promise<ConfirmAnswer> {
  return post("/v1/knowledge.update_metadata", {
    org: id.org,
    namespace: id.namespace,
    source_uri: sourceUri,
    confirm: body.confirm,
    note: body.note,
    client_channel: "dashboard",
    ...guardOf(body),
  });
}

/** POST /v1/knowledge.update_metadata with `auto_anchors`: turn the names the document writes
 *  as code into anchors, or stop, over the guard's revision. */
export async function setAutoAnchors(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  body: { auto_anchors: boolean } & RevisionGuard,
): Promise<MetadataAnswer> {
  return post("/v1/knowledge.update_metadata", {
    org: id.org,
    namespace: id.namespace,
    source_uri: sourceUri,
    auto_anchors: body.auto_anchors,
    client_channel: "dashboard",
    ...guardOf(body),
  });
}

/** POST /v1/knowledge.outline: the document's anchors, its warnings and its automatic-anchor
 *  switch. */
export async function documentAnchors(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
  opts: RequestOpts = {},
): Promise<DocumentAnchors> {
  return post("/v1/knowledge.outline", { org: id.org, namespace: id.namespace, source_uri: sourceUri }, opts.signal);
}

/** What `knowledge.inspect` answers of one document that its panels show. */
interface InspectedDocument {
  stale_history?: MarkOut[] | null;
  stale_history_more?: boolean;
  derived_into?: DerivedIntoOut[] | null;
  derived_into_more?: boolean;
}

// The document reads in flight, by document: the panels that open together share one.
const inspecting = new Map<string, Promise<InspectedDocument | undefined>>();

/** POST /v1/knowledge.inspect for one document: its answer, undefined when it is not
 *  listed. A read in flight for the document serves every caller, so no caller's signal
 *  ends it: a caller that stops waiting drops the answer. */
function inspectDocument(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
): Promise<InspectedDocument | undefined> {
  const key = JSON.stringify([id.org, id.namespace, sourceUri]);
  let read = inspecting.get(key);
  if (!read) {
    read = post<{ listed: InspectedDocument[] }>("/v1/knowledge.inspect", {
      org: id.org,
      namespace: id.namespace,
      source_uri: sourceUri,
    })
      .then((r) => r.listed[0])
      .finally(() => inspecting.delete(key));
    inspecting.set(key, read);
  }
  return read;
}

/** Every episode of a document's marks, newest first (`stale_history`); null when the
 *  server serves none. */
export async function staleHistory(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
): Promise<{ marks: MarkOut[]; more: boolean } | null> {
  const doc = await inspectDocument(id, sourceUri);
  return doc?.stale_history ? { marks: doc.stale_history, more: doc.stale_history_more ?? false } : null;
}

/** The live documents built from a document that the caller reads (`derived_into`; `more`
 *  when it lists only some); null when the server does not serve them. */
export async function documentDerivedInto(
  id: Pick<Identity, "org" | "namespace">,
  sourceUri: string,
): Promise<{ pages: DerivedIntoOut[]; more: boolean } | null> {
  const doc = await inspectDocument(id, sourceUri);
  return doc?.derived_into ? { pages: doc.derived_into, more: doc.derived_into_more ?? false } : null;
}

/** The repositories a namespace's documents describe, each with its check state and 30-day
 *  trend (`knowledge.inspect` with no sample); [] from a server that serves none. */
export async function repositoryChecks(
  id: Pick<Identity, "org" | "namespace">,
  opts: RequestOpts = {},
): Promise<RepoAnchorTotals[]> {
  const r = await post<{ repositories?: RepoAnchorTotals[] }>(
    "/v1/knowledge.inspect",
    { org: id.org, namespace: id.namespace, sample_limit: 0 },
    opts.signal,
  );
  return r.repositories ?? [];
}
