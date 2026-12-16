import { afterEach, describe, expect, it, vi } from "vitest";
import { assignStewardship, getStewardship, listStewardship, reportCorrection, reviewStewardship } from "./stewardship";

// The server serves a field it does not know and names it in `ignored_args`, so a misspelt
// filter or address would read as an answer: each body is compared whole.

const SCOPE = { org: "acme", namespace: "team" };
const MEMORY = { kind: "memory", key: "refund-window", agent: "support" } as const;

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

describe("the stewardship clients", () => {
  // Fails when a filter is sent under a name the server does not read, so it lists every
  // item, or when the list names `fields`: a server one release behind answers 422 for a
  // field name it does not know.
  it("lists with its filters and names no fields", async () => {
    expect(
      await sent(async () => {
        await listStewardship(SCOPE, { mine: true, problemsOnly: false, limit: 500 });
        await listStewardship(SCOPE, { mine: false, problemsOnly: true, states: ["overdue", "due"], limit: 500 });
      }),
    ).toEqual([
      ["stewardship.list", { ...SCOPE, limit: 500, mine: true, problems_only: false, state: [] }],
      ["stewardship.list", { ...SCOPE, limit: 500, mine: false, problems_only: true, state: ["overdue", "due"] }],
    ]);
  });

  // Fails when a review addresses another row, names its result or its hash under a field
  // the server does not read, or sends anything a reviewer did not choose.
  it("reviews a memory with the result and the hash it is handed", async () => {
    const sha = "a".repeat(64);
    expect(await sent(() => reviewStewardship(SCOPE, MEMORY, "needs_evidence", sha))).toEqual([
      [
        "stewardship.review",
        {
          ...SCOPE,
          target_kind: "memory",
          target_key: "refund-window",
          agent: "support",
          result: "needs_evidence",
          if_match_sha256: sha,
        },
      ],
    ]);
  });

  // Fails when a memory is addressed without its agent, or the namespace with a key.
  it("reads a memory by its key and agent, and the namespace by its kind alone", async () => {
    expect(
      await sent(async () => {
        await getStewardship(SCOPE, MEMORY);
        await getStewardship(SCOPE, { kind: "namespace" });
      }),
    ).toEqual([
      ["stewardship.get", { ...SCOPE, target_kind: "memory", target_key: "refund-window", agent: "support" }],
      ["stewardship.get", { ...SCOPE, target_kind: "namespace" }],
    ]);
  });

  // Fails when a document is addressed under another field than the key, or with an agent:
  // the server keeps a document's rows under no agent.
  it("addresses a document by its source_uri alone", async () => {
    const document = { kind: "document", uri: "handbook/refunds.md" } as const;
    const address = { ...SCOPE, target_kind: "document", target_key: "handbook/refunds.md" };
    const sha = "b".repeat(64);
    expect(
      await sent(async () => {
        await getStewardship(SCOPE, document);
        await assignStewardship(SCOPE, document, { review_every_days: 90 });
        await reviewStewardship(SCOPE, document, "confirmed", sha);
      }),
    ).toEqual([
      ["stewardship.get", address],
      ["stewardship.assign", { ...address, review_every_days: 90 }],
      ["stewardship.review", { ...address, result: "confirmed", if_match_sha256: sha }],
    ]);
  });

  // Fails when a report names the write it read under a field the server does not read, so
  // the server stamps whatever is there at submit; when a memory's version is sent as a
  // number, which rounds it; when a memory's report reads another row than the shared one;
  // or when a document's carries a hash or no doc_id.
  it("files a correction report on the write that was read", async () => {
    const sha = "a".repeat(64);
    const problem = "The window is 14 days.";
    expect(
      await sent(async () => {
        await reportCorrection(SCOPE, MEMORY, { kind: "memory", version: "1765000000000000123", sha256: sha }, problem);
        await reportCorrection(
          SCOPE,
          { kind: "document", uri: "handbook/refunds.md" },
          { kind: "document", docId: "d-read", revision: 3 },
          problem,
        );
      }),
    ).toEqual([
      [
        "knowledge.reports.submit",
        {
          ...SCOPE,
          agent: "support",
          user_id: "-",
          session_id: "-",
          kind: "incorrect",
          target_kind: "memory",
          target_key: "refund-window",
          target_version: "1765000000000000123",
          target_sha256: sha,
          problem,
        },
      ],
      [
        "knowledge.reports.submit",
        {
          ...SCOPE,
          kind: "incorrect",
          target_kind: "document",
          target_key: "handbook/refunds.md",
          target_doc_id: "d-read",
          target_version: 3,
          problem,
        },
      ],
    ]);
  });

  // Fails when an assignment sends a field the caller left out: the server would store it
  // over the one it holds, and refuses an interval for the namespace.
  it("assigns only the fields it is handed", async () => {
    expect(
      await sent(async () => {
        await assignStewardship(SCOPE, MEMORY, { steward: "ana@example.com", review_every_days: 90 });
        await assignStewardship(SCOPE, MEMORY, { review_every_days: 180 });
        await assignStewardship(SCOPE, { kind: "namespace" }, { steward: "lead@example.com" });
      }),
    ).toEqual([
      [
        "stewardship.assign",
        {
          ...SCOPE,
          target_kind: "memory",
          target_key: "refund-window",
          agent: "support",
          steward: "ana@example.com",
          review_every_days: 90,
        },
      ],
      [
        "stewardship.assign",
        { ...SCOPE, target_kind: "memory", target_key: "refund-window", agent: "support", review_every_days: 180 },
      ],
      ["stewardship.assign", { ...SCOPE, target_kind: "namespace", steward: "lead@example.com" }],
    ]);
  });
});
