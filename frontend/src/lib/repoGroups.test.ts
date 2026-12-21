import { describe, expect, it } from "vitest";
import type { CodeRepoSummary } from "../api";
import type { RepositoryGroup } from "../api/repoGroups";
import { codeRepoFixture } from "../test/codeRepos";
import { changeReason, choices, groupNameProblem, memberViews, membersProblem } from "./repoGroups";

// A group joined with the page's code.repos rows: each member's standing, why the caller
// cannot change a group, and what the dialog refuses before it sends.

const row = (namespace: string, branch: string, over: Partial<CodeRepoSummary> = {}): CodeRepoSummary => ({
  ...codeRepoFixture,
  namespace,
  branch,
  ...over,
});

const ROWS = [
  row("code-app", "main", { my_role: "admin" }),
  row("code-app-dev", "dev", { my_role: "admin" }),
  row("code-web", "main", { repo: "acme/web", my_role: "viewer" }),
  row("code-ledger", "main", {
    repo: "acme/ledger",
    readable: false,
    my_status: "none",
    my_role: "",
    join_policy: "open",
  }),
  row("code-vault", "main", {
    repo: "acme/vault",
    readable: false,
    my_status: "none",
    my_role: "",
    join_policy: "approval",
  }),
  row("code-billing", "main", {
    repo: "acme/billing",
    readable: false,
    my_status: "pending",
    my_role: "",
    join_policy: "approval",
  }),
  row("code-secret", "main", {
    repo: "acme/secret",
    readable: false,
    my_status: "none",
    my_role: "",
    join_policy: "closed",
  }),
];
const BY_NS = new Map(ROWS.map((r) => [r.namespace, r]));

const group = (over: Partial<RepositoryGroup> = {}): RepositoryGroup => ({
  repo_group: "checkout",
  members: ["code-app", "code-app-dev"],
  description: "",
  readable: true,
  maintainer: true,
  unreadable: [],
  hidden_members: 0,
  not_indexed: 0,
  version: 3,
  updated_at: "",
  ...over,
});

describe("memberViews", () => {
  // Fails if a member's chip is drawn from the wrong standing: a request-only member offered
  // as readable, or a readable one offered a join.
  it("maps readable, request-only, pending, closed and unlisted members, in stored order", () => {
    const g = group({
      members: ["code-web", "code-ledger", "code-vault", "code-billing", "code-secret", "code-gone"],
      unreadable: ["code-ledger", "code-vault", "code-billing", "code-secret"],
      readable: false,
      maintainer: false,
    });
    const views = memberViews(g, BY_NS);
    expect(views.map((v) => [v.namespace, v.label, v.readable, v.state])).toEqual([
      ["code-web", "acme/web @ main", true, "member"],
      ["code-ledger", "acme/ledger @ main", false, "open"],
      ["code-vault", "acme/vault @ main", false, "approval"],
      ["code-billing", "acme/billing @ main", false, "pending"],
      ["code-secret", "acme/secret @ main", false, "closed"],
      ["code-gone", "code-gone", false, "unlisted"],
    ]);
    expect(views.map((v) => v.row?.namespace ?? null)).toEqual([...g.members.slice(0, 5), null]);
  });

  // Fails if a page row that still says readable outweighs the server, which named the
  // member request-only after a revoke the page has not read yet.
  it("keeps a member the server lists as request-only unreadable", () => {
    const [v] = memberViews(group({ members: ["code-web"], unreadable: ["code-web"] }), BY_NS);
    expect(v.readable).toBe(false);
  });

  it("marks the members the caller maintains", () => {
    const views = memberViews(group({ members: ["code-app", "code-web"] }), BY_NS);
    expect(views.map((v) => v.maintainer)).toEqual([true, false]);
  });
});

