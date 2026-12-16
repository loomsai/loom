import { afterEach, describe, expect, it, vi } from "vitest";
import { listCorrections } from "./corrections";

// The server serves a field it does not know and names it in `ignored_args`, so a misspelt
// filter would read as an answer: each body is compared whole.

const SCOPE = { org: "acme", namespace: "team" };
const REPORT = "0123456789abcdef0123456789abcdef";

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

describe("the correction clients", () => {
  // Fails when the report is sent under another name than `report_id`, when it replaces a
  // preset's filters or the cursor, or when a list of every correction names a report.
  it("lists by report with the filters asked for", async () => {
    expect(
      await sent(async () => {
        await listCorrections(SCOPE, { ask: { report_id: REPORT }, limit: 20 });
        await listCorrections(SCOPE, {
          ask: { states: ["closed", "cancelled"], report_id: REPORT },
          limit: 50,
          cursor: "page-2",
        });
        await listCorrections(SCOPE, { ask: {}, limit: 50 });
      }),
    ).toEqual([
      ["knowledge.corrections.list", { ...SCOPE, report_id: REPORT, limit: 20 }],
      [
        "knowledge.corrections.list",
        { ...SCOPE, states: ["closed", "cancelled"], report_id: REPORT, limit: 50, cursor: "page-2" },
      ],
      ["knowledge.corrections.list", { ...SCOPE, limit: 50 }],
    ]);
  });
});
