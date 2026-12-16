import { describe, expect, it } from "vitest";
import type { CodeRepoSummary } from "../api";
import {
  branchState,
  buildCards,
  buildCodeFacet,
  buildRecordFacet,
  leavable,
  maintainsOutOfScope,
  primaryAction,
  retireAllMessage,
  retireAllSummary,
  retireAllTargets,
  retireMessage,
  verbForState,
  waiting,
} from "./repositoryCard";
import type { TrackerSource, TrackerSourceNamespace } from "./trackerSources";
import { must } from "../test/must";

// One card per repository, two facets. The join key between a tracker namespace and a
// repository card is the namespace's `repos[]`.

function branch(over: Partial<CodeRepoSummary> = {}): CodeRepoSummary {
  return {
    org: "dev",
    namespace: "code-clickhouse",
    repo: "ClickHouse/ClickHouse",
    branch: "master",
    git_head: "abc123def456",
    clone_head: "abc123def456",
    fast_tier_lag: 0,
    scip_lag: 0,
    scip_py_lag: 0,
    indexed_at: "2026-09-16 12:00:00",
    last_refresh_at: "",
    counts: { code_files: 31539, code_symbols: 400000 },
    join_policy: "open",
    my_status: "none",
    my_role: "",
    source: "config",
    ...over,
  };
}

function ns(over: Partial<TrackerSourceNamespace> = {}): TrackerSourceNamespace {
  return {
    namespace: "tracker-clickhouse",
    kind: "tracker",
    visibility: "private",
    repos: ["ClickHouse/ClickHouse"],
    classification: "standard",
    join_policy: "open",
    registered: true,
    member_role: "",
    pending_role: "",
    ...over,
  };
}

function source(over: Partial<TrackerSource> = {}): TrackerSource {
  return {
    name: "qa",
    origin: "config",
    host: "qa.example",
    port: 9440,
    database: "qa_intelligence",
    configured: true,
    contract: { ok: true, summary: "", checked_at: "2026-09-16T17:27:00Z", optional_present: [], features: {} },
    breaker: { state: "CLOSED", consecutive_failures: 0 },
    freshness: { issues: 22583, prs: 65334, last_refresh_at: "2026-09-16 17:24:59" },
    namespaces: [
      ns(),
      ns({ namespace: "tracker-example-private", classification: "restricted", join_policy: "approval" }),
    ],
    ...over,
  };
}

const TEN = Array.from({ length: 10 }, (_, i) =>
  branch({ namespace: `code-ch-${i}`, branch: i === 0 ? "master" : `25.${i}` }),
);

describe("verbForState: one verb per state, the same five words on both facets", () => {
  it("maps member → Open, open → Join, approval → Request access, pending → Withdraw request, closed/registering → nothing", () => {
    expect(verbForState("member")).toBe("Open");
    expect(verbForState("open")).toBe("Join");
    expect(verbForState("approval")).toBe("Request access");
    expect(verbForState("pending")).toBe("Withdraw request");
    expect(verbForState("closed")).toBeNull();
    expect(verbForState("registering")).toBeNull();
  });
});

