import { vi } from "vitest";
import type { CodeRepoSummary } from "../api";

/** One indexed branch the caller reads, as `code.repos` lists it. */
export const codeRepoFixture: CodeRepoSummary = {
  org: "dev",
  namespace: "code-app",
  repo: "acme/app",
  branch: "main",
  git_head: "abc123def456",
  clone_head: "abc123def456",
  fast_tier_lag: 0,
  scip_lag: 0,
  scip_py_lag: 0,
  indexed_at: new Date().toISOString(),
  last_refresh_at: "",
  counts: { code_files: 10, code_symbols: 20 },
  join_policy: "open",
  my_status: "member",
  my_role: "viewer",
  source: "config",
};

/** The keys `code.repos` sends on every row whatever `fields` names: the server's
 *  `CODE_REPOS_ALWAYS` (`server/code/app/repos.py`), held equal by a unit test. */
export const CODE_REPOS_ALWAYS = ["namespace", "tier_health", "groups", "default_branch", "documents", "pr_decisions"];

/** The rows as a projecting server sends them: under a non-empty `fields` each row keeps
 *  the named keys and the always keys it holds, so a page that reads a key its list does
 *  not name loses it here as it does in production. Without `fields` the rows go out whole. */
function projected(rows: CodeRepoSummary[], sent: BodyInit | null | undefined): object[] {
  const body: unknown = typeof sent === "string" ? JSON.parse(sent) : null;
  const fields: unknown = typeof body === "object" && body !== null && "fields" in body ? body.fields : null;
  if (!Array.isArray(fields) || fields.length === 0) return rows;
  const keep = new Set<unknown>([...fields, ...CODE_REPOS_ALWAYS]);
  return rows.map((row) => Object.fromEntries(Object.entries(row).filter(([key]) => keep.has(key))));
}

/** Answers the Repositories page's reads: `code.repos` with what `repos` returns at the
 *  time of the call, projected as the server projects it (null answers 503), a healthy
 *  server, each path in `answers` with its body, and empty lists for the rest. */
export function stubCodeFetch(repos: () => CodeRepoSummary[] | null, answers: Record<string, unknown> = {}) {
  vi.stubGlobal(
    "fetch",
    vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = typeof input === "string" ? input : input instanceof URL ? input.toString() : input.url;
      const path = url.replace(/^https?:\/\/[^/]+/, "").split("?")[0];
      const json = (body: unknown, status = 200) =>
        new Response(JSON.stringify(body), { status, headers: { "Content-Type": "application/json" } });
      if (path === "/v1/code.repos") {
        const rows = repos();
        return rows ? json({ repos: projected(rows, init?.body) }) : json({ detail: "down" }, 503);
      }
      if (path === "/v1/health") return json({ status: "ok", problems: [] });
      if (path in answers) return json(answers[path]);
      return json({ repos: [], rows: [], entries: [], sources: [], namespaces: [], groups: [] });
    }),
  );
}
