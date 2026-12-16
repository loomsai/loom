import { afterEach, describe, expect, it, vi } from "vitest";
import { needsYou, runsBadgeLabel, runsNeedingYou } from "./runsNeedYou";

function answer(body: object) {
  const fetch = vi.fn(
    async () => new Response(JSON.stringify(body), { status: 200, headers: { "Content-Type": "application/json" } }),
  );
  vi.stubGlobal("fetch", fetch);
  return fetch;
}

afterEach(() => {
  vi.unstubAllGlobals();
});

describe("needsYou", () => {
  // Fails when a turn that only ended counts as a run that needs its person.
  it("counts stuck runs and every wait but a reply", () => {
    for (const reason of ["question", "task_blocked", "permission", "asked_in_session", "something_new"])
      expect(needsYou({ state: "waiting_on_person", reason })).toBe(true);
    expect(needsYou({ state: "waiting_on_person", reason: "turn_ended" })).toBe(false);
    expect(needsYou({ state: "stuck", reason: "idle" })).toBe(true);
    expect(needsYou({ state: "stuck", reason: "repeated_failure" })).toBe(true);
    for (const state of ["working", "unknown", "completed", "failed", "cancelled"] as const)
      expect(needsYou({ state, reason: "" })).toBe(false);
  });

  it("says how many runs need you", () => {
    expect(runsBadgeLabel(1)).toBe("1 run needs you");
    expect(runsBadgeLabel(2)).toBe("2 runs need you");
  });
});

describe("runsNeedingYou", () => {
  // Fails when the badge reads more than the viewer's own waiting and stuck runs.
  it("asks for the viewer's waiting and stuck runs in the fleet and counts those that need them", async () => {
    const fetch = answer({
      runs: [
        { state: "stuck", reason: "idle" },
        { state: "waiting_on_person", reason: "turn_ended" },
        { state: "waiting_on_person", reason: "permission" },
      ],
    });
    expect(await runsNeedingYou("acme", ["team", "factory"])).toBe(2);
    const [, init] = fetch.mock.calls[0] as unknown as [string, RequestInit];
    expect(JSON.parse(String(init.body))).toEqual({
      consumer: "loom-ui",
      org: "acme",
      namespace: "team",
      namespaces: ["team", "factory"],
      mine: true,
      states: ["waiting_on_person", "stuck"],
      limit: 500,
    });
  });

  // Fails when a server that ignored the filters has every run of the fleet counted.
  it("answers no count when the server did not filter", async () => {
    answer({ runs: [{ state: "stuck", reason: "idle" }], ignored_args: ["mine"] });
    expect(await runsNeedingYou("acme", ["team"])).toBeNull();
    answer({ runs: [], ignored_args: ["states"] });
    expect(await runsNeedingYou("acme", ["team"])).toBeNull();
  });
});