describe("changeReason", () => {
  it("is null when the server says the caller maintains every member", () => {
    expect(changeReason(group(), BY_NS, null)).toBeNull();
  });

  // Fails if a hidden member is named, or counted with the wrong noun.
  it("counts hidden members without naming them", () => {
    expect(changeReason(group({ maintainer: false, hidden_members: 1 }), BY_NS, null)).toBe(
      "This group holds 1 repository you cannot see; only someone who maintains every member can change it.",
    );
    expect(changeReason(group({ maintainer: false, hidden_members: 3 }), BY_NS, null)).toBe(
      "This group holds 3 repositories you cannot see; only someone who maintains every member can change it.",
    );
  });

  // Fails if the reason does not name the members to ask about.
  it("names each member the caller does not maintain", () => {
    expect(changeReason(group({ members: ["code-app", "code-web"], maintainer: false }), BY_NS, null)).toBe(
      "Needs maintainer on acme/web @ main. A maintainer of it can grant that.",
    );
    const three = group({ members: ["code-web", "code-app", "code-vault"], maintainer: false });
    expect(changeReason(three, BY_NS, null)).toBe(
      "Needs maintainer on acme/web @ main and acme/vault @ main. A maintainer of each can grant that.",
    );
  });

  // Fails if a scoped token is sent to a grant, which does not set its own role.
  it("leaves it to the server for a token whose role is its own on each repository", () => {
    const scoped = { authenticated: true, org: "acme", roles: [], ns_roles: { "code-web": "viewer" } };
    const two = group({ members: ["code-app", "code-web"], maintainer: false });
    const three = group({ members: ["code-web", "code-app", "code-vault"], maintainer: false });
    expect(changeReason(two, BY_NS, scoped)).toBe(
      "The server decides this token's access to acme/web @ main; it does not show here.",
    );
    expect(changeReason(three, BY_NS, scoped)).toBe(
      "The server decides this token's access to acme/web @ main and acme/vault @ main; it does not show here.",
    );
  });

  // Fails if a refusal the page rows cannot explain (a member no longer indexed) reads as an
  // empty "Needs maintainer on ."
  it("still says why when every named member is maintained", () => {
    expect(changeReason(group({ maintainer: false, not_indexed: 1 }), BY_NS, null)).toBe(
      "Only someone who maintains every member of this group can change it.",
    );
  });
});

describe("groupNameProblem", () => {
  const taken = new Set(["checkout"]);
  const PATTERN = "Use lowercase letters, digits and hyphens, starting with a letter or digit, up to 63 characters.";

  // Fails if the dialog sends a name code.repo_group.set answers 422 for.
  it.each(["", "-checkout", "Checkout", "check out", "a".repeat(64)])("refuses %j", (name) => {
    expect(groupNameProblem(name, taken)).toBe(PATTERN);
  });

  it.each(["checkout-2", "a", "0-day", "a".repeat(63)])("takes %j", (name) => {
    expect(groupNameProblem(name, taken)).toBeNull();
  });

  it("refuses a name a visible group has", () => {
    expect(groupNameProblem("checkout", taken)).toBe(
      "A group named checkout exists. Open it from the list to change it.",
    );
  });
});

describe("membersProblem", () => {
  it("needs at least two branches", () => {
    expect(membersProblem(["code-app"], BY_NS)).toBe("Choose at least two branches.");
  });

  it("holds at most sixteen", () => {
    const many = Array.from({ length: 17 }, (_, i) => `code-${i}`);
    expect(membersProblem(many, BY_NS)).toBe("A group holds at most 16 branches; 17 are chosen.");
  });

  // Fails if Save stays available while the server would answer 403, or the reason does not
  // say which branch to ask about.
  it("names each chosen branch the caller does not maintain", () => {
    expect(membersProblem(["code-app", "code-web"], BY_NS)).toBe(
      "You do not maintain acme/web @ main. A maintainer of it can add it to a group, or you can ask to maintain it.",
    );
    expect(membersProblem(["code-app", "code-web", "code-vault"], BY_NS)).toBe(
      "You do not maintain acme/web @ main and acme/vault @ main. A maintainer of each can add it to a group, or you can ask to maintain it.",
    );
    expect(membersProblem(["code-app", "code-app-dev"], BY_NS)).toBeNull();
  });
});

describe("choices", () => {
  // Fails if the checklist offers a branch the caller cannot read, or drops a current member
  // the page lists no row for, which a save would then remove.
  it("offers every readable branch by repository then branch, and the group's members", () => {
    const repos = [
      row("code-web", "main", { repo: "acme/web" }),
      row("code-app-dev", "dev"),
      row("code-app-24", "24.1"),
      row("code-app", "main"),
      ROWS[4],
    ];
    expect(choices(repos, []).map((v) => v.namespace)).toEqual(["code-app", "code-app-24", "code-app-dev", "code-web"]);
    expect(choices(repos, ["code-vault", "code-gone"]).map((v) => v.namespace)).toEqual([
      "code-app",
      "code-app-24",
      "code-app-dev",
      "code-vault",
      "code-web",
      "code-gone",
    ]);
  });
});