describe("buildCards joins code.repos and tracker.source.list by repository", () => {
  it("one card for ClickHouse/ClickHouse with both facets; the private namespace joins it too because its repos name it", () => {
    const cards = buildCards([branch()], [source()]);
    expect(cards).toHaveLength(1);
    const c = cards[0];
    expect(c.repo).toBe("ClickHouse/ClickHouse");
    expect(c.code?.branches.map((b) => b.branch)).toEqual(["master"]);
    expect(c.record?.namespaces.map((n) => n.ns.namespace)).toEqual(["tracker-clickhouse", "tracker-example-private"]);
    expect(c.record?.namespaces.map((n) => n.label)).toEqual(["Public", "Private"]);
    expect(c.record?.freshness).toMatchObject({ issues: 22583, prs: 65334 });
    expect(c.restricted).toBe(false);
  });

  it("a namespace naming two repositories sits on both cards", () => {
    const two = ns({ namespace: "qa-both", repos: ["ClickHouse/ClickHouse", "ClickHouse/example-private"] });
    const cards = buildCards([branch()], [source({ namespaces: [two] })]);
    expect(cards.map((c) => c.repo).sort()).toEqual(["ClickHouse/ClickHouse", "ClickHouse/example-private"]);
    expect(cards.every((c) => c.record?.namespaces[0].ns.namespace === "qa-both")).toBe(true);
  });

  it("a tracker namespace whose repos match no configured repository gets its own card headed by the repository it declares", () => {
    const cards = buildCards([branch()], [source()]);
    expect(cards.map((c) => c.repo)).toEqual(["ClickHouse/ClickHouse"]);
    const withStranger = buildCards(
      [branch()],
      [source({ namespaces: [ns({ namespace: "tracker-other", repos: ["Acme/widgets"] })] })],
    );
    expect(withStranger.map((c) => c.repo).sort()).toEqual(["Acme/widgets", "ClickHouse/ClickHouse"]);
    const stranger = must(
      withStranger.find((c) => c.repo === "Acme/widgets"),
      "Acme/widgets card",
    );
    expect(stranger.code).toBeNull();
    expect(stranger.record?.namespaces[0].ns.namespace).toBe("tracker-other");
  });

  it("a namespace declaring no repository is headed by its source's name; the join is case-insensitive", () => {
    const cards = buildCards(
      [branch({ repo: "clickhouse/clickhouse" })],
      [source({ namespaces: [ns(), ns({ namespace: "tracker-loose", repos: [] })] })],
    );
    expect(cards.map((c) => c.repo).sort()).toEqual(["clickhouse/clickhouse", "qa"]);
    expect(cards.find((c) => c.repo === "clickhouse/clickhouse")?.record?.namespaces).toHaveLength(1);
  });

  it("a code-only repository has no record facet; a QA-less deployment yields code cards only", () => {
    const cards = buildCards([branch()], []);
    expect(cards[0].record).toBeNull();
    expect(cards[0].code?.branches).toHaveLength(1);
  });

  it("sorts repositories you read first, then joinable ones, then by name", () => {
    const cards = buildCards(
      [
        branch({ repo: "B/read", namespace: "b", my_status: "member", my_role: "viewer" }),
        branch({ repo: "A/restricted", namespace: "a", join_policy: "approval" }),
        branch({ repo: "C/open", namespace: "c" }),
      ],
      [],
    );
    expect(cards.map((c) => c.repo)).toEqual(["B/read", "C/open", "A/restricted"]);
  });

  it("restricted when every facet namespace needs approval", () => {
    const locked = buildCards(
      [branch({ join_policy: "approval" })],
      [source({ namespaces: [ns({ classification: "restricted", join_policy: "approval" })] })],
    );
    expect(locked[0].restricted).toBe(true);
    const mixed = buildCards([branch({ join_policy: "approval" })], [source({ namespaces: [ns()] })]);
    expect(mixed[0].restricted).toBe(false);
  });

  it("a member of a restricted repository still sees it as restricted", () => {
    // The server's class decides, not the caller's standing as a maintainer.
    const member = buildCards(
      [branch({ join_policy: "approval", classification: "restricted", my_status: "member", my_role: "admin" })],
      [],
    );
    expect(member[0].restricted).toBe(true);
    const openMember = buildCards(
      [branch({ join_policy: "open", classification: "standard", my_status: "member", my_role: "viewer" })],
      [],
    );
    expect(openMember[0].restricted).toBe(false);
    // without the field, approval alone is not restricted
    const noClass = buildCards([branch({ join_policy: "approval", my_status: "member", my_role: "viewer" })], []);
    expect(noClass[0].restricted).toBe(false);
  });

  it("maintained when the caller is admin on a branch or on a record namespace", () => {
    expect(buildCards([branch({ my_role: "admin", my_status: "member" })], [])[0].maintained).toBe(true);
    expect(buildCards([branch()], [source({ namespaces: [ns({ member_role: "admin" })] })])[0].maintained).toBe(true);
    expect(buildCards([branch()], [source()])[0].maintained).toBe(false);
  });
});

