import { afterEach, describe, expect, it, vi } from "vitest";
import { listSchemaChecks } from "./schemaChecks";

const SCOPE = { org: "acme", namespace: "team" };

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("the schema check list client", () => {
  // Fails when the filter is sent under a name the server does not read, or as one value:
  // the server would ignore it and list every check.
  it("sends state as a list, empty for every state", async () => {
    const fetchMock = vi.fn(async (_url: string, _init?: RequestInit) => Response.json({}));
    vi.stubGlobal("fetch", fetchMock);
    await listSchemaChecks(SCOPE);
    await listSchemaChecks(SCOPE, { states: ["drift", "unable"] });
    expect(
      fetchMock.mock.calls.map(([url, init]) => {
        const { consumer: _every, ...body } = JSON.parse(String(init?.body));
        return [url.split("/v1/")[1], body];
      }),
    ).toEqual([
      ["knowledge.schema_checks.list", { ...SCOPE, state: [] }],
      ["knowledge.schema_checks.list", { ...SCOPE, state: ["drift", "unable"] }],
    ]);
  });
});
