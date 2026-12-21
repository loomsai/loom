// A repository is known by its remote, not its folder name.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { createHash } from "node:crypto";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { identityParts, repoSlug } from "../lib/code-shunt.mjs";
import {
  projectNamespace,
  repoHeader,
  repoIdentity,
  resolveRelDir,
  resolveRemote,
  resolveScope,
} from "../lib/loom-client.mjs";
import { checkoutRemotes, remoteAt } from "../lib/repo-scope.mjs";
import { beginBody } from "../lib/run-hook.mjs";
import { intentBody } from "../lib/run-intent.mjs";
import { presenceNotice } from "../lib/run-presence.mjs";
import { repoTagLine } from "../lib/session-start.mjs";
import { buildObservation } from "../hooks/loom-capture.mjs";

test("repoIdentity folds every URL shape of one repository onto one id", () => {
  const shapes = [
    "git@github.com:Acme/App.git",
    "https://github.com/acme/app",
    "https://github.com/acme/app.git/",
    "ssh://git@github.com/acme/app.git",
    "ssh://git@github.com:22/acme/app",
    "git+ssh://git@GitHub.com/Acme/App",
    "https://token@github.com/acme/app",
  ];
  const ids = new Set(shapes.map((u) => repoIdentity(u).id));
  assert.equal(ids.size, 1, `one id for ${shapes.length} shapes: ${[...ids]}`);
  const r = repoIdentity(shapes[0]);
  assert.match(r.id, /^[0-9a-f]{10}$/);
  assert.equal(r.slug, "acme/app");
  assert.equal(r.canonical, "github.com/acme/app");
  // a different repository is a different id, even with the same name
  assert.notEqual(repoIdentity("git@github.com:other/app.git").id, r.id);
  assert.notEqual(repoIdentity("git@gitlab.com:acme/app.git").id, r.id);
});

test("repoIdentity: nothing usable → null", () => {
  assert.equal(repoIdentity(""), null);
  assert.equal(repoIdentity(undefined), null);
  assert.equal(repoIdentity("file:///srv/app.git"), null);
  assert.equal(repoIdentity("origin"), null);
});

function tmpRepo(remote) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-repo-"));
  execFileSync("git", ["init", "-q", dir]);
  if (remote) execFileSync("git", ["-C", dir, "remote", "add", "origin", remote]);
  fs.mkdirSync(path.join(dir, "src", "deep"), { recursive: true });
  return dir;
}

test("resolveRemote / resolveRelDir read the checkout; LOOM_REPO_REMOTE overrides", () => {
  const dir = tmpRepo("git@github.com:acme/app.git");
  assert.equal(resolveRemote(dir), "git@github.com:acme/app.git");
  assert.equal(resolveRelDir(dir), "");
  assert.equal(resolveRelDir(path.join(dir, "src", "deep")), "src/deep");
  const bare = tmpRepo(null);
  assert.equal(resolveRemote(bare), "");
  const saved = process.env.LOOM_REPO_REMOTE;
  process.env.LOOM_REPO_REMOTE = "https://example.com/x/y";
  try {
    assert.equal(resolveRemote(bare), "https://example.com/x/y");
  } finally {
    if (saved === undefined) delete process.env.LOOM_REPO_REMOTE;
    else process.env.LOOM_REPO_REMOTE = saved;
  }
  assert.equal(resolveRelDir(os.tmpdir()), "");
});

