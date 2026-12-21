// Upstream notes: the Review queue's Upstream changes tab, the memory drawer's Upstream
// changes section and the counts of what rests on a memory. The types mirror
// `server/memory/api/models_upstream.py`, `models_graph.py` (memory.link) and
// `server/identity/api/models_worklist.py`. Kept out of `api.ts`: the tab, the drawer and
// the counts of `lib/upstream.ts` import it by path, and the sidebar's probe reads
// `api/upstreamProbe.ts` instead.
import { post } from "../api";
import type { RequestOpts } from "../api";
import type { SetAsideReason } from "./kinds";

type Scope = { org: string; namespace: string };

export type UpstreamRelation = "depends_on" | "derived_from";
/** What happened to an upstream; a kind a newer server sends is any other string. */
export type UpstreamChangeKind =
  | "revised"
  | "superseded"
  | "retired"
  | "expired"
  | "refuted"
  | "set_aside"
  | (string & {});

/** One row, addressed by its key, id and whole writer identity. */
export interface RowRef {
  key: string;
  memory_id: string;
  agent: string;
  user_id: string;
  session_id: string;
}

/** The `memory.link` arguments that re-affirm one edge of a row. */
export interface KeepCallArguments {
  namespace: string;
  from_key: string;
  to_key: string;
  relation: UpstreamRelation;
  reaffirm: true;
  /** The key the edge moves to: the row that replaced the upstream at another key. */
  successor_key?: string | null;
}

export interface KeepCall {
  op: "memory.link";
  arguments: KeepCallArguments;
}

/** What made an upstream refuted or set aside; a kind a newer server sends is any other
 *  string. */
export interface UpstreamCause {
  kind: "experiment" | "writer" | "set_aside" | (string & {});
  /** The experiment whose evidence refuted it; "" otherwise. */
  experiment_key?: string;
  /** Why it was set aside. */
  reason?: SetAsideReason | null;
  /** The note it was set aside with; "" for none. */
  note?: string;
}

/** One changed upstream row on one edge of the row a read served. */
export interface UpstreamChange extends RowRef {
  relation: UpstreamRelation;
  change: UpstreamChangeKind;
  changed_at: string;
  /** Who made the change; null for a retirement and an expiry, which name no writer. */
  changed_by?: string | null;
  /** Under refuted and set_aside, what refuted the upstream or why it was set aside. */
  cause?: UpstreamCause;
  /** The live row that replaced a superseded or retired upstream; null when none is live
   *  or readable. */
  successor?: RowRef | null;
  /** When the served row last stood behind its upstream. */
  since: string;
  /** The upstream version the row stood behind, as `memory.history` lists it, and its
   *  write time and writer: for a history read, never to print. */
  version_then?: string | null;
  version_then_at?: string | null;
  version_then_by?: string | null;
  version_now?: string | null;
  /** Other writers' live rows at the served row's key whose note the same settle clears. */
  also_settles_other_writers: number;
  /** The call that keeps the row resting on its upstream: on the newest change of each
   *  edge, null on its other changes. */
  keep_call?: KeepCall | null;
}

/** An upstream change a write cleared, with every row it cleared it on. */
export interface SettledNote {
  upstream_key: string;
  relation: UpstreamRelation;
  change: UpstreamChangeKind;
  changed_at: string;
  rows: { memory_id: string; agent: string; user_id: string; session_id: string }[];
}

/** What `memory.link` answers, the fields the dashboard reads. */
export interface LinkResult {
  linked: boolean;
  from_key: string;
  to_key: string;
  relation: string;
  /** Absent from a server a release behind. */
  notes_settled?: SettledNote[];
  upstream_not_live?: { key: string; successor_key?: string | null }[];
  upstream_unknown?: boolean;
  /** The key a re-point moved the edge to. */
  repointed_to?: string | null;
  /** Why a re-point kept the edge to the old key, re-affirmed. */
  kept_old_edge?: { reason: "live_rows_remain" | "other_successors"; other_successors: string[] } | null;
  /** The fields a server a release behind did not know. */
  ignored_args?: string[];
}

/** One `upstream_changed` worklist entry: a row resting on a changed upstream by one edge. */
export interface UpstreamEntry {
  kind: string;
  /** The resting row: its key, id (`ref`) and writer identity. */
  target_key: string;
  ref: string;
  agent: string;
  user_id: string;
  session_id: string;
  upstream: UpstreamChange;
  /** How many rows at the upstream key changed on this edge. */
  upstream_changed_rows: number;
  /** How many entries the upstream's change raises for the caller, a floor when capped. */
  upstream_dependents_flagged: number;
  /** The resting row's kind, when it is one of the four; absent otherwise. */
  dependent_kind?: string;
  /** The resting row's own state, refuted or set aside; absent otherwise. */
  dependent_state?: string;
}

/** One read of the tab's list. */
export interface UpstreamList {
  entries: UpstreamEntry[];
  /** The notes, a floor when `capped`. */
  total: number;
  /** The changed upstream keys with an open note, a floor when `capped`. */
  groups: number;
  capped: boolean;
  /** A server a release behind does not know the kind. */
  unknownKind: boolean;
  /** The kind was not read: why (`unavailable`, `role`). */
  failed: string | null;
}

const KIND = "upstream_changed";

interface WorklistAnswer {
  kinds?: { kind: string; total: number; capped?: boolean; groups_total?: number | null }[];
  entries?: UpstreamEntry[];
  not_listed?: { kind: string; cause: string }[];
  unknown_kinds?: string[];
}

/** POST /v1/namespace.worklist for the upstream changes: 100 entries spread across the
 *  changed upstreams, or one upstream's when `upstreamKey` is set. */
export async function listUpstreamChanges(
  scope: Scope,
  opts: RequestOpts & { upstreamKey?: string | null } = {},
): Promise<UpstreamList> {
  const r = await post<WorklistAnswer>(
    "/v1/namespace.worklist",
    {
      org: scope.org,
      namespace: scope.namespace,
      kinds: [KIND],
      limit: 100,
      ...(opts.upstreamKey ? { upstream_key: opts.upstreamKey } : {}),
    },
    opts.signal,
  );
  const kind = r.kinds?.find((k) => k.kind === KIND);
  const notListed = r.not_listed?.find((k) => k.kind === KIND);
  return {
    entries: (r.entries ?? []).filter((e) => e.kind === KIND && e.upstream),
    total: kind?.total ?? 0,
    groups: kind?.groups_total ?? 0,
    capped: kind?.capped === true,
    unknownKind: (r.unknown_kinds ?? []).includes(KIND),
    failed: notListed?.cause ?? null,
  };
}

/** POST /v1/memory.link: a re-affirm (`reaffirm`, with `successor_key` for a re-point), a
 *  removal (`tombstone`) or a new `depends_on` edge, in `args.namespace`. */
export async function linkEdge(
  org: string,
  args:
    | KeepCallArguments
    | { namespace: string; from_key: string; to_key: string; relation: string; tombstone?: boolean },
): Promise<LinkResult> {
  return post<LinkResult>("/v1/memory.link", { org, ...args });
}

/** How many memories rest on `memoryKey` through a watched edge (`dependents_total` of
 *  memory.backlinks, which reads one link of each list besides it). */
export async function countDependents(scope: Scope, memoryKey: string, opts: RequestOpts = {}): Promise<number> {
  const r = await post<{ dependents_total?: number }>(
    "/v1/memory.backlinks",
    { org: scope.org, namespace: scope.namespace, agent: "-", memory_key: memoryKey, limit: 1 },
    opts.signal,
  );
  return r.dependents_total ?? 0;
}