describe("primaryAction: exactly one primary button", () => {
  it("Open the branch you read, before anything else", () => {
    const [c] = buildCards([branch({ my_status: "member", my_role: "viewer" })], [source()]);
    expect(primaryAction(c)).toMatchObject({ verb: "Open", branch: { branch: "master" } });
  });
  it("Open the record when only the record is read", () => {
    const [c] = buildCards(
      [branch({ join_policy: "approval" })],
      [source({ namespaces: [ns({ member_role: "viewer" })] })],
    );
    expect(primaryAction(c)).toMatchObject({ verb: "Open", record: expect.any(Object) });
  });
  it("Join the open branch first; the record's Join when the code is restricted; Request access when nothing is open", () => {
    expect(primaryAction(buildCards([branch()], [source()])[0])).toMatchObject({
      verb: "Join",
      branch: { branch: "master" },
    });
    expect(primaryAction(buildCards([branch({ join_policy: "approval" })], [source()])[0])).toMatchObject({
      verb: "Join",
      record: expect.any(Object),
    });
    expect(
      primaryAction(
        buildCards(
          [branch({ join_policy: "approval" })],
          [source({ namespaces: [ns({ classification: "restricted", join_policy: "approval" })] })],
        )[0],
      ),
    ).toMatchObject({ verb: "Request access", branch: expect.any(Object) });
  });
  it("Withdraw request when the only thing left is pending; nothing on a closed repository", () => {
    expect(primaryAction(buildCards([branch({ my_status: "pending", join_policy: "approval" })], [])[0])).toMatchObject(
      { verb: "Withdraw request" },
    );
    expect(primaryAction(buildCards([branch({ join_policy: "closed" })], [])[0])).toBeNull();
  });
  it("the primary branch (master) wins over another branch in the same state", () => {
    const [c] = buildCards(
      [branch({ namespace: "a", branch: "25.8" }), branch({ namespace: "b", branch: "master" })],
      [],
    );
    expect(primaryAction(c)?.branch?.branch).toBe("master");
  });
});

describe("a delegated token's own grant its gate ignores", () => {
  // code.repos: the token's own row (`my_status`), and no role its gate admits (`my_role`).
  const own = branch({ my_status: "member", my_role: "", join_policy: "open", readable: false });
  it("is not read, offers no join that would change nothing, and a leave still ends it", () => {
    expect([branchState(own), leavable(own)]).toEqual(["held", true]);
    const [c] = buildCards([own], []);
    expect(c.code).toMatchObject({ joinedCount: 0, joinable: [] });
  });
});

describe("a delegated token where neither it nor its creator reads", () => {
  // Off a restricted namespace its gate reads only its creator's grant: a join of its own
  // admits nothing there, and the account that created it joins.
  const open = branch({ join_policy: "open", classification: "standard", readable: false });
  const asked = branch({ namespace: "code-ch-1", branch: "25.1", join_policy: "approval", readable: false });
  const restricted = branch({ namespace: "code-ch-r", join_policy: "approval", classification: "restricted" });
  it("offers no join or request off a restricted namespace", () => {
    expect([branchState(open, true), branchState(asked, true)]).toEqual(["closed", "closed"]);
    const c = must(buildCards([open, asked], [source({ namespaces: [ns()] })], true)[0], "card");
    expect(c.code).toMatchObject({ joinable: [], delegated: true });
    expect(c.record?.namespaces.map((n) => n.state)).toEqual(["closed"]);
    expect(primaryAction(c)).toBeNull();
  });
  it("keeps Join and Request on a restricted one, where its own grant is one factor of its gate", () => {
    expect(branchState(restricted, true)).toBe("approval");
    const record = ns({ classification: "restricted", join_policy: "approval" });
    expect(buildRecordFacet([{ ns: record, source: source() }], true).namespaces[0].state).toBe("approval");
  });
  it("keeps what it holds: a role, a request, its own grant", () => {
    expect(branchState({ ...open, my_role: "viewer" }, true)).toBe("member");
    expect(branchState({ ...open, my_status: "pending" }, true)).toBe("pending");
    expect(branchState({ ...open, my_status: "member" }, true)).toBe("held");
  });
  it("is the rule as before for any other caller, and on a branch the token reads with no role", () => {
    expect([branchState(open), branchState(asked)]).toEqual(["open", "approval"]);
    // An org-readable repository: its gate admits the read, so the row is not closed to it.
    expect(branchState({ ...open, readable: true }, true)).toBe("open");
  });
});

describe("a branch read with no role (an org-readable repository)", () => {
  it("is read, and a grant of the caller's own there is still one to leave", () => {
    const own = branch({ my_status: "member", my_role: "", join_policy: "open", readable: true });
    expect([branchState(own), leavable(own)]).toEqual(["member", true]);
  });
});

