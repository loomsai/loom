import { afterEach, describe, expect, it, vi } from "vitest";
import { listAuditLog } from "./auditLog";

// The server serves a field it does not know and names it in `ignored_args`, so a filter
// sent under another name would read as an answer: each body is compared whole.

const SCOPE = { org: "acme", namespace: "team" };

/** The body of each `audit.list` call made while `calls` runs, in order, without the
 *  `consumer` every dashboard call names. */
async function sent(calls: () => Promise<unknown>): Promise<Record<string, unknown>[]> {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({ rows: [] }));
  vi.stubGlobal("fetch", fetchMock);
  await calls();
  return fetchMock.mock.calls.map(([, init]) => {
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    return body;
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("listAuditLog", () => {
  // Fails when the wrapper drops the actor list, renames it, or sends an empty one, which
  // the op refuses.
  it("sends actor when given and leaves it out when unset or empty", async () => {
    expect(
      await sent(async () => {
        await listAuditLog(SCOPE, { actor: ["alice", "human:alice"], limit: 100 });
        await listAuditLog(SCOPE, { limit: 100 });
        await listAuditLog(SCOPE, { actor: [], limit: 100 });
      }),
    ).toEqual([
      { ...SCOPE, limit: 100, actor: ["alice", "human:alice"] },
      { ...SCOPE, limit: 100 },
      { ...SCOPE, limit: 100 },
    ]);
  });

  // Fails when the answer's `ignored_args` is dropped: a page could not say that a server
  // a release behind did not apply a filter.
  it("hands back the inputs the server ignored", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => Response.json({ rows: [], next_cursor: null, ignored_args: ["actor"] })),
    );
    const page = await listAuditLog(SCOPE, { actor: ["alice"] });
    expect(page.ignored_args).toEqual(["actor"]);
  });
});
