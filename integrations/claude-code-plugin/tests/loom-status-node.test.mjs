import "./temp-home.mjs";
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";
import nodeTest from "node:test";
import { hostEnv } from "./host-env.mjs";

const here = path.dirname(fileURLToPath(import.meta.url));
const WINDOWS = process.platform === "win32";

// The helper installs Node with a POSIX system's package manager, and these
// fixtures build its PATH from symlinked /bin tools; on Windows it names no
// installer, which the last test checks under Git Bash.
function test(name, opts, fn) {
  if (typeof opts === "function") [opts, fn] = [{}, opts];
  nodeTest(name, { ...opts, skip: opts.skip || (WINDOWS && "a POSIX installer") }, fn);
}
const whichSync = (c) => spawnSync("/bin/sh", ["-c", `command -v ${c}`], { encoding: "utf8" }).stdout.trim();
// The GUI run's PATH is fixed; a Node in it is found whatever the test hides.
const GUI_NODE = ["/usr/bin", "/bin", "/usr/sbin", "/sbin"].some((d) => fs.existsSync(path.join(d, "node")));
const NEEDS_NO_GUI_NODE = { skip: GUI_NODE && "this host has a Node on the GUI launch's PATH" };
const helper = path.join(here, "..", "skills", "loom-status", "scripts", "ensure-node.sh");

function fixture() {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-node-bootstrap-"));
  const bin = path.join(dir, "bin");
  fs.mkdirSync(bin);
  const put = (name, body) => {
    const p = path.join(bin, name);
    fs.writeFileSync(p, `#!/bin/sh\n${body}\n`, { mode: 0o755 });
  };
  // Only what the test builds: no fixed directories.
  const env = {
    HOME: dir,
    PATH: bin,
    LOOM_NODE_SYSTEM_DIRS: "",
    LOOM_CLAUDE_MANAGED_DIR: path.join(dir, "managed"),
    LOOM_CLAUDE_MDM_DIR: path.join(dir, "mdm"),
    TEST_BIN: bin,
    TMPDIR: dir,
  };
  const runAt = (script, ...args) => spawnSync("/bin/sh", [script, ...args], { encoding: "utf8", env, cwd: dir });
  const run = (...args) => runAt(helper, ...args);
  // The helper and the launcher it calls run under these.
  for (const command of ["sh", "dirname", "env"]) fs.symlinkSync(whichSync(command), path.join(bin, command));
  return { dir, bin, env, put, run, runAt };
}