describe("a restricted branch the token does not name (`token_scope`)", () => {
  const unnamed = branch({
    join_policy: "approval",
    classification: "restricted",
    readable: false,
    unreadable_reason: "token_scope",
  });
  it("offers no join or request, which the token's claim would still refuse", () => {
    expect(branchState(unnamed)).toBe("closed");
    expect(buildCards([unnamed], [])[0].code).toMatchObject({ joinable: [] });
  });
  it("keeps a role or a request the caller holds", () => {
    expect(branchState({ ...unnamed, my_status: "member", my_role: "admin" })).toBe("member");
    expect(branchState({ ...unnamed, my_status: "pending" })).toBe("pending");
  });
});

describe("a branch read through an inheriting service account's creator", () => {
  // code.repos names the creator's role (`my_role`) where the account holds no grant of its own.
  const inherited = branch({ my_role: "admin" });
  it("is read, so the card offers no join; no grant of its own to leave", () => {
    expect(branchState(inherited)).toBe("member");
    expect(leavable(inherited)).toBe(false);
    expect(leavable(branch({ my_status: "member", my_role: "viewer" }))).toBe(true);
    // A request of its own for more waits beside the role it reads.
    const asking = branch({ my_status: "pending", my_role: "viewer", join_policy: "approval" });
    expect([branchState(asking), waiting(asking), leavable(asking)]).toEqual(["member", true, false]);
  });
  it("opens, and counts as read and maintained", () => {
    const [c] = buildCards([inherited], []);
    expect(primaryAction(c)).toMatchObject({ verb: "Open", branch: { branch: "master" } });
    expect(c.code).toMatchObject({ joinedCount: 1, maintained: true, joinable: [] });
  });
});

describe("the Code facet keeps the group shape", () => {
  it("master first, release branches newest first; primary is master; head is the first read branch", () => {
    const f = buildCodeFacet(
      "ClickHouse/ClickHouse",
      [...TEN].reverse().map((b, i) => (i === 3 ? { ...b, my_status: "member" as const, my_role: "viewer" } : b)),
    );
    expect(f.branches[0].branch).toBe("master");
    expect(f.branches[1].branch).toBe("25.9");
    expect(f.primary.branch).toBe("master");
    expect(f.head.branch).toBe("25.6");
    expect(f.joinedCount).toBe(1);
    expect(f.joinable).toHaveLength(9);
  });
});

describe("the record facet", () => {
  it("labels by scope, public first; falls back to the namespace name when two share a scope", () => {
    const f = buildRecordFacet([
      { ns: ns({ namespace: "tracker-p", classification: "restricted", join_policy: "approval" }), source: source() },
      { ns: ns({ namespace: "tracker-a" }), source: source() },
      { ns: ns({ namespace: "tracker-b" }), source: source() },
    ]);
    expect(f.namespaces.map((n) => n.label)).toEqual(["tracker-a", "tracker-b", "Private"]);
  });
  it("unconfigured when every source lacks a credential; freshness from the first source with counts", () => {
    const dry = source({
      configured: false,
      breaker: { state: "unconfigured", consecutive_failures: 0 },
      freshness: {},
    });
    expect(buildRecordFacet([{ ns: ns(), source: dry }]).unconfigured).toBe(true);
    expect(buildRecordFacet([{ ns: ns(), source: dry }]).freshness).toBeNull();
    expect(
      buildRecordFacet([
        { ns: ns(), source: dry },
        { ns: ns({ namespace: "x" }), source: source() },
      ]).freshness,
    ).toMatchObject({ issues: 22583 });
  });
  it("is unfilled when the source whose counts it shows holds nothing and reported no feed run", () => {
    const empty = { issues: 0, prs: 0, last_refresh_at: "" };
    const unread = source({ name: "dry", freshness: {}, feed: null });
    const nothing = source({ name: "new", freshness: empty, feed: null });
    const facet = (...sources: TrackerSource[]) =>
      buildRecordFacet(sources.map((s, i) => ({ ns: ns({ namespace: `tracker-${i}` }), source: s })));
    expect(facet(nothing)).toMatchObject({ unfilled: true, freshness: empty });
    // The counts shown are the first counted source's, and so is the warning.
    expect(facet(unread, nothing)).toMatchObject({ unfilled: true, freshness: empty });
    expect(facet(source({ feed: null }), nothing)).toMatchObject({ unfilled: false, freshness: { issues: 22583 } });
    // No source carries counts: nothing is known.
    expect(facet(unread)).toMatchObject({ unfilled: false, freshness: null });
    // A server that sends no report.
    expect(facet(source({ freshness: empty }))).toMatchObject({ unfilled: false });
  });
});

