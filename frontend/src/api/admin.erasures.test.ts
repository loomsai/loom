import { afterEach, describe, expect, it, vi } from "vitest";

// A replica a release behind does not read erasure.list's person_email: it names the field
// in ignored_args and answers every erasure the caller may see, so such an answer is never
// shown as the person's erasures.
const post = vi.hoisted(() => vi.fn(async (): Promise<unknown> => ({ rows: [] })));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { BY_EMAIL_NOT_READY, listErasures } from "./admin";

const ROW = { erasure_id: "e1", scope_type: "user_id", scope_value: "ben@acme.com" };

afterEach(() => vi.clearAllMocks());

describe("listErasures", () => {
  it("refuses a list by email the server did not filter", async () => {
    post.mockResolvedValueOnce({ rows: [ROW], ignored_args: ["person_email"] });
    await expect(listErasures({ org: "acme" }, { personEmail: "ana@acme.com" })).rejects.toThrow(BY_EMAIL_NOT_READY);
  });

  it("answers a list by email the server filtered", async () => {
    post.mockResolvedValueOnce({ rows: [ROW] });
    await expect(listErasures({ org: "acme" }, { personEmail: "ana@acme.com" })).resolves.toEqual({ rows: [ROW] });
    const [path, body] = post.mock.calls[0] as unknown as [string, Record<string, unknown>];
    expect(path).toBe("/v1/erasure.list");
    expect(body["person_email"]).toBe("ana@acme.com");
  });

  it("answers a plain list whatever ignored_args names", async () => {
    post.mockResolvedValueOnce({ rows: [ROW], ignored_args: ["person_email"] });
    await expect(listErasures({ org: "acme" })).resolves.toMatchObject({ rows: [ROW] });
  });
});