test("resolveScope carries repo + relDir and the repo tag beside the project tag", () => {
  const dir = tmpRepo("https://github.com/acme/app.git");
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    const s = resolveScope(path.join(dir, "src"));
    assert.equal(s.project, path.basename(dir));
    assert.equal(s.repo.slug, "acme/app");
    assert.equal(s.relDir, "src");
    assert.deepEqual(s.tags, [`project:${s.project}`, `repo:${s.repo.id}`]);
    process.env.LOOM_PROJECT_SCOPE = "namespace";
    const n = resolveScope(dir);
    assert.equal(n.namespace, projectNamespace(s.project));
    process.env.LOOM_PROJECT_NAME = "My_App";
    assert.equal(resolveScope(dir).namespace, "My_App", "a name it is given, as given");
    delete process.env.LOOM_PROJECT_NAME;
    assert.deepEqual(n.tags, [`repo:${s.repo.id}`]);
    const bare = tmpRepo(null);
    delete process.env.LOOM_PROJECT_SCOPE;
    const b = resolveScope(bare);
    assert.equal(b.repo, null);
    assert.deepEqual(b.tags, [`project:${b.project}`]);
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

test("projectNamespace: lowercase letters and digits, each other run one hyphen, else a hash", () => {
  assert.equal(projectNamespace("app"), "app");
  assert.equal(projectNamespace("My_App"), "my-app");
  assert.equal(projectNamespace("  Click House!! v2 "), "click-house-v2");
  assert.equal(projectNamespace("x".repeat(200)).length, 128);
  // The cut comes after the trim, so it may end on a hyphen, as `project_namespace`'s does.
  assert.equal(projectNamespace(`${"a".repeat(127)}_x`), `${"a".repeat(127)}-`);
  // As `project_namespace` in server/cli/_ingest_off_record.py: no shared namespace.
  assert.equal(projectNamespace("日本"), "p-cf2abf0c5b");
  assert.equal(projectNamespace("--"), "p-d8156bae0c");
});

test("resolveScope writes where the token's saves_to claim says, and LOOM_NAMESPACE still wins", () => {
  const dir = tmpRepo(null);
  const saved = { ...process.env };
  const jwt = (claims) => `h.${Buffer.from(JSON.stringify(claims)).toString("base64url")}.s`;
  delete process.env.LOOM_NAMESPACE;
  delete process.env.LOOM_PROJECT_SCOPE;
  try {
    // A personal-first token: the team namespace is listed first, the writes go to u-me.
    process.env.LOOM_API_KEY = jwt({ org: "acme", namespaces: ["team", "u-me"], saves_to: "u-me" });
    assert.equal(resolveScope(dir).namespace, "u-me");
    // No claim, or one that is no name: the first namespace other than `*`.
    process.env.LOOM_API_KEY = jwt({ org: "acme", namespaces: ["*", "team", "u-me"] });
    assert.equal(resolveScope(dir).namespace, "team");
    process.env.LOOM_API_KEY = jwt({ org: "acme", namespaces: ["team", "u-me"], saves_to: 7 });
    assert.equal(resolveScope(dir).namespace, "team");
    process.env.LOOM_API_KEY = jwt({ org: "acme", namespaces: ["team", "u-me"], saves_to: "u-me" });
    process.env.LOOM_NAMESPACE = "scratch";
    assert.equal(resolveScope(dir).namespace, "scratch");
    // A blank LOOM_NAMESPACE is unset, as the doctor reads it (intended_namespace).
    process.env.LOOM_NAMESPACE = "  ";
    assert.equal(resolveScope(dir).namespace, "u-me");
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

test("resolveScope: the config file's namespace beats saves_to, and a blank, false or 0 one or blank env value is unset", async () => {
  const dir = tmpRepo(null);
  const saved = { ...process.env };
  const jwt = (claims) => `h.${Buffer.from(JSON.stringify(claims)).toString("base64url")}.s`;
  const cfgFile = path.join(fs.mkdtempSync(path.join(os.tmpdir(), "loom-cfg-")), "config.json");
  // A module of its own: loomConfig reads the file once per module.
  const scopeWith = async (cfg) => {
    fs.writeFileSync(cfgFile, JSON.stringify(cfg));
    const m = await import(`../lib/loom-client.mjs?cfg=${Date.now()}-${Math.random()}`);
    return m.resolveScope(dir);
  };
  for (const k of ["LOOM_NAMESPACE", "LOOM_ORG", "LOOM_AGENT", "LOOM_PROJECT_SCOPE", "LOOM_CLIENT_ID"]) {
    delete process.env[k];
  }
  try {
    process.env.LOOM_CONFIG_FILE = cfgFile;
    process.env.LOOM_API_KEY = jwt({ org: "acme", namespaces: ["team", "u-me"], saves_to: "u-me" });
    assert.equal((await scopeWith({ namespace: "ns-cfg" })).namespace, "ns-cfg");
    assert.equal((await scopeWith({ namespace: "  " })).namespace, "u-me");
    // false and 0 are no namespace, as the doctor reads them (`or ""`): never "false" or "0".
    assert.equal((await scopeWith({ namespace: false })).namespace, "u-me");
    assert.equal((await scopeWith({ namespace: 0 })).namespace, "u-me");
    // The same for the org and the agent: a blank value falls through to the next source.
    process.env.LOOM_ORG = " ";
    process.env.LOOM_AGENT = " ";
    const blank = await scopeWith({ org: " ", agent: "cfg-agent" });
    assert.equal(blank.org, "acme");
    assert.equal(blank.agent, "cfg-agent");
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

test("observations and runs record the repository by its remote", () => {
  const scope = {
    org: "o",
    namespace: "coding",
    agent: "claude-code",
    project: "app",
    repo: { id: "abcdef0123", slug: "acme/app" },
    relDir: "src/deep",
    tags: ["project:app", "repo:abcdef0123"],
  };
  const obs = buildObservation(
    "PostToolUse",
    { tool_name: "Bash", tool_input: { command: "ls" }, session_id: "s" },
    scope,
  );
  assert.equal(obs.metadata.repo_id, "abcdef0123");
  assert.equal(obs.metadata.repo_slug, "acme/app");
  assert.equal(obs.metadata.rel_dir, "src/deep");
  assert.ok(obs.tags.includes("repo:abcdef0123") && obs.tags.includes("project:app"));
  const run = beginBody(scope, { session_id: "s", cwd: "/x" }, "do the thing");
  assert.equal(run.metadata.repo_id, "abcdef0123");
  // a checkout without a remote adds nothing
  const plain = buildObservation(
    "PostToolUse",
    { tool_name: "Bash", tool_input: {} },
    { ...scope, repo: null, relDir: "" },
  );
  assert.equal("repo_id" in plain.metadata, false);
  assert.equal("rel_dir" in plain.metadata, false);
});

// A remote whose user name holds `@`, and the repository it names.
const LOGIN_WITH_AT = "https://ci@corp.example:made-up@git.example/acme/api.git";
const NAMED = { id: "f838eeb29e", slug: "acme/api", canonical: "git.example/acme/api" };

/** The parts of a URL's user info that `value`, as JSON, holds. */
function userInfoIn(value) {
  const text = JSON.stringify(value);
  return ["ci:", "ci@", "made-up"].filter((mark) => text.includes(mark));
}

test("repoIdentity reads a remote without the user info of its URL", () => {
  assert.deepEqual(repoIdentity("https://git.example/acme/api.git"), NAMED);
  // The cut goes through the last `@` of the authority: the repository's own id.
  assert.deepEqual(repoIdentity(LOGIN_WITH_AT), NAMED);
  // An empty user info is cut too.
  assert.deepEqual(repoIdentity("https://@git.example/acme/api.git"), NAMED);
  // Behind remote-helper prefixes, and after a scheme that holds `-`: the identity of
  // the same address without user info.
  for (const [url, bare] of [
    ["helper::https://ci:made-up@git.example/acme/api", "helper::https://git.example/acme/api"],
    ["a::b::https://ci:made-up@git.example/acme/api", "a::b::https://git.example/acme/api"],
    ["x-proto://ci:made-up@git.example/acme/api", "x-proto://git.example/acme/api"],
  ]) {
    const identity = repoIdentity(url);
    assert.deepEqual(identity, repoIdentity(bare), url);
    assert.deepEqual(userInfoIn(identity), [], url);
  }
  // A path of one part names no owner, so no identity.
  assert.equal(repoIdentity("https://ci@corp.example:made-up@git.example/api.git"), null);
});

// The table that holds the server's rule and the Python SDK's: [typed, read] rows,
// the bounds the server takes a reference at, and [reference, host/owner/name]
// rows, the empty text for a reference that names none.
const {
  rows: REFERENCE_ROWS,
  bounds: BOUNDS,
  identities: IDENTITIES,
} = JSON.parse(fs.readFileSync(new URL("../../../tests/fixtures/repo_reference_rows.json", import.meta.url), "utf8"));

test("a reference names the host/owner/name and the id the server derives from it, for every row of the shared section", () => {
  const named = IDENTITIES.filter(([, text]) => text);
  assert.ok(named.length >= 10 && IDENTITIES.length - named.length >= 20);
  for (const [reference, text] of IDENTITIES) {
    const shown = JSON.stringify(reference);
    const identity = repoIdentity(reference);
    assert.equal(identity?.canonical ?? "", text, shown);
    if (!text) continue;
    // The id is 10 hex of sha256 over the text, as the server hashes it.
    assert.equal(identity.id, createHash("sha256").update(text).digest("hex").slice(0, 10), shown);
    assert.equal(identity.slug, text.slice(text.indexOf("/") + 1), shown);
  }
  // A scheme, a `.git` and a port written with a letter or a digit outside
  // ASCII that the server's patterns take reduce as the plain ones do.
  for (const odd of [
    "http\u017f://git.example/acme/api.git",
    "https://git.example/acme/api.g\u0131t",
    "https://git.example/acme/api.G\u0130T",
    "https://git.example:\u0661\u0662/acme/api",
  ]) {
    assert.deepEqual(repoIdentity(odd), NAMED, JSON.stringify(odd));
  }
});

test("the text a value of the shared table reduces to reads as itself", () => {
  // A reference as typed, as read, and each one of the section of identities.
  const values = [...new Set([...REFERENCE_ROWS.flat(), ...IDENTITIES.map(([reference]) => reference)])];
  assert.ok(values.length > 150);
  for (const value of values) {
    const parts = identityParts(value);
    const shown = JSON.stringify(value);
    // Its host and path, and the first three parts of it: the `host/owner/name`.
    // A first part that holds a `:` outside a host in brackets would read as a
    // host and a port, or as a host and a path: such a value has no identity.
    assert.deepEqual(identityParts(parts.join("/")), parts, shown);
    assert.deepEqual(identityParts(parts.slice(0, 3).join("/")), parts.slice(0, 3), shown);
  }
});

test("identityParts gives every part of a reference with an identity, and none of one without", () => {
  // Every part, not the first three: one past them decides too.
  assert.deepEqual(identityParts("https://git.example/acme/api/tree/main"), [
    "git.example",
    "acme",
    "api",
    "tree",
    "main",
  ]);
  assert.deepEqual(identityParts("https://git.example/acme/api/tree?name=made-up"), []);
  // Two parts and one part hold none of the three characters: they name no
  // host/owner/name, and are no reference without an identity.
  assert.deepEqual(identityParts("acme/api"), ["acme", "api"]);
  assert.deepEqual(identityParts("api"), ["api"]);
  assert.equal(repoIdentity("acme/api"), null);
  // The host is read after its last `@`; an empty one names none.
  assert.deepEqual(identityParts("first.last@corp.example@git.example:acme/api.git"), ["git.example", "acme", "api"]);
  assert.deepEqual(identityParts("ci@@/acme/api"), []);
  for (const none of ["", null, undefined, "/", "acme/api@v2"]) assert.deepEqual(identityParts(none), [], String(none));
});

test("identityParts drops `.git` before a line feed that ends the value, as the server's pattern does", () => {
  // The slash keeps the line feed from being stripped as white space at the end.
  const ended = "https://git.example/acme/api.git\n/";
  assert.deepEqual(identityParts(ended), ["git.example", "acme", "api\n"]);
  assert.equal(repoIdentity(ended).canonical, "git.example/acme/api\n");
  // One line feed, and only where it ends the value.
  assert.deepEqual(identityParts("https://git.example/acme/api.git\n\n/"), ["git.example", "acme", "api.git\n\n"]);
  assert.deepEqual(identityParts("https://git.example/acme/api.git\nx"), ["git.example", "acme", "api.git\nx"]);
});

test("repoSlug is the last two parts of a reference's reduction, for every row of the shared section", () => {
  for (const [reference] of IDENTITIES) {
    const parts = identityParts(reference);
    // A reference with no identity has no parts, so it names no owner and name.
    assert.equal(repoSlug(reference), parts.length >= 2 ? parts.slice(-2).join("/") : "", JSON.stringify(reference));
  }
  // A path of one part is named by its host, with a login, one that holds an `@`
  // too, a port or neither before it.
  for (const reference of [
    "ci:made-up@git.example/api",
    "ci:made-up@git.example:api.git",
    "git@git.example:api.git",
    "ci@corp@git.example:api.git",
    "https://git.example:8443/api.git",
  ]) {
    assert.equal(repoSlug(reference), "git.example/api", reference);
  }
  // A host in brackets is one part, with the `:` it holds.
  assert.equal(repoSlug("https://[2001:db8::1]/api.git"), "[2001:db8::1]/api");
});

// References with no repository identity: an `@` in a part of the reduction
// (the first three, or one past them), a query, and a percent-encoded `@` or
// `?` in a part.
const NO_IDENTITY = [
  "ci:made/up/more@git.example/acme/api",
  "https://made/up@git.example/api",
  "https://git.example/acme/api.git?name=made-up",
  "ssh://ci:made-up%40git.example/acme/api.git",
  "ci%40git.example:acme/api.git",
  "https://git.example/acme/api%3Fmade-up",
];

/** What the plugin tags, sends and shows for `scope`, as one list. */
function carried(scope) {
  const header = repoHeader(scope, "claude-code");
  const run = beginBody(scope, { session_id: "s", cwd: "/x" }, "do the thing");
  const intent = intentBody(scope, "s", { paths: ["src/a.py"] });
  const observed = { tool_name: "Bash", tool_input: { command: "ls" }, session_id: "s" };
  const obs = buildObservation("PostToolUse", observed, scope);
  const line = repoTagLine(scope.repo);
  const notice = presenceNotice({
    health: { run_presence_scope: "readers" },
    repo: scope.repo,
    indexed: true,
    env: {},
  });
  return { header, run, intent, obs, line, notice };
}

test("a checkout whose remote has no repository identity carries no repo tag and names no repository", () => {
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    for (const url of NO_IDENTITY) {
      assert.equal(repoIdentity(url), null, url);
      assert.equal(repoSlug(url), "", url);
      const root = tmpRepo(url);
      const scopes = [resolveScope(root)];
      // The same value in the variable names no repository either, and the
      // checkout's own remote does not stand in for it.
      process.env.LOOM_REPO_REMOTE = url;
      scopes.push(resolveScope(tmpRepo("https://git.example/acme/api.git")));
      delete process.env.LOOM_REPO_REMOTE;
      for (const scope of scopes) {
        assert.equal(scope.repo, null, url);
        assert.deepEqual(scope.tags, [`project:${scope.project}`], url);
        const { header, run, intent, obs, line, notice } = carried(scope);
        assert.deepEqual(header, {}, url);
        assert.equal(run.repo, "", url);
        assert.equal("repo_id" in run.metadata, false, url);
        assert.equal("repo_slug" in run.metadata, false, url);
        assert.equal("repo" in intent, false, url);
        assert.equal("repo_id" in obs.metadata, false, url);
        assert.equal("repo_slug" in obs.metadata, false, url);
        assert.equal(line, "", url);
        assert.equal(notice, null, url);
        // Nothing sent holds a part of the remote; the folder's name is no part of it.
        const sent = JSON.stringify([header, run, intent, obs]).replaceAll(scope.project, "");
        assert.doesNotMatch(sent, /made|git\.example/, url);
      }
      // Under the namespace project scope the checkout carries no tag at all.
      process.env.LOOM_PROJECT_SCOPE = "namespace";
      assert.deepEqual(resolveScope(root).tags, [], url);
      delete process.env.LOOM_PROJECT_SCOPE;
      // No candidate for the code index from the remote, nor from the same
      // value as the configured repository.
      assert.deepEqual(checkoutRemotes(root, {}), [], url);
      assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: url }), [], url);
      assert.deepEqual(checkoutRemotes(root, { LOOM_CODE_REPO: url }), [], url);
      // A second remote with an identity is the checkout's one candidate.
      execFileSync("git", ["-C", root, "remote", "add", "mirror", "https://git.example/acme/api.git"]);
      assert.deepEqual(
        checkoutRemotes(root, { LOOM_CODE_REPO: url }).map((c) => [c.via, c.slug]),
        [["remote:mirror", "acme/api"]],
        url,
      );
    }
    // A configured value with an `@`, a `?` or a `#`, written or percent-encoded,
    // in a part of its reduction is no candidate.
    for (const configured of [
      "acme/api@v2",
      "git.example/acme@corp/api",
      "acme/api?name=made-up",
      "acme/api#made-up",
      "git.example/acme/api%40team",
      "acme/api%3Fmade-up",
      "acme/api%23made-up",
    ]) {
      assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: configured }), [], configured);
    }
    // One with none of the three is the candidate it names.
    assert.deepEqual(
      checkoutRemotes(null, { LOOM_CODE_REPO: "acme/api" }).map((c) => [c.via, c.slug]),
      [["configured", "acme/api"]],
    );
    assert.deepEqual(
      checkoutRemotes(null, { LOOM_CODE_REPO: "Api" }).map((c) => [c.via, c.slug]),
      [["configured", "api"]],
    );
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

// A path on the machine written with backslashes, plain and as a file URL.
const BACKSLASH_PATHS = ["C:\\repo\\app", "file://C:\\repo\\app", "file:///C:\\repo\\app"];
// A path on the machine written with `/`, plain and as a file URL.
const SLASH_PATHS = ["/srv/repo/app", "file:///srv/repo/app"];

test("a path on the machine is no candidate, as an origin or as the configured repository", () => {
  for (const local of [...BACKSLASH_PATHS, ...SLASH_PATHS]) {
    // Its folders are no host, owner or name: it has no identity and no owner/name.
    assert.equal(repoIdentity(local), null, local);
    assert.equal(repoSlug(local), "", local);
    const root = tmpRepo(local);
    assert.deepEqual(checkoutRemotes(root, {}), [], local);
    assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: local }), [], local);
    assert.deepEqual(checkoutRemotes(root, { LOOM_CODE_REPO: local }), [], local);
    // The next remote that names a repository is the checkout's one candidate.
    execFileSync("git", ["-C", root, "remote", "add", "mirror", "https://git.example/acme/api.git"]);
    assert.deepEqual(
      checkoutRemotes(root, { LOOM_CODE_REPO: local }).map((c) => [c.via, c.slug]),
      [["remote:mirror", "acme/api"]],
      local,
    );
  }
  assert.equal(repoIdentity("/srv/git/acme/api.git"), null);
  // A configured name of one part that holds a backslash is none either.
  assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: "repo\\app" }), []);
});

