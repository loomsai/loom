import { afterEach, describe, expect, it, vi } from "vitest";
import { namespaceFindingsHistory, namespaceWorklist } from "./assistant";

// A field sent without a choice replaces the op's default, and a server serves a field it
// does not know by naming it in `ignored_args`: each body is compared whole.

const SCOPE = { org: "acme", namespace: "team" };

/** The op and body of each call made while `calls` runs, in order, without the `consumer`
 *  every dashboard call names. */
async function sent(calls: () => Promise<unknown>): Promise<Array<[string, Record<string, unknown>]>> {
  const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
  vi.stubGlobal("fetch", fetchMock);
  await calls();
  return fetchMock.mock.calls.map(([url, init]) => {
    const { consumer: _every, ...body } = JSON.parse(String(init?.body));
    return [url.split("/v1/")[1], body];
  });
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the assistant's clients", () => {
  // Fails when the card's first read names a limit or kinds, which replaces the op's
  // defaults, or when listing a kind in full sends neither.
  it("the worklist posts its scope alone, and a limit and kinds only when given", async () => {
    expect(
      await sent(async () => {
        await namespaceWorklist(SCOPE);
        await namespaceWorklist(SCOPE, { kinds: ["conflict"], limit: 100 });
        await namespaceWorklist(SCOPE, { kinds: [] });
      }),
    ).toEqual([
      ["namespace.worklist", { ...SCOPE }],
      ["namespace.worklist", { ...SCOPE, limit: 100, kinds: ["conflict"] }],
      ["namespace.worklist", { ...SCOPE, kinds: [] }],
    ]);
  });

  // Fails when a read with no window chosen names one, or a chosen window is not sent.
  it("the findings history posts days only when given", async () => {
    expect(
      await sent(async () => {
        await namespaceFindingsHistory(SCOPE);
        await namespaceFindingsHistory(SCOPE, { days: 90 });
      }),
    ).toEqual([
      ["namespace.findings_history", { ...SCOPE }],
      ["namespace.findings_history", { ...SCOPE, days: 90 }],
    ]);
  });
});
