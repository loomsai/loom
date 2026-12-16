import { afterEach, describe, expect, it, vi } from "vitest";

vi.mock("../../api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("../../api")>()),
  draftSkillFromMemories: vi.fn(),
}));
import { draftSkillFromMemories, type SkillDraftResponse } from "../../api";
import { chosen, draftSeed, leftOutSentence, type Candidate } from "./fromMemories";

// Which memories a start of a skill draft uses, what it says of the rest, and what the
// server's answer makes of the start.

const TEAM = { org: "acme", namespace: "team" };
const shared = (key: string, over: Partial<Candidate> = {}): Candidate => ({
  key,
  userId: "-",
  sensitivity: "",
  ...over,
});
const many = (n: number, from = 0) => Array.from({ length: n }, (_, i) => shared(`rule-${from + i}`));
const signal = () => new AbortController().signal;

const BUILT: SkillDraftResponse = {
  ok: false,
  refusals: [{ code: "frontmatter_name", path: "SKILL.md", line: 2, message: "SKILL.md:2 the name is missing" }],
  findings: [],
  name: "",
  description: "",
  content_sha256: "f".repeat(64),
  bytes: 60,
  file_count: 1,
  operations: [],
  draft: "---\nname:\ndescription:\n---\n\n## rule-0\n\nRun the migration first.\n",
  evidence: [{ kind: "memory", namespace: "team", id: "id-0" }],
};

describe("the memories a start uses", () => {
  // Fails if a row is counted under a later rule than the first that applies (a user's row
  // labelled high is the user's), or if 51 are kept.
  it("leaves out a user's memory, a memory labelled high and the 51st, in that order", () => {
    const rows = [
      shared("mine", { userId: "u1", sensitivity: "high" }),
      shared("secret", { sensitivity: "high" }),
      ...many(51),
    ];
    const { kept, leftOut } = chosen(rows);
    expect(kept.map((c) => c.key)).toEqual(many(50).map((c) => c.key));
    expect(leftOut).toEqual({ user: 1, high: 1, shared: 0, past: 1 });
  });

  it("counts the pinned rows the list did not return as past the 50", () => {
    expect(chosen(many(50), 12).leftOut).toEqual({ user: 0, high: 0, shared: 0, past: 12 });
    expect(chosen(many(60), 12).leftOut.past).toBe(22);
  });

  // Fails if a key two writers hold is named twice (the server refuses such a request), or
  // if the second row of the key is counted nowhere.
  it("uses a key once", () => {
    const { kept, leftOut } = chosen([shared("deploy"), shared("deploy"), shared("rollback")]);
    expect(kept.map((c) => c.key)).toEqual(["deploy", "rollback"]);
    expect(leftOut).toEqual({ user: 0, high: 0, shared: 1, past: 0 });
  });

  it("says nothing when nothing was left out, and one sentence with only the counts above zero otherwise", () => {
    expect(leftOutSentence({ user: 0, high: 0, shared: 0, past: 0 })).toBe("");
    expect(leftOutSentence({ user: 2, high: 0, shared: 0, past: 1 })).toBe(
      "3 memories were left out: 2 are filed under a user, 1 is past the 50 a draft may cite.",
    );
    expect(leftOutSentence({ user: 0, high: 1, shared: 0, past: 0 })).toBe(
      "1 memory was left out: 1 is labelled high.",
    );
    expect(leftOutSentence({ user: 0, high: 0, shared: 1, past: 0 })).toBe(
      "1 memory was left out: 1 is under a key already used.",
    );
    expect(leftOutSentence({ user: 1, high: 3, shared: 2, past: 2 })).toBe(
      "8 memories were left out: 1 is filed under a user, 3 are labelled high, 2 are under a key already used, 2 are past the 50 a draft may cite.",
    );
  });
});

describe("the draft the server builds", () => {
  afterEach(() => vi.clearAllMocks());

  // Fails if the request names a memory that was left out or another namespace, or if the
  // seed's text or ids are not the answer's.
  it("asks for the kept memories and seeds the editor with the answer", async () => {
    vi.mocked(draftSkillFromMemories).mockResolvedValue(BUILT);
    const got = await draftSeed(
      TEAM,
      [shared("mine", { userId: "u1" }), shared("rule-0", { id: "id-0" })],
      0,
      signal(),
    );
    expect(vi.mocked(draftSkillFromMemories).mock.calls[0].slice(0, 2)).toEqual([
      TEAM,
      [{ namespace: "team", key: "rule-0" }],
    ]);
    expect(got).toEqual({
      seed: {
        text: BUILT.draft,
        entries: [{ kind: "memory", namespace: "team", id: "id-0", memoryKey: "rule-0" }],
        leftOut: "1 memory was left out: 1 is filed under a user.",
      },
    });
  });

  // Fails if a start with nothing left asks the server for a draft of no memory.
  it("asks for nothing when every memory was left out", async () => {
    const got = await draftSeed(TEAM, [shared("mine", { userId: "u1" })], 0, signal());
    expect(got).toEqual({
      stopped: "1 memory was left out: 1 is filed under a user. Nothing is left to start from.",
      failed: false,
    });
    expect(vi.mocked(draftSkillFromMemories)).not.toHaveBeenCalled();
  });

  // Fails if the check of an empty folder, which a server without the field answers, is
  // taken for a draft.
  it("says a server one release behind does not render drafts", async () => {
    vi.mocked(draftSkillFromMemories).mockResolvedValue({
      ...BUILT,
      draft: "",
      evidence: [],
      ignored_args: ["from_memories"],
    });
    expect(await draftSeed(TEAM, many(1), 0, signal())).toEqual({
      stopped: "This server does not render drafts yet, so no draft was started.",
      failed: true,
    });
  });

  it("starts no draft when the server refuses a memory, and says which", async () => {
    vi.mocked(draftSkillFromMemories).mockResolvedValue({
      ...BUILT,
      draft: "",
      evidence: [],
      refusals: [
        { code: "memory_not_found", path: "", line: 0, message: "no memory team/rule-0 that this token reads" },
      ],
    });
    expect(await draftSeed(TEAM, many(1), 0, signal())).toEqual({
      stopped: "No draft was started: no memory team/rule-0 that this token reads.",
      failed: true,
    });
  });

  // Fails if the text of another writer's newer row of the key is opened as the draft of
  // the row the start named.
  it("starts no draft when the server copied another row of the key", async () => {
    vi.mocked(draftSkillFromMemories).mockResolvedValue(BUILT);
    const got = await draftSeed(TEAM, [shared("rule-0", { id: "id-other" })], 0, signal());
    expect(got).toEqual({
      stopped: "rule-0 is held by more than one writer and the draft would copy another row, so no draft was started.",
      failed: true,
    });
  });

  it("says why the request failed", async () => {
    vi.mocked(draftSkillFromMemories).mockRejectedValue(new Error("boom"));
    const got = await draftSeed(TEAM, many(1), 0, signal());
    expect(got).toMatchObject({ failed: true });
    expect("stopped" in got && got.stopped).toMatch(/^The draft could not be built, so no draft was started\. /);
  });
});