test("a checkout whose origin is a path on the machine carries its project tag alone and sends no repository", () => {
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    for (const local of ["/srv/git/acme/api.git", "C:\\Users\\ci\\acme\\api"]) {
      const scope = resolveScope(tmpRepo(local));
      assert.equal(scope.repo, null, local);
      assert.deepEqual(scope.tags, [`project:${scope.project}`], local);
      const { header, run, intent, obs, line, notice } = carried(scope);
      assert.deepEqual(header, {}, local);
      assert.equal(run.repo, "", local);
      assert.equal("repo_id" in run.metadata, false, local);
      assert.equal("repo_slug" in run.metadata, false, local);
      assert.equal("repo" in intent, false, local);
      assert.equal("repo_id" in obs.metadata, false, local);
      assert.equal("repo_slug" in obs.metadata, false, local);
      assert.deepEqual([line, notice], ["", null], local);
      // Nothing sent holds a folder of the path; the checkout's own folder is no part of it.
      const sent = JSON.stringify([header, run, intent, obs]).replaceAll(scope.project, "");
      assert.doesNotMatch(sent, /srv|acme|Users/i, local);
    }
    // `LOOM_REPO_REMOTE` names the repository of such a checkout.
    process.env.LOOM_REPO_REMOTE = "https://git.example/acme/api.git";
    assert.deepEqual(resolveScope(tmpRepo("/srv/git/acme/api.git")).repo, NAMED);
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

// A login and a part of a secret, as the made-up references of these cases write them.
const LOGIN_OR_SECRET = /made|ci[:@/[%]|first\.last|acme@|git@/;

test("no field of a candidate holds a login or a part of a secret, for an origin and for a configured repository", () => {
  // References the reader takes as written, a login before the host included:
  // every row of the shared section that has an identity, references whose
  // path has one part or none, and paths on the machine.
  const named = IDENTITIES.filter(([, text]) => text).map(([reference]) => reference);
  const short = [
    "ci:made-up@git.example/api",
    "ci:made-up@git.example:api.git",
    "made-up@git.example",
    "git@git.example:api.git",
    "ci@corp@git.example:api.git",
    "https://git.example:8443/api.git",
  ];
  // Two parts with an `@` in the first and no `:`. As a configured repository such a
  // name is no candidate: the key of `code.repos` reads its owner with the `@`, so the
  // two parts after it are the key of another repository.
  const atOwner = ["made-up@git.example/api", "acme@corp/api"];
  let candidates = 0;
  for (const reference of [...named, ...short, ...atOwner, ...SLASH_PATHS, ...BACKSLASH_PATHS]) {
    const shown = JSON.stringify(reference);
    for (const remotes of [
      checkoutRemotes(tmpRepo(reference), {}),
      checkoutRemotes(null, { LOOM_CODE_REPO: reference }),
    ]) {
      candidates += remotes.length;
      assert.doesNotMatch(JSON.stringify(remotes), LOGIN_OR_SECRET, shown);
      for (const candidate of remotes) {
        // The name is the slug, in the reference's letter case or its own, and
        // what the lookup sends is the slug, after `github.com/` or alone.
        assert.equal(candidate.name.toLowerCase(), candidate.slug, shown);
        assert.equal(candidate.stated, candidate.slug, shown);
        assert.equal(candidate.slug, repoSlug(reference) || identityParts(reference)[0], shown);
      }
    }
  }
  // Each named and short one is a candidate as a configured repository, and all but a
  // bare host as an origin; an `atOwner` one as an origin alone; a path on the machine
  // is neither.
  assert.equal(candidates, 2 * (named.length + short.length) - 1 + atOwner.length);
  // A login before a host and a name: the candidate is named by the host and the name,
  // and is at that host, which its reduction names.
  assert.deepEqual(checkoutRemotes(tmpRepo("ci:made-up@git.example/api"), {}), [
    {
      slug: "git.example/api",
      stated: "git.example/api",
      via: "origin",
      name: "git.example/api",
      at: "git.example/api",
    },
  ]);
  for (const name of atOwner) assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: name }), [], name);
  // A host alone is the bare name of a configured repository, and no remote's.
  assert.deepEqual(checkoutRemotes(null, { LOOM_CODE_REPO: "made-up@git.example" }), [
    { slug: "git.example", stated: "git.example", via: "configured", name: "git.example" },
  ]);
  assert.deepEqual(checkoutRemotes(tmpRepo("made-up@git.example"), {}), []);
});