describe("maintaining out of scope (`unreadable_reason`)", () => {
  it("maintainsOutOfScope: an admin whose token does not name the repository is told to sign in with one, not offered adopt", () => {
    expect(maintainsOutOfScope({ unreadable_reason: "token_scope", my_role: "admin" })).toBe(true);
    expect(maintainsOutOfScope({ unreadable_reason: "token_scope", my_role: "viewer" })).toBe(false);
    expect(maintainsOutOfScope({ unreadable_reason: "not_member", my_role: "admin" })).toBe(false);
    expect(maintainsOutOfScope({ my_role: "admin" })).toBe(false);
  });
});

describe("retireMessage", () => {
  it("a configured index's confirmation says its configuration still lists it", () => {
    const added = retireMessage({ namespace: "code-w", source: "registry" }, "branch");
    expect(added).toContain("The index code-w is retired now");
    expect(added).not.toContain("deployment config");
    const configured = retireMessage({ namespace: "code-w", source: "config" }, "repository");
    expect(configured).toContain("adding the repository again re-indexes from scratch");
    expect(configured).toContain("The deployment config still lists this index");
    expect(configured).toContain("an operator should remove its entry there");
  });
});

describe("retireAllMessage and retireAllSummary", () => {
  it("names every branch's namespace, and the configured ones' operator step", () => {
    const branches = [
      { namespace: "code-w", branch: "main", source: "registry" },
      { namespace: "code-w-1-2", branch: "1.2", source: "config" },
    ] as const;
    const text = retireAllMessage("acme/w", branches);
    expect(text).toContain("Every branch of acme/w you maintain is retired now: code-w (main), code-w-1-2 (1.2).");
    expect(text).toContain("an operator should remove their entries there");
    expect(retireAllMessage("acme/w", [branches[0]])).not.toContain("deployment config");
  });

  it("reports what was retired, then each branch that was not", () => {
    expect(retireAllSummary({ repo: "acme/w", removed: [{ namespace: "code-w" }], refused: [] })).toBe(
      "Retired 1 branch of acme/w · its rows are purging in the background",
    );
    expect(
      retireAllSummary({
        repo: "acme/w",
        removed: [{ namespace: "code-w" }],
        refused: [{ namespace: "code-w-1-2", message: "refused", retired: false }],
      }),
    ).toBe("Retired 1 branch of acme/w · code-w-1-2: refused");
  });

  it("counts a branch retired and not erased as retired", () => {
    // The erasure did not start: the server answers every retired branch in `refused`.
    expect(
      retireAllSummary({
        repo: "acme/w",
        removed: [],
        refused: [
          { namespace: "code-w-2", message: "retired, and not erased", retired: true },
          { namespace: "code-w", message: "retired, and not erased", retired: true },
        ],
      }),
    ).toBe("Retired 2 branches of acme/w · code-w-2: retired, and not erased; code-w: retired, and not erased");
  });

  it("retires the branches the caller administers, under the anchor's exact name", () => {
    const b = (namespace: string, repo: string, my_role: string) => ({ namespace, repo, my_role });
    const branches = [
      b("code-w-1-1", "acme/w", "viewer"),
      b("code-w", "acme/w", "admin"),
      b("code-w-2", "Acme/W", "admin"),
      b("code-w-1-2", "acme/w", "admin"),
    ];
    expect(retireAllTargets(branches).map((r) => r.namespace)).toEqual(["code-w", "code-w-1-2"]);
    expect(retireAllTargets([b("code-w", "acme/w", "writer")])).toEqual([]);
  });

  it("retires nothing where the page manages no repository", () => {
    const branches = [
      { namespace: "code-w", repo: "acme/w", my_role: "admin", source: "config" },
      { namespace: "code-w-1-2", repo: "acme/w", my_role: "admin", source: "config" },
    ];
    expect(retireAllTargets(branches, false)).toEqual([]);
    expect(retireAllTargets(branches).map((r) => r.namespace)).toEqual(["code-w", "code-w-1-2"]);
  });

  it("leaves out a branch this token does not name, which the server refuses", () => {
    const branches = [
      { namespace: "code-w", repo: "acme/w", my_role: "admin", unreadable_reason: "token_scope" },
      { namespace: "code-w-1-2", repo: "acme/w", my_role: "admin" },
    ];
    expect(retireAllTargets(branches).map((r) => r.namespace)).toEqual(["code-w-1-2"]);
  });
});
