import { afterEach, describe, expect, it, vi } from "vitest";

// The server keeps a setting a register call omits and reads an explicit null as "return
// to the default", so the client sends the proposal policy and the coverage sweep only
// when the caller set them, null included.
const post = vi.hoisted(() => vi.fn(async () => ({ registered: true, namespace: "team", updated_at: "" })));
vi.mock("../api", async (importOriginal) => ({ ...(await importOriginal<typeof import("../api")>()), post }));
import { registerNamespace } from "./admin";

const id = { org: "acme", namespace: "team" };
const sent = () => {
  expect(post).toHaveBeenCalledTimes(1);
  const [path, body] = post.mock.calls[0] as unknown as [string, Record<string, unknown>];
  expect(path).toBe("/v1/namespace.register");
  return body;
};

afterEach(() => vi.clearAllMocks());

describe("registerNamespace", () => {
  it("sends coverage_sweep null when set and omits it when not", async () => {
    await registerNamespace(id, { owner_email: "owner@example.com", coverage_sweep: null });
    const body = sent();
    expect("coverage_sweep" in body).toBe(true);
    expect(body["coverage_sweep"]).toBeNull();
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com" });
    expect("coverage_sweep" in sent()).toBe(false);
  });

  it("sends tags when set, the empty list included, and omits them when not", async () => {
    // Omitted tags keep the stored ones: a create dialog that names none clears none.
    await registerNamespace(id, { owner_email: "owner@example.com", tags: [] });
    expect(sent()["tags"]).toEqual([]);
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com" });
    expect("tags" in sent()).toBe(false);
  });

  it("sends the proposal policy when set and omits it when not", async () => {
    const policy = { mode: "auto", min_passes: 3, max_fails: 1, reject_after_fails: 4 } as const;
    await registerNamespace(id, { owner_email: "owner@example.com", proposal_policy: policy });
    expect(sent()["proposal_policy"]).toEqual(policy);
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com" });
    expect("proposal_policy" in sent()).toBe(false);
  });

  it("sends the curator mode when set and omits it when not", async () => {
    await registerNamespace(id, { owner_email: "owner@example.com", curator_mode: "off" });
    expect(sent()["curator_mode"]).toBe("off");
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com" });
    expect("curator_mode" in sent()).toBe(false);
  });

  // Fails when a save that names no review rule sends one: the row the dialog read may be
  // older than the stored rule, and would replace it.
  it("sends the review policy when set and omits it when not", async () => {
    await registerNamespace(id, { owner_email: "owner@example.com", review_policy: "off" });
    expect(sent()["review_policy"]).toBe("off");
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com" });
    expect("review_policy" in sent()).toBe(false);
  });

  // Fails when turning the reminder off sends no field (which keeps the inbox), or when an
  // unrelated save sends one and clears it.
  it("sends the reminder inbox when set, the empty name included, and omits it when not", async () => {
    await registerNamespace(id, { owner_email: "owner@example.com", reminder_inbox: "ops" });
    expect(sent()["reminder_inbox"]).toBe("ops");
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com", reminder_inbox: "" });
    expect(sent()["reminder_inbox"]).toBe("");
    post.mockClear();

    await registerNamespace(id, { owner_email: "owner@example.com" });
    expect("reminder_inbox" in sent()).toBe(false);
  });
});