test("no reduction of a remote holds a part of the user info the rule cuts", () => {
  // Every row whose user info holds `made`.
  const rows = REFERENCE_ROWS.filter(([typed]) => typed.includes("made"));
  assert.ok(rows.length >= 30);
  let candidates = 0;
  for (const [typed, read] of rows) {
    const shown = JSON.stringify(typed);
    assert.deepEqual(repoIdentity(typed), repoIdentity(read), shown);
    assert.equal(repoSlug(typed), repoSlug(read), shown);
    // The same value as the origin of a checkout: git stores and prints it as typed.
    const remotes = checkoutRemotes(tmpRepo(typed), {});
    candidates += remotes.length;
    // A candidate's host and path are those of the value read: the ones `remoteAt`
    // reads, or the parts of its reduction where `remoteAt` reads no host.
    for (const candidate of remotes) {
      assert.equal(candidate.at, remoteAt(read) || identityParts(read).join("/"), shown);
    }
    const reduced = JSON.stringify([repoIdentity(typed), repoSlug(typed), remotes]);
    assert.doesNotMatch(reduced, /made|ci[:@[%]/, shown);
  }
  // git prints most of the rows as one word, which is what a candidate is read from.
  assert.ok(candidates >= 25, String(candidates));
});

test("a URL the rule reads down to a host alone names no repository: the checkout carries the project tag alone", () => {
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    // A port that is no number with an `@` after it, and several user infos in a row.
    for (const url of [
      "https://git.example:made-up/acme/api@v2.git",
      "ssh://git@git.example:acme/api@v2.git",
      "https://a:b@c:d@e:f/g@h",
    ]) {
      assert.equal(repoIdentity(url), null, url);
      assert.equal(repoSlug(url), "", url);
      const root = tmpRepo(url);
      assert.deepEqual(checkoutRemotes(root, {}), [], url);
      const scope = resolveScope(root);
      assert.equal(scope.repo, null, url);
      assert.deepEqual(scope.tags, [`project:${scope.project}`], url);
    }
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

test("a checkout whose remote holds user info is tagged, sent and shown by the remote without it", () => {
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    const scopes = [resolveScope(tmpRepo(LOGIN_WITH_AT))];
    // The same remote named by the variable, in a checkout with none.
    process.env.LOOM_REPO_REMOTE = LOGIN_WITH_AT;
    scopes.push(resolveScope(tmpRepo(null)));
    for (const scope of scopes) {
      assert.deepEqual(scope.repo, NAMED);
      assert.deepEqual(scope.tags, [`project:${scope.project}`, "repo:f838eeb29e"]);
      const header = repoHeader(scope, "claude-code");
      assert.deepEqual(header, { "X-Loom-Repo": "repo:f838eeb29e", "X-Loom-Client": "claude-code" });
      const run = beginBody(scope, { session_id: "s", cwd: "/x" }, "do the thing");
      assert.equal(run.repo, "git.example/acme/api");
      assert.equal(run.metadata.repo_slug, "acme/api");
      const observed = { tool_name: "Bash", tool_input: { command: "ls" }, session_id: "s" };
      const obs = buildObservation("PostToolUse", observed, scope);
      assert.equal(obs.metadata.repo_slug, "acme/api");
      const intent = intentBody(scope, "s", { paths: ["src/a.py"] });
      assert.equal(intent.repo, "git.example/acme/api");
      const line = repoTagLine(scope.repo);
      assert.match(line, /^Repository acme\/api — hook captures carry the tag `repo:f838eeb29e`/);
      const notice = presenceNotice({
        health: { run_presence_scope: "readers" },
        repo: scope.repo,
        indexed: true,
        env: {},
      });
      assert.equal(notice.key, "run-presence|git.example/acme/api");
      assert.match(notice.text, /^Everyone who reads acme\/api's code index sees your active Loom runs on it/);
      assert.deepEqual(userInfoIn([scope, header, run, obs, intent, line, notice]), []);
    }
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

test("a checkout whose origin is `login@host:path` with an owner of digits is named, tagged and sent as its URL is", () => {
  // The form has no port: the digits after the `:` are the owner.
  const named = { id: "3fa11b5fb7", slug: "1234/api", canonical: "git.example/1234/api" };
  assert.deepEqual(repoIdentity("https://git.example/1234/api.git"), named);
  assert.deepEqual(repoIdentity("git@git.example:1234/api.git"), named);
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    // On the public code host the lookup states the host, the owner and the name.
    const root = tmpRepo("git@github.com:1234/api.git");
    assert.deepEqual(checkoutRemotes(root, {}), [
      { slug: "1234/api", stated: "github.com/1234/api", via: "origin", name: "1234/api", at: "github.com/1234/api" },
    ]);
    const id = createHash("sha256").update("github.com/1234/api").digest("hex").slice(0, 10);
    const scope = resolveScope(root);
    assert.deepEqual(scope.repo, { id, slug: "1234/api", canonical: "github.com/1234/api" });
    assert.deepEqual(scope.tags, [`project:${scope.project}`, `repo:${id}`]);
    assert.deepEqual(repoHeader(scope, "claude-code"), { "X-Loom-Repo": `repo:${id}`, "X-Loom-Client": "claude-code" });
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});

test("a checkout whose remote is over the bound is tagged, sent and shown as a checkout with no remote", () => {
  const saved = { ...process.env };
  process.env.LOOM_API_KEY = "";
  delete process.env.LOOM_PROJECT_SCOPE;
  delete process.env.LOOM_REPO_REMOTE;
  try {
    // One character over the bound as read, with no user info in it.
    const head = "https://git.example/acme/";
    const over = head + "n".repeat(BOUNDS.reference_chars + 1 - head.length);
    const root = tmpRepo(over);
    const scopes = [resolveScope(root)];
    // The same value in the variable names no repository either, and the
    // checkout's own remote does not stand in for it.
    process.env.LOOM_REPO_REMOTE = over;
    scopes.push(resolveScope(tmpRepo("https://git.example/acme/api.git")));
    delete process.env.LOOM_REPO_REMOTE;
    for (const scope of scopes) {
      assert.equal(scope.repo, null);
      assert.deepEqual(scope.tags, [`project:${scope.project}`]);
      assert.deepEqual(repoHeader(scope, "claude-code"), {});
      const run = beginBody(scope, { session_id: "s", cwd: "/x" }, "do the thing");
      assert.equal(run.repo, "");
      assert.equal("repo_id" in run.metadata, false);
      assert.equal("repo_slug" in run.metadata, false);
      assert.equal("repo" in intentBody(scope, "s", { paths: ["src/a.py"] }), false);
      const observed = { tool_name: "Bash", tool_input: { command: "ls" }, session_id: "s" };
      const obs = buildObservation("PostToolUse", observed, scope);
      assert.equal("repo_id" in obs.metadata, false);
      assert.equal("repo_slug" in obs.metadata, false);
      assert.equal(repoTagLine(scope.repo), "");
      const notice = presenceNotice({
        health: { run_presence_scope: "readers" },
        repo: scope.repo,
        indexed: true,
        env: {},
      });
      assert.equal(notice, null);
    }
    assert.deepEqual(checkoutRemotes(root, {}), []);
    // A second remote inside the bound is the checkout's one candidate.
    execFileSync("git", ["-C", root, "remote", "add", "mirror", "https://git.example/acme/api.git"]);
    assert.deepEqual(
      checkoutRemotes(root, {}).map((c) => [c.via, c.slug]),
      [["remote:mirror", "acme/api"]],
    );
  } finally {
    for (const k of Object.keys(process.env)) if (!(k in saved)) delete process.env[k];
    Object.assign(process.env, saved);
  }
});
