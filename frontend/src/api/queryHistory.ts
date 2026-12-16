import { post, type Identity, type RequestOpts } from "../api";

type Scope = Pick<Identity, "org" | "namespace">;
export interface QueryHistorySource {
  name: string;
  source_id: string;
  kind: "clickhouse_queries";
  host: string;
  port: number;
  secure: boolean;
  user: string;
  databases: string[];
  cluster: string;
  /** False for a source registered for schema checks only. A server that does not
   *  know the two forms leaves it out: every source it stores is a drafting source. */
  query_log?: boolean;
  created_at: string;
}
export type QueryHistoryRegistration = Omit<QueryHistorySource, "source_id" | "kind" | "created_at" | "query_log"> & {
  password: string;
  /** Whether the source's query log is read to draft definitions. */
  query_log: boolean;
};
export interface QueryHistorySources {
  enabled: boolean;
  sources: QueryHistorySource[];
}
export function listQueryHistory(id: Scope, opts: RequestOpts = {}): Promise<QueryHistorySources> {
  return post("/v1/knowledge.query_history.list", { ...id, limit: 1000 }, opts.signal);
}
export function addQueryHistory(
  id: Scope,
  source: QueryHistoryRegistration,
): Promise<QueryHistorySource & { ignored_args?: string[] }> {
  return post("/v1/knowledge.query_history.add", { ...id, ...source });
}
export function removeQueryHistory(id: Scope, name: string): Promise<{ removed: boolean }> {
  return post("/v1/knowledge.query_history.remove", { ...id, name });
}
