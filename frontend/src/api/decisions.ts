// The decision plane's reads a question's panel makes: earlier decisions like it, and the
// decision an answer recorded. Mirrors DecisionRow, DecisionPrecedentsInput and
// DecisionChainOutput in server/memory/api/models_decision.py; imported by path, so it rides
// in the Tasks chunk.
import { post, type DecisionOrigin } from "../api";
import type { Caller } from "./tasks";

export interface DecisionRow {
  memory_key: string;
  namespace?: string;
  scenario: string;
  outcome: string;
  reasoning: string;
  /** The rejected alternatives; absent from a server a release behind. */
  alternatives?: string[];
  decision_maker: string;
  /** When the decision was made: its valid_at (a meeting or chat decision's said time), else
   *  when it was recorded; a server a release behind serves the recorded time. */
  made_at: string;
  /** Where the decision came from; absent from a server a release behind. */
  origin?: DecisionOrigin;
  run_id?: string;
  /** Cosine similarity to the query, on a precedent. */
  similarity?: number;
  answered_via?: string;
  addressed_to?: string;
  /** The record version the row reads; absent from a server a release behind. */
  record_id?: string;
}

export type Precedent = DecisionRow & { similarity: number };

/** The decisions most like `query` in `namespaces` (each one the caller reads), the most
 *  similar first. A server a release behind searches `id.namespace` alone and names
 *  `namespaces` in `ignoredArgs`. */
export async function listPrecedents(
  id: Caller,
  q: { query: string; namespaces: readonly string[]; category: string; topK: number },
): Promise<{ precedents: Precedent[]; ignoredArgs: string[] }> {
  const others = q.namespaces.filter((ns) => ns !== id.namespace);
  const out = await post<{ precedents?: Precedent[]; ignored_args?: string[] }>("/v1/decision.precedents", {
    org: id.org,
    namespace: id.namespace,
    query: q.query,
    category: q.category,
    top_k: q.topK,
    // Sent only when it names another namespace: a server a release behind names it ignored.
    ...(others.length > 0 ? { namespaces: others } : {}),
  });
  return { precedents: out.precedents ?? [], ignoredArgs: out.ignored_args ?? [] };
}

/** The decision recorded under `memoryKey`, as it reads now; null when there is none, or
 *  the caller may not read it. */
export async function readDecision(id: Caller, memoryKey: string): Promise<DecisionRow | null> {
  const out = await post<{ seed_decision?: DecisionRow | null }>("/v1/decision.chain", {
    org: id.org,
    namespace: id.namespace,
    memory_key: memoryKey,
    direction: "upstream",
    max_hops: 1,
  });
  return out.seed_decision ?? null;
}