test("loom-status Node helper is a no-op when the launcher finds Node 18+", () => {
  const f = fixture();
  try {
    f.put("node", "echo v22.0.0");
    const r = f.run();
    assert.equal(r.status, 0, r.stderr);
    assert.match(r.stdout, /Loom hook runtime ready: .*node \(v22\.0\.0\)/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check reports a missing runtime without installing", () => {
  const f = fixture();
  try {
    const r = f.run("--check");
    assert.equal(r.status, 1);
    assert.equal(r.stdout, "");
    assert.match(r.stderr, /^loom: Node\.js 18\+ not found .* set LOOM_NODE=\/path\/to\/node\.\n$/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node helper selects apt and verifies the installed binary", () => {
  const f = fixture();
  try {
    f.put("id", "echo 0");
    f.put("uname", "echo Linux");
    f.put("curl", 'while [ "$1" != "-o" ]; do shift; done; shift; : > "$1"');
    f.put("bash", "exit 0");
    f.put(
      "apt-get",
      'if [ "$*" = "install -y nodejs" ]; then printf "#!/bin/sh\\necho v22.0.0\\n" > "$TEST_BIN/node"; chmod +x "$TEST_BIN/node"; fi',
    );
    // Where each lives differs: /usr/bin on most distributions, /bin on Alpine.
    for (const command of ["mktemp", "rm", "chmod"]) {
      const real = spawnSync("sh", ["-c", `command -v ${command}`], { encoding: "utf8" }).stdout.trim();
      fs.symlinkSync(real, path.join(f.bin, command));
    }
    const r = f.run();
    assert.equal(r.status, 0, `${r.stderr}\n${r.stdout}`);
    assert.match(r.stdout, /Loom hook runtime ready: .*node \(v22\.0\.0\)\nRestart the coding-agent session/);
    assert.equal(fs.existsSync(path.join(f.bin, "node")), true);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check names a too-old Node and the LOOM_NODE override", () => {
  const f = fixture();
  try {
    f.put("node", "echo v16.20.2");
    const r = f.run("--check");
    assert.equal(r.status, 1);
    assert.match(r.stderr, /the first Node found, .*node \(v16\.20\.2\), is older\. .*LOOM_NODE=/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check finds a version-manager Node the agent's PATH lacks", () => {
  const f = fixture();
  try {
    const bin = path.join(f.dir, ".local", "share", "fnm", "aliases", "default", "bin");
    fs.mkdirSync(bin, { recursive: true });
    fs.writeFileSync(path.join(bin, "node"), "#!/bin/sh\necho v24.1.0\n", { mode: 0o755 });
    const r = f.run("--check");
    assert.equal(r.status, 0, r.stderr);
    assert.equal(r.stdout, `Loom hook runtime ready: ${path.join(bin, "node")} (v24.1.0)\n`);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node helper installs nothing while a broken LOOM_NODE would still win", () => {
  const f = fixture();
  try {
    f.put("id", "echo 0");
    f.put("uname", "echo Linux");
    f.put("apt-get", "echo apt-get ran >&2; exit 1");
    f.env.LOOM_NODE = path.join(f.dir, "gone");
    const r = f.run();
    assert.equal(r.status, 2);
    assert.match(
      r.stderr,
      /^LOOM_NODE=.*gone is not Node\.js 18\+, and it wins over any install; fix or unset it\.\n$/,
    );
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check warns when only this shell's environment finds Node", NEEDS_NO_GUI_NODE, () => {
  const f = fixture();
  try {
    f.put("uname", "echo Darwin");
    // A Node on this shell's PATH only; it also reads settings.json for the check.
    f.put("node", `if [ "$1" = --version ]; then echo v22.0.0; else exec "${process.execPath}" "$@"; fi`);
    const settings = (env) => {
      fs.mkdirSync(path.join(f.dir, ".claude"), { recursive: true });
      fs.writeFileSync(path.join(f.dir, ".claude", "settings.json"), JSON.stringify({ env }));
    };
    // Codex: no GUI line, its hooks run through a login shell.
    settings({ LOOM_NODE_SYSTEM_DIRS: "" });
    assert.doesNotMatch(f.run("--check").stdout, /Found only/);
    f.env.CLAUDE_PLUGIN_ROOT = path.join(f.dir, "plugin");
    const shellOnly = f.run("--check");
    assert.equal(shellOnly.status, 0, shellOnly.stderr);
    assert.match(
      shellOnly.stdout,
      /ready: .*\nFound only with this shell's environment: Claude Code .*such as "\/opt\/homebrew\/bin:\/usr\/bin:\/bin:\/usr\/sbin:\/sbin"\.\n$/,
    );
    // Claude Code's settings env reaches a GUI-started agent: a PATH there
    // counts; LOOM_NODE does not, since its hooks run the node on PATH.
    settings({ LOOM_NODE_SYSTEM_DIRS: "", LOOM_NODE: path.join(f.bin, "node") });
    assert.match(f.run("--check").stdout, /Found only/);
    settings({ LOOM_NODE_SYSTEM_DIRS: "", PATH: f.bin });
    assert.doesNotMatch(f.run("--check").stdout, /Found only/);
    // The Dock check itself needs nothing but Node on the settings PATH.
    const onlyNode = path.join(f.dir, "only-node");
    fs.mkdirSync(onlyNode);
    fs.copyFileSync(path.join(f.bin, "node"), path.join(onlyNode, "node"));
    fs.chmodSync(path.join(onlyNode, "node"), 0o755);
    settings({ LOOM_NODE_SYSTEM_DIRS: "", PATH: onlyNode });
    assert.doesNotMatch(f.run("--check").stdout, /Found only/);
    // A key that is no variable name is not passed on to the GUI run.
    settings({ LOOM_NODE_SYSTEM_DIRS: "", PATH: f.bin, "two\nlines": "x", "": "y" });
    assert.doesNotMatch(f.run("--check").stdout, /Found only/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check applies the settings of the directory Claude Code started in", NEEDS_NO_GUI_NODE, () => {
  const f = fixture();
  try {
    f.put("uname", "echo Darwin");
    f.put("node", `if [ "$1" = --version ]; then echo v22.0.0; else exec "${process.execPath}" "$@"; fi`);
    const write = (dir, name, env) => {
      fs.mkdirSync(dir, { recursive: true });
      fs.writeFileSync(path.join(dir, name), JSON.stringify({ env }));
    };
    write(path.join(f.dir, ".claude"), "settings.json", { LOOM_NODE_SYSTEM_DIRS: "" });
    f.env.CLAUDE_PLUGIN_ROOT = path.join(f.dir, "plugin");
    // Non-ASCII: Claude Code names its transcript folder per UTF-16 unit.
    const project = path.join(f.dir, "répo");
    const elsewhere = path.join(f.dir, "other");
    fs.mkdirSync(elsewhere);
    // A PATH in the project's settings.local.json reaches the hooks there only.
    write(path.join(project, ".claude"), "settings.local.json", { PATH: f.bin });
    const at = (cwd) => spawnSync("/bin/sh", [helper, "--check"], { encoding: "utf8", env: f.env, cwd }).stdout;
    assert.doesNotMatch(at(project), /Found only/);
    assert.match(at(elsewhere), /Found only/);
    // A later file wins: the project's settings.json under its settings.local.json.
    write(path.join(project, ".claude"), "settings.json", { PATH: "/nowhere" });
    assert.doesNotMatch(at(project), /Found only/);
    // Started in the home directory, the fix names the user's own settings.json.
    write(path.join(f.dir, ".claude"), "settings.json", { LOOM_NODE_SYSTEM_DIRS: "", PATH: "/nowhere" });
    const home = at(f.dir);
    assert.ok(home.includes(`env block of ${path.join(f.dir, ".claude", "settings.json")} to`), home);
    // Started there, its settings.local.json applies.
    write(path.join(f.dir, ".claude"), "settings.local.json", { PATH: f.bin });
    assert.doesNotMatch(at(f.dir), /Found only/);
    // A project's settings.json wins over the user's settings.json.
    write(path.join(f.dir, ".claude"), "settings.json", { LOOM_NODE_SYSTEM_DIRS: "", PATH: f.bin });
    write(path.join(elsewhere, ".claude"), "settings.json", { PATH: "/nowhere" });
    assert.match(at(elsewhere), /Found only/);
    // The Bash tool moved into a subdirectory: the start directory is the one
    // that holds this session's transcript.
    const sub = path.join(project, "server");
    write(path.join(sub, ".claude"), "settings.json", { PATH: "/nowhere" });
    const found = at(sub);
    assert.match(found, /Found only/);
    assert.ok(found.includes(`env block of ${fs.realpathSync(sub)}/.claude/settings.local.json to`), found);
    f.env.CLAUDE_CODE_SESSION_ID = "s-1";
    const slug = fs.realpathSync(project).replace(/[^A-Za-z0-9]/g, "-");
    fs.mkdirSync(path.join(f.dir, ".claude", "projects", slug), { recursive: true });
    fs.writeFileSync(path.join(f.dir, ".claude", "projects", slug, "s-1.jsonl"), "");
    assert.doesNotMatch(at(sub), /Found only/);
    // The managed settings win over every file, and only an administrator
    // changes them.
    write(path.join(f.dir, "managed", "managed-settings.d"), "10-path.json", { PATH: "/nowhere" });
    assert.match(at(sub), /Found only.*managed-settings\.d\/10-path\.json.*ask whoever sets them/);
    // A later drop-in wins; a hidden one is skipped.
    const dropIns = path.join(f.dir, "managed", "managed-settings.d");
    write(dropIns, "20-path.json", { PATH: f.bin });
    write(dropIns, ".30-path.json", { PATH: "/nowhere" });
    assert.doesNotMatch(at(sub), /Found only/);
    fs.rmSync(path.join(dropIns, "20-path.json"));
    if (process.platform === "darwin") {
      // An MDM profile setting a key outranks the managed files.
      fs.mkdirSync(path.join(f.dir, "mdm"));
      const plist = path.join(f.dir, "mdm", "com.anthropic.claudecode.plist");
      fs.writeFileSync(plist, JSON.stringify({ env: { PATH: f.bin } }));
      spawnSync("/usr/bin/plutil", ["-convert", "xml1", plist]);
      assert.doesNotMatch(at(sub), /Found only/);
    }
    // A session started in the root directory is found there too. With the
    // managed settings gone, the start directory decides: found, the root has
    // no settings, so the PATH in the user's settings.json applies; missed,
    // the subdirectory's /nowhere applies.
    fs.rmSync(path.join(f.dir, "managed"), { recursive: true, force: true });
    fs.rmSync(path.join(f.dir, "mdm"), { recursive: true, force: true });
    fs.rmSync(path.join(f.dir, ".claude", "projects", slug), { recursive: true });
    fs.mkdirSync(path.join(f.dir, ".claude", "projects", "-"));
    fs.writeFileSync(path.join(f.dir, ".claude", "projects", "-", "s-1.jsonl"), "");
    assert.doesNotMatch(at(sub), /Found only/);
    // Moved outside the start directory's tree: the directory the transcript
    // records decides, here the project, whose settings.local.json PATH has Node.
    fs.rmSync(path.join(f.dir, ".claude", "projects", "-"), { recursive: true });
    const transcript = path.join(f.dir, ".claude", "projects", slug, "s-1.jsonl");
    fs.mkdirSync(path.dirname(transcript));
    fs.writeFileSync(transcript, "");
    assert.match(at(elsewhere), /Found only/);
    fs.writeFileSync(transcript, `${JSON.stringify({ type: "user", cwd: fs.realpathSync(project) })}\n`);
    assert.doesNotMatch(at(elsewhere), /Found only/);
    // The server-managed settings outrank every other file.
    const remote = path.join(f.dir, ".claude", "remote-settings.json");
    fs.writeFileSync(remote, JSON.stringify({ env: { PATH: "/nowhere" } }));
    assert.match(at(project), /Found only.*remote-settings\.json.*ask whoever sets them/);
    // The top admin source decides whether the others apply.
    write(path.join(f.dir, "managed", "managed-settings.d"), "10-path.json", { PATH: "/nowhere" });
    fs.writeFileSync(remote, JSON.stringify({ managedSourcesBehavior: "first-wins", env: { OTHER: "x" } }));
    assert.doesNotMatch(at(project), /Found only/);
    fs.writeFileSync(remote, JSON.stringify({ env: { OTHER: "x" } }));
    assert.doesNotMatch(at(project), /Found only/); // without managedSourcesBehavior, first-wins
    fs.writeFileSync(remote, JSON.stringify({ managedSourcesBehavior: "merge", env: { OTHER: "x" } }));
    assert.match(at(project), /Found only.*managed-settings\.d\/10-path\.json/);
    // Merged, a higher source wins per key.
    fs.writeFileSync(remote, JSON.stringify({ managedSourcesBehavior: "merge", env: { PATH: f.bin } }));
    assert.doesNotMatch(at(project), /Found only/);
    fs.rmSync(remote);
    fs.rmSync(path.join(f.dir, "managed"), { recursive: true });
    if (process.platform === "darwin") {
      // The user's configuration profile wins over the machine's.
      const profile = (...dirs) => {
        const file = path.join(f.dir, "mdm", ...dirs, "com.anthropic.claudecode.plist");
        fs.mkdirSync(path.dirname(file), { recursive: true });
        return file;
      };
      const plist = (file, env) => {
        fs.writeFileSync(file, JSON.stringify({ env }));
        spawnSync("/usr/bin/plutil", ["-convert", "xml1", file]);
      };
      plist(profile(), { PATH: "/nowhere" });
      assert.match(at(project), /Found only/);
      plist(profile(os.userInfo().username), { PATH: f.bin });
      assert.doesNotMatch(at(project), /Found only/);
      // A top source of control keys still decides: merged, the drop-in's PATH applies.
      fs.writeFileSync(remote, JSON.stringify({ managedSourcesBehavior: "merge" }));
      plist(profile(), { OTHER: "x" });
      plist(profile(os.userInfo().username), { OTHER: "x" });
      write(path.join(f.dir, "managed", "managed-settings.d"), "10-path.json", { PATH: "/nowhere" });
      assert.match(at(project), /Found only.*managed-settings\.d\/10-path\.json/);
    }
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check under Claude Code judges the node on PATH, not the launcher's pick", () => {
  const f = fixture();
  try {
    f.put("uname", "echo Linux");
    f.put("node", "echo v16.20.2");
    // A version manager's Node 22 behind it: the launcher would pick that one.
    const nvm = path.join(f.dir, ".nvm", "versions", "node", "v22.1.0", "bin");
    fs.mkdirSync(nvm, { recursive: true });
    fs.writeFileSync(path.join(nvm, "node"), "#!/bin/sh\necho v22.1.0\n", { mode: 0o755 });
    assert.equal(f.run("--check").status, 0, "the launcher finds it for Codex");
    f.env.CLAUDE_PLUGIN_ROOT = path.join(f.dir, "plugin");
    const r = f.run("--check");
    assert.equal(r.status, 1);
    assert.match(
      r.stderr,
      /^loom: the first `node` on this PATH, .*node \(v16\.20\.2\), is not Node\.js 18\+; Claude Code's hooks run that one\.\n$/,
    );
    // The installer does not take the launcher's pick as done either.
    f.put("id", "echo 1000");
    const install = f.run();
    assert.equal(install.status, 2);
    assert.match(install.stderr, /needs root or passwordless sudo/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("under Claude Code an fnm per-shell node is named by the directory it points at", () => {
  const f = fixture();
  try {
    f.put("uname", "echo Linux");
    const real = path.join(f.dir, "fnm", "node-versions", "v22.1.0", "installation");
    fs.mkdirSync(path.join(real, "bin"), { recursive: true });
    fs.writeFileSync(path.join(real, "bin", "node"), "#!/bin/sh\necho v22.1.0\n", { mode: 0o755 });
    const link = path.join(f.dir, "fnm_multishells", "123_456");
    fs.mkdirSync(path.dirname(link));
    fs.symlinkSync(real, link);
    f.env.PATH = `${path.join(link, "bin")}:${f.bin}`;
    f.env.CLAUDE_PLUGIN_ROOT = path.join(f.dir, "plugin");
    const r = f.run("--check");
    assert.equal(r.status, 0, r.stderr);
    const resolved = path.join(fs.realpathSync(real), "bin", "node");
    assert.equal(r.stdout, `Loom hook runtime ready: ${resolved} (v22.1.0)\n`);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("after an install that leaves no Node 18+, the helper names what it found, per client", () => {
  const f = fixture();
  try {
    f.put("uname", "echo Linux");
    f.put("id", "echo 0");
    // The package manager installs an old Node, as an old Alpine's does.
    fs.symlinkSync(whichSync("chmod"), path.join(f.bin, "chmod"));
    f.put("apk", `printf '#!/bin/sh\\necho v16.20.2\\n' > "$TEST_BIN/node"; chmod +x "$TEST_BIN/node"`);
    const codex = f.run();
    assert.equal(codex.status, 2);
    assert.match(codex.stderr, /the first Node found, .*node \(v16\.20\.2\), is older/);
    fs.rmSync(path.join(f.bin, "node"));
    f.env.CLAUDE_PLUGIN_ROOT = path.join(f.dir, "plugin");
    const claude = f.run();
    assert.equal(claude.status, 2);
    assert.match(claude.stderr, /first `node` on this PATH, .*node \(v16\.20\.2\), is not Node\.js 18\+/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

// The helper and its launcher copied to where a client installs the plugin.
function installAt(root) {
  const scripts = path.join(root, "skills", "loom-status", "scripts");
  fs.mkdirSync(scripts, { recursive: true });
  fs.mkdirSync(path.join(root, "bin"));
  fs.copyFileSync(helper, path.join(scripts, "ensure-node.sh"));
  fs.copyFileSync(path.join(here, "..", "bin", "loom-node"), path.join(root, "bin", "loom-node"));
  return path.join(scripts, "ensure-node.sh");
}

test("loom-status Node check knows Claude Code by where it is installed", NEEDS_NO_GUI_NODE, () => {
  const f = fixture();
  try {
    f.put("uname", "echo Darwin");
    f.put("node", `if [ "$1" = --version ]; then echo v22.0.0; else exec "${process.execPath}" "$@"; fi`);
    const settings = (dir, env) => {
      fs.mkdirSync(dir, { recursive: true });
      fs.writeFileSync(path.join(dir, "settings.json"), JSON.stringify({ env }));
    };
    settings(path.join(f.dir, ".claude"), { LOOM_NODE_SYSTEM_DIRS: "" });
    const installed = installAt(path.join(f.dir, ".claude", "plugins", "cache", "loom", "loom", "1.2.7"));
    assert.match(f.runAt(installed, "--check").stdout, /Found only with this shell's environment: Claude Code/);
    // A custom config directory: its settings.json is the one Claude Code reads.
    f.env.CLAUDE_CONFIG_DIR = path.join(f.dir, "claude config");
    settings(f.env.CLAUDE_CONFIG_DIR, { LOOM_NODE_SYSTEM_DIRS: "" });
    const custom = installAt(path.join(f.env.CLAUDE_CONFIG_DIR, "plugins", "cache", "loom", "loom", "1.2.7"));
    const r = f.runAt(custom, "--check");
    assert.match(r.stdout, /Found only with this shell's environment: Claude Code/);
    assert.ok(
      r.stdout.includes(`env block of ${path.join(f.env.CLAUDE_CONFIG_DIR, "settings.json")} to the whole search path`),
      r.stdout,
    );
    settings(f.env.CLAUDE_CONFIG_DIR, { LOOM_NODE_SYSTEM_DIRS: "", PATH: f.bin });
    assert.doesNotMatch(f.runAt(custom, "--check").stdout, /Found only/);
    // The server-managed settings are cached there too.
    const remote = path.join(f.env.CLAUDE_CONFIG_DIR, "remote-settings.json");
    fs.writeFileSync(remote, JSON.stringify({ env: { PATH: "/nowhere" } }));
    assert.match(f.runAt(custom, "--check").stdout, /Found only.*remote-settings\.json/);
    fs.rmSync(remote);
    // A Linux desktop session's PATH is not the bare system one: no warning.
    settings(f.env.CLAUDE_CONFIG_DIR, { LOOM_NODE_SYSTEM_DIRS: "" });
    f.put("uname", "echo Linux");
    const linux = f.runAt(custom, "--check");
    assert.equal(linux.status, 0, linux.stderr);
    assert.doesNotMatch(linux.stdout, /Found only/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

test("loom-status Node check under Codex warns when the header helper's environment finds no Node", () => {
  const f = fixture();
  try {
    f.put("uname", "echo Linux");
    const elsewhere = path.join(f.dir, "elsewhere");
    fs.mkdirSync(elsewhere);
    fs.writeFileSync(path.join(elsewhere, "node"), "#!/bin/sh\necho v22.0.0\n", { mode: 0o755 });
    f.env.LOOM_NODE = path.join(elsewhere, "node");
    const r = f.run("--check");
    assert.equal(r.status, 0, r.stderr);
    assert.match(
      r.stdout,
      /ready: .*\nThe MCP header helper, which Codex runs without LOOM_NODE .*PATH Codex starts with\.\n$/,
    );
    f.env.PATH = `${f.bin}:${elsewhere}`;
    assert.doesNotMatch(f.run("--check").stdout, /header helper/);
  } finally {
    fs.rmSync(f.dir, { recursive: true, force: true });
  }
});

nodeTest(
  "on Windows the helper names no installer, and a Claude Code install is known by its backslash path",
  { skip: !WINDOWS },
  () => {
    const sh = path.join(process.env.ProgramFiles || "C:\\Program Files", "Git", "bin", "sh.exe");
    const dir = fs.mkdtempSync(path.join(os.tmpdir(), "loom-node-bootstrap-"));
    try {
      // No APPDATA or LOCALAPPDATA: the launcher's Windows install directories
      // are not searched, so only PATH can supply a Node.
      const env = (PATH) => hostEnv({ PATH, HOME: dir, TMPDIR: dir, PROGRAMFILES: dir, LOOM_NODE_SYSTEM_DIRS: "" });
      const ready = spawnSync(sh, [helper, "--check"], { encoding: "utf8", env: env(process.env.PATH) });
      assert.equal(ready.status, 0, ready.stderr);
      assert.match(ready.stdout, /^Loom hook runtime ready: /);
      const noNode = process.env.PATH.split(path.delimiter)
        .filter((d) => !fs.existsSync(path.join(d, "node.exe")))
        .join(path.delimiter);
      const r = spawnSync(sh, [helper], { encoding: "utf8", env: env(noNode) });
      assert.equal(r.status, 2, r.stderr);
      assert.match(r.stderr, /No installer for this OS; install Node\.js 18\+ on PATH\./);
      // Installed where Claude Code puts it, run by its backslash path: the check
      // judges the node on PATH, though LOOM_NODE gives the launcher one.
      const installed = installAt(path.join(dir, ".claude", "plugins", "cache", "loom", "loom", "1.2.21"));
      assert.ok(installed.includes("\\"), installed);
      const claude = spawnSync(sh, [installed, "--check"], {
        encoding: "utf8",
        env: { ...env(noNode), LOOM_NODE: process.execPath },
      });
      assert.equal(claude.status, 1, claude.stdout);
      assert.match(claude.stderr, /^loom: no `node` on this PATH; Claude Code's hooks run the first one there\.\n$/);
    } finally {
      fs.rmSync(dir, { recursive: true, force: true });
    }
  },
);
