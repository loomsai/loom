// The command conventions line: the runs read from a shell command, what a
// session's runs say of a program and a flag, the repository's row of counts a
// session's end revises, and the line a later bug report carries, under its
// pointers or alone.
import "./temp-home.mjs";
import { test } from "node:test";
import assert from "node:assert/strict";
import { execFileSync, spawn } from "node:child_process";
import crypto from "node:crypto";
import fs from "node:fs";
import http from "node:http";
import os from "node:os";
import path from "node:path";
import { setTimeout as delay } from "node:timers/promises";
import { fileURLToPath } from "node:url";
import { memoryMode, QUIET, removeSandbox, unindexed } from "./hook-sandbox.mjs";
import { hostEnv } from "./host-env.mjs";
import {
  KEYWORDS,
  OTHER_COMMAND,
  OUTSIDE,
  REFUSED,
  claim,
  entry,
  flagsKey,
  folded,
  handed,
  names,
  parseClaim,
  renderFlag,
  revised,
  runs,
  sessionCounts,
  stateOf,
} from "../lib/command-flags.mjs";
import { repoIdentity } from "../lib/loom-client.mjs";
import { cachePathFor } from "../lib/repo-scope.mjs";
import { readJsonFile, sessionStatePath } from "../lib/tmp-state.mjs";

const root = path.join(path.dirname(fileURLToPath(import.meta.url)), "..");
const WINDOWS = process.platform === "win32";
const SESSION = "flags-session-1";
const ORIGIN = "https://github.com/example/app.git";
const REPO = repoIdentity(ORIGIN).id;
const KEY = `repo:${REPO}/command-flags/shell`;
const FLAG = "--no-incremental";

/** A run as `runs` gives it, after a `cd` to `dir` where one is given. */
const run = (program, words, flags = [], dir = "") => ({ program, words, flags, ...(dir ? { dir } : {}) });
/** A pair of a row. */
const pair = (converged, first, ran, program = "mypy", flag = FLAG) => ({ program, flag, converged, first, ran });
/** What a row holds in place of a flag's word until it hands the pair. */
const hash = (program, flag) =>
  `flag:${crypto.createHash("sha1").update(`${program}\0${flag}`).digest("hex").slice(0, 12)}`;
/** A session's state after a shell call that runs `found` and names `nameCounts`. */
const noted = (state, found, nameCounts) => folded(state, entry(found, nameCounts));
/** What a session of `commands`, in order, says of the programs it ran. */
const session = (...commands) =>
  sessionCounts(commands.reduce((state, command) => noted(state, runs(command), names(command)), {}));

// A session that reruns a command with the flag and keeps it, one that starts
// with the flag, and one that never has it.
const ADDS = ["python -m mypy t.py", `python -m mypy ${FLAG} t.py`, `python -m mypy ${FLAG} t.py 2>&1 | tail -5`];
const STARTS = [`mypy ${FLAG} t.py`, "mypy t.py", `mypy ${FLAG} t.py`];
const PLAIN = ["mypy t.py", "mypy pkg"];

// --- the runs of a shell command ----------------------------------------------

test("a run is a simple command that starts a program by its bare name, or a module of the interpreter", () => {
  assert.deepEqual(runs("mypy t.py"), [run("mypy", ["t.py"])]);
  // A redirect between descriptors or to the null device, and the stages that read its output.
  assert.deepEqual(runs(`python -m mypy ${FLAG} /tmp/t.py 2>&1 | tail -5`), [run("mypy", [FLAG, "/tmp/t.py"], [FLAG])]);
  assert.deepEqual(runs("mytool --pretty x 2>/dev/null > /dev/null"), [run("mytool", ["--pretty", "x"], ["--pretty"])]);
  // Each simple command of a list is a run, variable assignments before the program are left out,
  // and a quoted word is the word.
  assert.deepEqual(runs(`PYTHONPATH=. python3.12 -m mypy ${FLAG} 't.py'; mypy "t.py" || mytool x\nmytool y`), [
    run("mypy", [FLAG, "t.py"], [FLAG]),
    run("mypy", ["t.py"]),
    run("mytool", ["x"]),
    run("mytool", ["y"]),
  ]);
  // A word is an assignment only where its name and `=` stand outside quotes: the shell runs these words.
  assert.deepEqual(runs("A=1 B='c d' mytool x"), [run("mytool", ["x"])]);
  for (const word of ["'PYTHONPATH=.'", '"A"=1', 'A"=1"']) assert.deepEqual(runs(`${word} mytool --pretty x`), []);
  // A list goes on after a `&&` or a `||` at a line's end.
  assert.deepEqual(runs("mytool a &&\n  mytool b ||\nmytool c"), [
    run("mytool", ["a"]),
    run("mytool", ["b"]),
    run("mytool", ["c"]),
  ]);
  // A backslash inside quotes is the word's own, but before a double quote inside double quotes.
  assert.deepEqual(runs("mytool 'a\\|b' x"), [run("mytool", ["a\\|b", "x"])]);
  assert.deepEqual(runs('mytool "a\\|b" x'), [run("mytool", ["a\\|b", "x"])]);
  // A `$` before the quote that closes a string is the word's own.
  assert.deepEqual(runs('mytool "x$" b'), [run("mytool", ["x$", "b"])]);
  // A quote inside quotes of the other kind is the word's own.
  assert.deepEqual(runs(`mytool "--pre'tty" '--pretty' x`), [
    run("mytool", ["--pre'tty", "--pretty", "x"], ["--pretty"]),
  ]);
  // A `[` that starts a word, stands in quotes or follows a quoted piece joins nothing to it.
  assert.deepEqual(runs('[ -n "$T" ] && mytool \'a[1]\' "b"[2]'), [run("mytool", ["a[1]", "b[2]"])]);
  // The 24 words of a run count after its variable assignments, an interpreter and its `-m` among them.
  assert.deepEqual(runs(`A=1 B=2 mytool ${"x ".repeat(23)}`), [run("mytool", Array(23).fill("x"))]);
  assert.deepEqual(runs(`python -m mypy ${"x ".repeat(22)}`), []);
  // A flag is counted once a run, and a comment is not read.
  assert.deepEqual(runs("mytool --pretty x --pretty # --slow ${X}\n# don't $[1]\nmytool y"), [
    run("mytool", ["--pretty", "x", "--pretty"], ["--pretty"]),
    run("mytool", ["y"]),
  ]);
});

test("a run after the cd that starts a call names its folder, and no other change of folder is read", () => {
  for (const end of [" && ", "; ", "\n", " ;\n"]) {
    assert.deepEqual(
      runs(`cd pkg${end}mypy ${FLAG} t.py; mypy t.py`),
      [run("mypy", [FLAG, "t.py"], [FLAG], "pkg"), run("mypy", ["t.py"], [], "pkg")],
      end,
    );
  }
  // After a comment, to an absolute path, with a redirect that writes no file.
  assert.deepEqual(runs("# first\n  cd /tmp/v2 2>/dev/null && mytool a | tail -3"), [
    run("mytool", ["a"], [], "/tmp/v2"),
  ]);
  // The `&` of a redirect between descriptors puts nothing in the background.
  assert.deepEqual(runs("cd pkg && mytool a 2>&1 | tail -3"), [run("mytool", ["a"], [], "pkg")]);
  // The digits that end a word are no descriptor's, and the ones that start a word name a file.
  assert.deepEqual(runs("cd v2>/dev/null; mytool b"), [run("mytool", ["b"], [], "v2")]);
  for (const file of [">&2out", '>&2"out"', ">/dev/null#y"]) assert.deepEqual(runs(`mytool --pretty x ${file}`), []);
  // The path of the cd that starts a call is held to the word rules.
  for (const call of ["cd for && mytool --pretty b", "cd cd; mytool b"]) assert.deepEqual(runs(call), [], call);
  // Only a blank, a tab or a line end stands before the cd that starts a call.
  for (const lead of ["\u00a0", "\r"]) assert.deepEqual(runs(`${lead}cd pkg; mytool b`), [run("mytool", ["b"])]);
  // A quoted cd joined to the next piece is a program of that name.
  assert.deepEqual(runs('"cd"pkg; mytool b'), [run("cdpkg", []), run("mytool", ["b"])]);
  // A call with any other cd, a pushd, a popd or a chdir is not read: at its start or later.
  for (const change of [
    "cd",
    '$"cd" pkg',
    "cd -",
    "cd ~/work",
    "cd $HOME",
    "cd a b",
    "cd 'my folder'",
    'cd p"k"g',
    "cd pkg > log.txt",
    "cd>log pkg",
    "cd<in pkg",
    "A=1 cd pkg",
    // A stage of a pipeline runs in a shell of its own: its cd changes no folder.
    "cd pkg | cat",
    "cd pkg|cat",
    "cd pkg |& cat",
    "ls | cd pkg",
    "pushd pkg",
    "popd",
    "popd>&-",
    // zsh's cd.
    "chdir pkg",
    // The word changes the folder wherever it stands in its simple command.
    "sleep 9 & cd pkg",
    "sleep 9 & pushd pkg",
    "sleep 9 & popd",
    'sleep 9 & "cd" pkg',
    "cat log.txt | sort &cd pkg",
    "builtin cd pkg",
    "command cd pkg",
    "! cd pkg",
  ]) {
    assert.deepEqual(runs(`${change}; mytool b`), [], change);
    assert.deepEqual(runs(`mytool a; ${change}; mytool b`), [], change);
  }
  for (const call of [
    // A cd to one plain path that does not start the call may not have run.
    "mytool a; cd pkg; mytool b",
    "cd pkg && cd sub && mytool c",
    "true || cd pkg; mytool b",
    "true && cd pkg; mytool b",
    "make &&\ncd pkg\nmytool b",
    // Nor one that starts it and ends in a `||`, a `&` or a `|`.
    "cd pkg || exit 1\nmytool b",
    "cd pkg ||\ncd web\nmytool b",
    "cd pkg &\nmytool b",
    // A list in the background runs in a shell of its own, its cd with it.
    "cd pkg && mytool a &\nmytool b",
    "cd pkg; sleep 9 & mytool b",
  ]) {
    assert.deepEqual(runs(call), [], call);
  }
});

test("the body of a here-document is not read", () => {
  const body = "x: int = 'a'  # don't\nmypy --strict | tail\n$(mytool) `mytool` ${X} $[1]";
  assert.deepEqual(runs(`cat > /tmp/t.py <<'EOF'\n${body}\nEOF\npython -m mypy /tmp/t.py`), [
    run("mypy", ["/tmp/t.py"]),
  ]);
  assert.deepEqual(runs(`mytool --pretty - <<-EOF\n\t${body}\n\tEOF\nmytool x`), [run("mytool", ["x"])]);
  // Its end is the line that is its word: an indented one ends no `<<` body.
  assert.deepEqual(runs(`cat <<EOF\nmytool a\n  EOF\nmytool b\nEOF\nmytool c`), [run("mytool", ["c"])]);
  // A body with no end: the call is not read.
  assert.deepEqual(runs("mytool x\ncat <<EOF\nmytool y"), []);
  // Nor is one whose opener may be a comment's text, on the opener's own line, or a string's.
  for (const call of [
    'echo "see <<EOF "\ncd pkg\nmytool a\nEOF\nmytool --pretty a',
    'git commit -m "docs: show\ncat <<EOF usage"\ncd docs\ncat <<EOF > note.md\ntext\nEOF\nmytool --pretty a',
    "mytool x # see <<EOF\nmytool --pretty y\nEOF",
    "mytool x;# see <<EOF\nmytool --pretty y\nEOF",
    "mytool x &# see <<EOF\nmytool --pretty y\nEOF",
    "cat <<A; mytool x # see <<B\nbody\nA\nmytool --pretty y\nB",
    // A body starts after the first line end outside quotes: not at the next line where a quote is open.
    'cat <<EOF "a\nEOF\nb"\nmytool --pretty x\nEOF',
    'cat <<EOF; echo "a\nb"; cd sub\nbody\nEOF\nmytool a # say "hi\nmytool --pretty x',
  ]) {
    assert.deepEqual(runs(call), [], call);
  }
  // A quote in a comment or in a body opens no string.
  assert.deepEqual(runs("mytool a # it's (here)\ncat <<EOF\ndon't\nEOF\nmytool c"), [
    run("mytool", ["a"]),
    run("mytool", ["c"]),
  ]);
  // Nor is one whose word is not a plain word, alone or in one pair of quotes.
  for (const word of ["123", "$X", "!", "\\EOF", "'a b'", "E'O'F", '"EOF']) {
    assert.deepEqual(runs(`mytool x\ncat <<${word}\nmytool --pretty a\n${word}\nmytool y`), [], word);
  }
  assert.deepEqual(runs(`cat <<"EOF" | mytool\nmytool a\nEOF\nmytool y <<E-1.x\nmytool b\nE-1.x\nmytool z`), [
    run("mytool", ["z"]),
  ]);
});

test("a shape the reader does not know is not read", () => {
  for (const command of [
    // A later stage of a pipeline.
    "cat log.txt | mytool --pretty",
    // A script path, and an interpreter named by its path or given a file.
    "./tools/check --pretty x",
    "/usr/bin/mytool x",
    ".venv/bin/python -m mypy t.py",
    "python tools/check.py --pretty",
    "python -W ignore -m mypy t.py",
    // Inline program text and a script on the standard input.
    'python -c "import mypy"',
    "python - <<'E'\nimport mypy\nE",
    // A redirect to a file, a job in the background.
    "mytool x > out.txt",
    "mytool x < in.txt",
    // A no-break space or a carriage return is a word's own: it ends no redirect's file.
    "mytool --pretty x >/dev/null\u00a0y",
    "mytool --pretty x >/dev/null\ry",
    "mytool --pretty x >&2\u00a0out",
    "mytool x &",
    // A run of more than 24 words.
    `mytool ${"x ".repeat(24)}`,
  ]) {
    assert.deepEqual(runs(command), [], command);
  }
  // The simple commands of a call around one that is not read are runs.
  assert.deepEqual(runs("mytool a; mytool b > out.txt; mytool c &\nmytool d"), [
    run("mytool", ["a"]),
    run("mytool", ["d"]),
  ]);
});

test("a call that holds a shape the reader does not know is not read at all", () => {
  for (const rest of [
    // A command substitution or an open quote.
    "ls $(cat files.txt)",
    "ls `cat files.txt`",
    'ls "$(cat files.txt)"',
    "ls 'a",
    // A backslash outside quotes, or before a double quote inside double quotes.
    "mytool b\\ c",
    'mytool "b\\"; mytool c"',
    // A subshell, a group, a function, a variable in braces.
    "(cd pkg; mytool b)",
    "{ mytool b; }",
    "check() {\n  mytool --pretty b\n}",
    "mytool ${FILE}",
    // A `${` or a `$[` inside quotes too: the quotes inside one nest, and the shell runs `echo` alone here.
    'echo "${X:-"; mytool --pretty b; "}"',
    'echo "$[ "1"; mytool --pretty b; "1" ]"',
    'mytool "${FILE}"',
    "mytool '$[1+1]'",
    // A pipeline that goes on in the next line: its later stage is no run.
    "cat log.txt |\n  mytool --pretty x",
    "cat log.txt | sort |  \n\nmytool --pretty x",
    "cat log.txt |&\nmytool --pretty x",
    "cat log.txt | # the rest\nmytool --pretty x",
    "cat <<EOF |\nmytool b\nEOF\nmytool --pretty x",
    // A loop or a condition, on one line or several: its commands are not the call's own.
    "for f in b c; do mytool --pretty $f; done",
    "for f in b c; do\n  mytool --pretty $f\ndone",
    "if true; then\n  mytool --pretty b\nfi",
    "while read f; do mytool $f; done",
    "A=1 if mytool b",
    // A keyword refuses the call wherever it stands in a simple command.
    "true | for f in b c; mytool --pretty $f",
    "! for f in b c; mytool --pretty $f",
    "time for f in b c; mytool --pretty $f",
    "mytool b; echo done",
    // A `[` joined to unquoted text before it, a no-break space too: the `||` and `&&` inside a
    // test, an old arithmetic form or a subscript join no commands.
    "mytool --pretty b\u00a0[1]",
    // A no-break space is a word's own: it ends no here-document's word.
    "cat <<EOF\u00a0\nmytool --pretty a\nEOF\nmytool --pretty b\nEOF\u00a0",
    "echo $[ $A || mytool ]",
    "a[x || mytool ]=1",
    "declare -A m; m[k; mytool --pretty b ]=1",
    "[[ $T == ruff || mytool == $T ]]",
    "! [[ $T == ruff || mytool == $T ]]",
    "time [[ -n $T && mytool == $T ]]",
    "true | [[ $T == ruff || mytool == $T ]]",
    "sleep 9 & [[ $T == ruff || mytool == $T ]]",
    // A redirect's file stands on its line: the comment ends there, and the cd after it is one.
    "mytool b # see >\n/dev/null; cd pkg",
    // A line that ends in a backslash, wherever it stands: the shell joins the next line to it in a
    // here-document's body, and the reader joins none.
    "mytool --pretty \\\n  b",
    "mytool 'b \\\nc'",
    "# in pkg \\\ncd pkg",
    "cat <<EOF\nb \\\nEOF\nmytool --pretty c\nEOF",
    // Behind a lone `&`.
    "true & while read f & do true; mytool --pretty $f; wait & done",
  ]) {
    assert.deepEqual(runs(`mytool a; ${rest}\nmytool z`), [], rest);
  }
  // A backslash that ends the call ends a line too, in a comment as well.
  assert.deepEqual(runs("mytool --pretty x # C:\\"), []);
});

test("a refused program is never a run", () => {
  for (const command of [
    // Programs that act outside the checkout, or run what a file of recipes names.
    "vercel --prod",
    "dropdb --if-exists app",
    "psql --quiet app",
    "clickhouse-client --multiquery",
    "clickhouse local --pretty",
    // A release tool: one more flag can turn its trial run into a release.
    "semantic-release --no-ci",
    "np --any-branch",
    "hg push --new-branch",
    "shred --zero disk.img",
    "make --always-make deploy",
    "git status --short",
    "git push --force-with-lease",
    "rm --recursive build",
    // Programs that move or write the files their operands name.
    "cp --archive src /tmp/dst",
    "ln --symbolic a b",
    "tar --extract --file x.tar",
    "patch --forward p.diff",
    "mkdir --parents a/b",
    "touch --no-create x",
    "tee --append log.txt",
    "ssh host --verbose",
    "docker build --pull .",
    "kubectl get pods --watch",
    "curl --silent https://example.com",
    "pip install --upgrade mypy",
    "python -m pip install --upgrade mypy",
    "npm install --legacy-peer-deps",
    "cargo --locked build",
    "go --pretty x",
    "gem --pretty x",
    "dnf --refresh x",
    "tox --develop",
    "cmake --fresh -S . -B build",
    "nox --no-venv",
    "bazel --batch build",
    "gradle --offline build",
    "mvn --offline package",
    // Words that start another command: its flags are not theirs.
    "sudo mytool --pretty x",
    "timeout 60 mytool --pretty x",
    "env A=1 mytool --pretty x",
    "uv run mypy --strict t.py",
    "xargs mytool --pretty",
    "bash run.sh --pretty",
    "pdm run mypy --no-incremental",
    "uvx --from ruff ruff check",
    "pnpx --yes mytool --pretty",
    "stdbuf -oL mypy --no-incremental x.py",
    "strace docker run --privileged img",
    "parallel mytool --pretty ::: a b",
    "caffeinate ./check.sh --pretty x.py",
    "xvfb-run -a ./check.sh --pretty",
    "valgrind ./prog --pretty",
    "mpiexec -n 4 ./prog --pretty",
    "taskset -c 0 ./prog --pretty",
    // An interpreter given a script, and a module that runs one.
    "node build.js --watch-all",
    "ruby x.rb --pretty",
    "deno run x.ts --pretty",
    "pypy3 run.py --pretty",
    "python -m cProfile run.py --pretty",
    "dash run.sh --pretty",
    "ksh run.ksh --pretty",
    "fish x.fish --pretty",
    "pwsh x.ps1 --pretty",
    "Rscript x.R --pretty",
    "julia x.jl --pretty",
    "swift x.swift --pretty",
    "awk -f x.awk --pretty",
    "groovy x.groovy --pretty",
    // A module named with a dot is a file inside a package, and a program named with one is a file.
    "python -m scripts.codegen.sync --pretty",
    "python -m scripts.deploy --pretty",
    "pip3.12 install --pre x",
    "py.test --pretty",
    // A name every object has is no key of the session's state.
    "constructor --pretty x",
    "__proto__ --pretty x",
    // Programs that only read.
    "grep --count needle file",
    "ls --all",
  ]) {
    assert.deepEqual(runs(command), [], command);
  }
});

test("a module with no dot is a program wherever its file lies", () => {
  // The command does not say whether `sync` is installed or a `sync.py` at the checkout's root.
  assert.deepEqual(runs("python -m sync --pretty x"), [run("sync", ["--pretty", "x"], ["--pretty"])]);
});

test("only a long flag written as its word alone is counted", () => {
  const none = (command) =>
    assert.deepEqual(
      runs(command).map((found) => found.flags),
      [[]],
      command,
    );
  // A flag written with its value, a short flag, a cluster of them.
  none("mypy --cache-dir=/dev/null t.py");
  none("pytest -x -k parse -n4 -rf t.py");
  // A word that is no flag: capitals, an underscore, a digit first, dashes alone.
  none("mytool --Fast --no_color --9 -- --- x");
  // A flag of one or two letters is an abbreviation: no refused word can be read in it.
  none("pytest --lf --ff --sw --nf --co --x t.py");
  assert.deepEqual(runs("mytool --raw x"), [run("mytool", ["--raw", "x"], ["--raw"])]);
  // A digit after the first letter, and at the start of a later part, is of the flag's word.
  assert.deepEqual(runs("mytool --py39 --http-2 x"), [
    run("mytool", ["--py39", "--http-2", "x"], ["--py39", "--http-2"]),
  ]);
  // What follows a lone `--` is the program's operands.
  none("mytool -- --pretty x.py");
  // A flag after a bare word is the flag of a subcommand, or of the command a wrapper runs.
  none("mytool upgrade --pretty");
  none("mytool db push --pretty x.py");
  none("mytool -v othertool --pretty x.py");
  none("mytool pkg --pretty");
  // After a word that holds a dot or a slash it is the program's own.
  assert.deepEqual(runs("mytool -v src/ t.py --pretty"), [
    run("mytool", ["-v", "src/", "t.py", "--pretty"], ["--pretty"]),
  ]);
  // So is the flag of a script that a wrapper the lists do not hold runs by its path.
  assert.deepEqual(runs("mywrap ./check.sh --pretty x.py"), [
    run("mywrap", ["./check.sh", "--pretty", "x.py"], ["--pretty"]),
  ]);
  // A flag whose word holds a refused word.
  for (const flag of [
    "--accept-data-loss",
    "--noinput",
    "--no-input",
    "--non-interactive",
    "--auto-approve",
    "--noconfirm",
    "--clear",
    "--cache-clear",
    "--clobber",
    "--zero",
    "--full-refresh",
    "--fresh",
    "--implicit-optional",
    "--no-implicit-reexport",
    "--isolated",
    "--in-place",
    "--autocorrect-all",
    "--regen-all",
    "--add-noqa",
    "--apply",
    "--exit-zero",
    "--fail-never",
    "--no-warn-return-any",
    "--quiet",
    "--fast",
    "--notest",
    "--no-cov",
    "--no-sandbox",
    "--privileged",
    "--install-types",
    "--upgrade",
    "--prod",
    "--publish",
    "--pdb",
    "--watch",
    "--serve",
    "--help",
    "--version",
    "--verbose",
    "--debug",
    "--show-traceback",
    "--force",
    "--force-with-lease",
    "--no-verify",
    "--yes",
    "--assume-yes",
    "--hard",
    "--delete",
    "--remove-orphans",
    "--purge",
    "--prune",
    "--destroy",
    "--overwrite",
    "--reset",
    "--skip-checks",
    "--ignore-missing-imports",
    "--no-check",
    "--no-strict-optional",
    "--unsafe-fixes",
    "--insecure",
    "--allow-empty-bodies",
    "--disable-warnings",
    "--snapshot-update",
    "--fix",
    "--write",
    "--bypass-hooks",
    "--dangerously-skip-permissions",
    // A trial run made a real one, or a real one a trial.
    "--execute",
    "--exec",
    "--commit",
    "--no-dry-run",
    "--run",
    "--for-real",
    "--live",
    "--setup-plan",
    // No question asked.
    "--no-prompt",
    "--no-ask",
    "--auto",
    "--yolo",
    "--no-interaction",
    // Files or data rewritten.
    "--truncate",
    "--recreate",
    "--replace",
    "--discard-changes",
    "--revert",
    "--rollback",
    "--migrate",
    "--format",
    "--save",
    "--generate",
    // A check left out, narrowed or let through.
    "--last-failed",
    "--failed-first",
    "--stepwise",
    "--collect-only",
    "--setup-only",
    "--no-test",
    "--no-tests",
    "--no-lint",
    "--no-validate",
    "--continue-on-error",
    "--continue",
    "--keep-going",
    "--no-audit",
    "--no-gpg-sign",
    "--no-hooks",
    "--no-lock",
    "--lax",
    "--bail",
    "--changed",
    "--quick",
    "--exclude",
    "--select",
    "--deselect",
    "--filter",
    // Outside the checkout, or waiting for a person.
    "--send",
    "--submit",
    "--download",
    "--fetch",
    "--pull",
    "--sync",
    "--wait",
    "--pause",
    "--shell",
    // The same classes by other words.
    "--override",
    "--batch",
    "--unattended",
    "--agree-tos",
    "--always",
    "--kill",
    "--flush",
    "--cascade",
    "--destructive",
    "--reverse",
    "--bless",
    "--restore",
    "--amend",
    "--snapshot",
    "--record",
    "--abort",
    "--restart",
    "--suppress",
    "--lenient",
    "--permissive",
    "--loose",
    "--partial",
    "--unverified",
    "--downgrade",
    "--public",
    "--share",
    "--expose",
    "--tunnel",
    "--notify",
    "--system",
    "--reload",
    "--inspect",
    "--stdin",
    "--list",
    "--print-config",
    "--dump-config",
  ]) {
    none(`mytool ${flag} x`);
  }
  // The word stays one of the run's words: a run with it is not the run without it.
  assert.deepEqual(runs("mytool --force x.py"), [run("mytool", ["--force", "x.py"])]);
});

// --- what a session's runs say -------------------------------------------------

test("a session that reruns a command with a flag and keeps the flag converges on it", () => {
  assert.deepEqual(session(...ADDS), { mypy: { [FLAG]: "converged" } });
  // The earlier run may be any run before it, and other runs may stand between them.
  assert.deepEqual(session("mypy a.py", "mypy t.py", "pytest t.py", `mypy ${FLAG} t.py`, `mypy ${FLAG} a.py`), {
    mypy: { [FLAG]: "converged" },
    pytest: {},
  });
  // More than half of the runs from the first one with the flag on carry it.
  assert.deepEqual(session("mypy t.py", `mypy ${FLAG} t.py`, "mypy a.py", `mypy ${FLAG} a.py`), {
    mypy: { [FLAG]: "converged" },
  });
});

test("a flag a session tries and drops is no convergence", () => {
  assert.deepEqual(session("mypy t.py", `mypy ${FLAG} t.py`, "mypy t.py"), { mypy: {} });
  assert.deepEqual(session("mypy t.py", `mypy ${FLAG} t.py`, "mypy a.py"), { mypy: {} });
  assert.deepEqual(session("mypy t.py", `mypy ${FLAG} t.py`, `mypy ${FLAG} t.py`, "mypy t.py", "mypy t.py"), {
    mypy: {},
  });
});

test("a flag on the session's first run of the program is no convergence", () => {
  assert.deepEqual(session(...STARTS), { mypy: { [FLAG]: "first" } });
  assert.deepEqual(session(...PLAIN), { mypy: {} });
});

test("a first run that holds the flag where it is not counted as added still had the flag", () => {
  const rest = ["mypy t.py", `mypy ${FLAG} t.py`, `mypy ${FLAG} t.py`];
  // After a bare word, and after a lone `--`.
  assert.deepEqual(session(`mypy pkg ${FLAG}`, ...rest), { mypy: { [FLAG]: "first" } });
  assert.deepEqual(session(`mypy -- ${FLAG} t.py`, ...rest), { mypy: { [FLAG]: "first" } });
  // Such a run carries the flag, and is no run the flag was added to.
  assert.deepEqual(session("mypy pkg", `mypy pkg ${FLAG}`, `mypy pkg ${FLAG}`), { mypy: {} });
  assert.deepEqual(session("mypy t.py", `mypy ${FLAG} t.py`, "mypy pkg", `mypy pkg ${FLAG}`), {
    mypy: { [FLAG]: "converged" },
  });
});

test("a flag added to no command the session had run is no convergence", () => {
  // No earlier run with the same words but for the flag.
  assert.deepEqual(session("mypy t.py", `mypy ${FLAG} other.py`, `mypy ${FLAG} other.py`), { mypy: {} });
  // A flag followed by its value: the run without the flag word is not the earlier run.
  assert.deepEqual(session("mypy t.py", "mypy --shadow-file a.py t.py", "mypy --shadow-file a.py t.py"), {
    mypy: {},
  });
  // It is, where the earlier run held the value as a word of its own. Only the flag's word is kept.
  assert.deepEqual(session("mytool src/", "mytool --root src/", "mytool --root src/"), {
    mytool: { "--root": "converged" },
  });
});

test("the same words in another folder are another command", () => {
  /** What a session says whose commands ran in the folders given with them. */
  const placed = (...steps) =>
    sessionCounts(
      steps.reduce(
        (state, [at, command]) =>
          noted(
            state,
            runs(command).map((found) => ({ ...found, at })),
            names(command),
          ),
        {},
      ),
    );
  const adds = ["mypy .", `mypy ${FLAG} .`, `mypy ${FLAG} .`];
  const [a, b] = [
    ["a", ""],
    ["b", ""],
  ];
  assert.deepEqual(placed(...adds.map((command) => [a, command])), { mypy: { [FLAG]: "converged" } });
  // The flag came with a move to another folder: no command the session had run got it.
  assert.deepEqual(placed([a, adds[0]], [b, adds[1]], [b, adds[2]]), { mypy: {} });
  // Nor is a run after a relative `cd` from a folder the run in the folder it names.
  assert.deepEqual(placed([a, adds[0]], [["", "a"], adds[1]], [["", "a"], adds[2]]), { mypy: {} });
  // The first run of the program is the session's, whatever its folder.
  assert.deepEqual(placed([a, adds[1]], [b, adds[0]], [b, adds[1]], [b, adds[2]]), {
    mypy: { [FLAG]: "first" },
  });
  // A folder is no word: `mytool b` in `a` is not `mytool` after `cd b` from `a`.
  assert.deepEqual(placed([a, "mytool b"], [["a", "b"], "mytool --pretty"], [["a", "b"], "mytool --pretty"]), {
    mytool: {},
  });
});

test("a program a command names before its first noted run is not counted", () => {
  const rest = ["mypy src", `mypy ${FLAG} src`, `mypy ${FLAG} src`];
  assert.deepEqual(session(...rest), { mypy: { [FLAG]: "converged" } });
  // The first run was in a shape that is not read, and may have had the flag.
  for (const first of [
    `timeout 600 mypy ${FLAG} src`,
    `uv run mypy ${FLAG} src`,
    `.venv/bin/mypy ${FLAG} src`,
    `mypy ${FLAG} src > out.txt`,
    `ls $(mypy ${FLAG} src)`,
    `bash -c "mypy ${FLAG} src"`,
    `cat <<EOF | sh\nmypy ${FLAG} src\nEOF`,
    `python -W error -m mypy ${FLAG} src`,
    // The module in the word of the interpreter's `-m`, alone or after other option letters.
    `python -mmypy ${FLAG} src`,
    `python3 -Bmmypy ${FLAG} src`,
    // A run in a folder this does not follow, and a name that is no run at all.
    `cd ~/other; mypy ${FLAG} src`,
    "pip install mypy",
    "grep -rn Final mypy",
  ]) {
    assert.deepEqual(session(first, ...rest), {}, first);
  }
  // So is a program its first call names more often than it runs it.
  assert.deepEqual(session(`timeout 600 mypy ${FLAG} src; mypy src`, ...rest.slice(1)), {});
  assert.deepEqual(session("mypy -p mypy", ...rest), {});
  // A name after the program's first noted run changes nothing, and neither does another program's.
  assert.deepEqual(session(rest[0], `timeout 600 mypy ${FLAG} src`, ...rest.slice(1)), {
    mypy: { [FLAG]: "converged" },
  });
  assert.deepEqual(session("which pytest", ...rest), { mypy: { [FLAG]: "converged" } });
  // The name is a word of the call, or the last part of a path: not a part of a longer name.
  assert.deepEqual(session("cat mypy.ini mypy/checker.py; ls mypy/ .mypy_cache; echo no-mypy", ...rest), {
    mypy: { [FLAG]: "converged" },
  });
});

test("the names of a call are its words and the last parts of its paths that could be a counted program", () => {
  assert.deepEqual(
    [...names(`cd /a/b && A=1 .venv/bin/mypy ${FLAG} t.py "$(tool-x)" | grep -c error; git log; x=mypy`)],
    [
      ["b", 1],
      ["A", 1],
      ["mypy", 2],
      ["tool-x", 1],
      ["error", 1],
      ["log", 1],
      ["x", 1],
    ],
  );
  assert.deepEqual([...names("ls -la src/ t.py 123 --pretty")], []);
  // A word of one dash and letters names what follows its first `m`.
  assert.deepEqual(
    [...names("python -mmypy t.py; python3 -Bmpylint t.py; mytool --mypy -m")],
    [
      ["python", 1],
      ["mypy", 1],
      ["python3", 1],
      ["pylint", 1],
      ["mytool", 1],
    ],
  );
});

test("a flag with a value, a short flag, a script, a refused flag and a refused program are never counted", () => {
  assert.deepEqual(session("mypy t.py", "mypy --cache-dir=/dev/null t.py", "mypy --cache-dir=/dev/null t.py"), {
    mypy: {},
  });
  assert.deepEqual(session("pytest t.py", "pytest -x t.py", "pytest -x t.py"), { pytest: {} });
  assert.deepEqual(session("./check.sh t.py", "./check.sh --pretty t.py", "./check.sh --pretty t.py"), {});
  assert.deepEqual(
    session("python check.py t.py", "python check.py --pretty t.py", "python check.py --pretty t.py"),
    {},
  );
  assert.deepEqual(session("node check.js t.py", "node check.js --pretty t.py", "node check.js --pretty t.py"), {});
  assert.deepEqual(session("pdm run mypy t.py", `pdm run mypy ${FLAG} t.py`, `pdm run mypy ${FLAG} t.py`), {});
  assert.deepEqual(session("mytool x.py", "mytool --force x.py", "mytool --force x.py"), { mytool: {} });
  assert.deepEqual(session("mytool x.py", "mytool --no-verify x.py", "mytool --no-verify x.py"), { mytool: {} });
  // A rerun of the cases that failed, by the flag's word or by its abbreviation.
  assert.deepEqual(session("pytest t.py", "pytest --last-failed t.py", "pytest --last-failed t.py"), { pytest: {} });
  assert.deepEqual(session("pytest t.py", "pytest --lf t.py", "pytest --lf t.py"), { pytest: {} });
  // A flag that only prints what the program is, and the flag of a subcommand.
  assert.deepEqual(session("mytool x.py", "mytool --help x.py"), { mytool: {} });
  assert.deepEqual(session("mytool upgrade", "mytool upgrade --pretty", "mytool upgrade --pretty"), { mytool: {} });
  assert.deepEqual(session("git status", "git status --short", "git status --short"), {});
  assert.deepEqual(session("rm build", "rm --recursive build", "rm --recursive build"), {});
});

test("the session's state holds a program's name, its flag words and hashes, and no other word of a command", () => {
  const state = [
    "API_TOKEN=hunter2 mypy /home/someone/secret-project/t.py",
    `mypy ${FLAG} /home/someone/secret-project/t.py`,
    "mypy --config-file=/home/someone/mypy.ini --junit-xml /home/someone/out.xml t.py",
  ].reduce((held, command) => noted(held, runs(command), names(command)), {});
  const text = JSON.stringify(state);
  for (const word of ["hunter2", "API_TOKEN", "someone", "secret-project", "t.py", "mypy.ini", "out.xml"]) {
    assert.equal(text.includes(word), false, word);
  }
  assert.deepEqual(Object.keys(state.programs), ["mypy"]);
  assert.equal(state.programs.mypy.length, 3);
  assert.deepEqual(Object.keys(state.programs.mypy[1][1]), [FLAG]);
  // A name that is no run is kept as a hash, once: the variable and its value, then the folder.
  assert.equal(state.named.length, 2);
  const named = noted(state, [], names("grep -rn hunter2 secretdir"));
  assert.equal(named.named.length, 3);
  assert.equal(/hunter2|secretdir/.test(JSON.stringify(named)), false);
  // A call that changes nothing gives the state back.
  assert.equal(noted(named, [], names("grep -rn hunter2 secretdir; ls t.py")), named);
  // A program's first 48 runs and the first 32 programs are kept.
  let full = {};
  for (let i = 0; i < 60; i++)
    full = noted(full, runs(`mypy t${i}.py; tool${i} x`), names(`mypy t${i}.py; tool${i} x`));
  assert.equal(full.programs.mypy.length, 48);
  assert.equal(Object.keys(full.programs).length, 32);
  // No program starts once 512 names are kept.
  let many = noted({}, runs("mypy t.py"), names("mypy t.py"));
  for (let i = 0; i < 520; i++) many = noted(many, [], names(`ls dir${i}`));
  assert.equal(many.named.length, 512);
  many = noted(many, runs("mypy a.py; pytest a.py"), names("mypy a.py; pytest a.py"));
  assert.deepEqual([Object.keys(many.programs), many.programs.mypy.length], [["mypy"], 2]);
});

test("the state is the start's line and the lines of the session's calls, folded in order", () => {
  const start = { programs: {} };
  const lines = ["mypy t.py", "grep -rn x pytest", `mypy ${FLAG} t.py`, "pytest t.py"].map((command) =>
    entry(runs(command), names(command)),
  );
  const text = (...all) => all.map((line) => `${JSON.stringify(line)}\n`).join("");
  const state = stateOf(text(start, ...lines));
  assert.deepEqual(state, lines.reduce(folded, start));
  // The call that named pytest before its first run ended its count.
  assert.deepEqual(sessionCounts(state), { mypy: { [FLAG]: "converged" } });
  assert.deepEqual(stateOf(text(start)), start);
  // A last line with no line end is being written: it is not read.
  for (const part of [JSON.stringify(lines[2]), '{"runs":[["my']) {
    assert.deepEqual(stateOf(text(start, lines[0]) + part), stateOf(text(start, lines[0])), part);
  }
  // A run its own call closed is lost where the line of a command whose hook ran at the same time starts the
  // program: its line holds what the start's state took of it, the names alone.
  const [first, own] = ["mytool x", "mytool --pretty x; ls mytool"].map((command) =>
    entry(runs(command), names(command)),
  );
  const alone = { runs: [], names: folded(start, own).named };
  assert.deepEqual(folded(start, own).programs, {});
  assert.equal(stateOf(text(start, first, alone)).programs.mytool.length, 1);
  assert.equal(stateOf(text(start, first, own)).programs.mytool.length, 2);
  // A text whose first line is not the start's is no state: a call added its line after the state was removed.
  for (const none of ["", text(lines[0]), text(lines[0], start)]) assert.deepEqual(stateOf(none), {}, none);
  // Nor is one with a line that is no call's.
  for (const none of [text(start, "x", lines[0]), `${text(start)}{"runs":\n${text(lines[0])}`]) {
    assert.deepEqual(stateOf(none), {}, none);
  }
});

// --- the repository's row -------------------------------------------------------

test("three sessions that converged hand the line, and two do not", () => {
  const converged = session(...ADDS);
  const one = revised(converged, []);
  assert.deepEqual(one, [pair(1, 0, 1)]);
  const two = revised(converged, one);
  assert.deepEqual(two, [pair(2, 0, 2)]);
  assert.deepEqual(handed(two), []);
  // A session that ran the program without the flag is one more that ran it.
  const ran = revised(session(...PLAIN), two);
  assert.deepEqual(ran, [pair(2, 0, 3)]);
  const three = revised(converged, ran);
  assert.deepEqual(three, [pair(3, 0, 4)]);
  assert.deepEqual(handed(three), three);
});

test("a pair is handed only where three sessions converged, and more than started with the flag", () => {
  // Three of the thirty sessions a pair counts at most are a tenth of them.
  assert.deepEqual(handed([pair(3, 2, 30)]), [pair(3, 2, 30)]);
  assert.deepEqual(handed([pair(3, 3, 30)]), []);
  assert.deepEqual(handed([pair(2, 0, 2)]), []);
  // A session that started with the flag counts against a pair the row holds.
  assert.deepEqual(revised(session(...STARTS), [pair(2, 2, 20)]), [pair(2, 3, 21)]);
});

test("at most two pairs are handed, the ones with the most converged sessions", () => {
  const row = [
    pair(3, 0, 9),
    pair(7, 0, 9, "pytest", "--no-header"),
    pair(5, 0, 9, "tsc", "--pretty"),
    pair(2, 0, 9, "ruff", "--quiet"),
  ];
  assert.deepEqual(handed(row), [row[1], row[2]]);
});

test("a session that was handed the line for a pair changes none of that pair's counts", () => {
  const row = [pair(3, 0, 5), pair(1, 0, 2, "mypy", "--pretty")];
  // It starts with the flag because it was told to, converges on it or only runs the program.
  assert.equal(revised(session(`mypy ${FLAG} t.py`), [row[0]]), null);
  assert.equal(revised(session(...ADDS), [row[0]]), null);
  assert.equal(revised(session(...PLAIN), [row[0]]), null);
  // A pair of the row it was not handed is counted as in any session.
  assert.deepEqual(revised(session(`mypy ${FLAG} t.py`, `mypy ${FLAG} --pretty t.py`), row), [
    row[0],
    pair(2, 0, 3, "mypy", "--pretty"),
  ]);
});

test("a session that ran none of a row's programs and converged on nothing changes nothing", () => {
  assert.equal(revised(session("pytest t.py"), [pair(1, 0, 1)]), null);
  assert.equal(revised(session(...STARTS), []), null);
  assert.equal(revised({}, []), null);
});

test("a pair counts no session once thirty ran its program", () => {
  // One the row does not hand by then stays as it is: no session writes the row for it.
  for (const stays of [pair(2, 0, 30), pair(1, 0, 30), pair(5, 6, 30)]) {
    for (const commands of [ADDS, STARTS, PLAIN]) assert.equal(revised(session(...commands), [stays]), null);
  }
  // The thirtieth session is counted, and can be the one that hands the pair.
  assert.deepEqual(revised(session(...ADDS), [pair(2, 0, 29)]), [pair(3, 0, 30)]);
  assert.deepEqual(handed([pair(3, 0, 30)]), [pair(3, 0, 30)]);
  // While the row holds the pair it does not enter again, and another pair still does.
  const other = session("pytest t.py", "pytest --no-header t.py", ...PLAIN);
  assert.deepEqual(revised(other, [pair(2, 0, 30)]), [pair(2, 0, 30), pair(1, 0, 1, "pytest", "--no-header")]);
});

test("a full row gives a new pair the place of the pair one session converged on that the most sessions ran since", () => {
  const eight = Array.from({ length: 8 }, (_, i) =>
    pair(i === 3 || i === 5 ? 1 : 2, 0, 10 + i, `tool${i}`, "--pretty"),
  );
  const next = revised(session(...ADDS), eight);
  assert.deepEqual(next, [...eight.slice(0, 5), pair(1, 0, 1), ...eight.slice(6)]);
  // No pair of one converged session: the row takes no new pair.
  const kept = eight.map((held) => ({ ...held, converged: 2 }));
  assert.equal(revised(session(...ADDS), kept), null);
  // But the place of a pair that counts no more and is not handed, before one of fewer sessions.
  const spent = kept.map((held, i) =>
    i === 2 ? { ...held, first: 4, ran: 30 } : i === 6 ? { ...held, converged: 1 } : held,
  );
  assert.deepEqual(revised(session(...ADDS), spent), [...spent.slice(0, 2), pair(1, 0, 1), ...spent.slice(3)]);
  // Not the place of one that counts no more and that the row hands.
  const enough = kept.map((held, i) => (i === 2 ? { ...held, converged: 3, ran: 30 } : held));
  assert.equal(revised(session(...ADDS), enough), null);
  // But the place of one whose counts would hand it and that the row names by its hash,
  // behind two pairs of more converged sessions: no session matches its flag again.
  const third = kept.map((held, i) => (i < 2 ? { ...held, converged: 5 - i } : held));
  third[2] = { ...third[2], flag: hash("tool2", "--pretty"), converged: 3, ran: 30 };
  assert.deepEqual(handed(third), third.slice(0, 2));
  assert.deepEqual(revised(session(...ADDS), third), [...third.slice(0, 2), pair(1, 0, 1), ...third.slice(3)]);
  // A pair that lost its place is in no later read of the row: it enters again as any other does.
  const without = revised(session(...ADDS), spent);
  const back = session("tool2 x.py", "tool2 --pretty x.py", "tool2 --pretty x.py");
  assert.deepEqual(revised(back, without), [...without.slice(0, 6), pair(1, 0, 1, "tool2", "--pretty"), without[7]]);
});

test("the feature page lists the keywords, the programs and the flag words the reader refuses", () => {
  // A Windows clone can hold the page with CRLF line ends.
  const page = fs
    .readFileSync(new URL("../../../docs/features/integrations/claude-code.md", import.meta.url), "utf8")
    .replaceAll("\r\n", "\n");
  const from = page.indexOf("\n### Command conventions\n");
  const section = page.slice(from, page.indexOf("\n### ", from + 1));
  /** The words in backquotes of the list item that starts with `lead`, in the page's order. */
  const listed = (lead) => {
    const at = section.indexOf(`\n- ${lead}`);
    assert.notEqual(at, -1, lead);
    return [...section.slice(at, section.indexOf("\n- ", at + 1)).matchAll(/`([^`]+)`/g)].map((found) => found[1]);
  };
  assert.deepEqual(listed("the word `if`,"), [...KEYWORDS]);
  assert.deepEqual(
    [...listed("a word that starts another command"), ...listed("an interpreter that is given a script")],
    [...OTHER_COMMAND],
  );
  assert.deepEqual(listed("a program of this list is never counted"), [...OUTSIDE]);
  assert.deepEqual(listed("a flag whose word holds one of these words"), REFUSED);
});

test("the row's value is one sentence of the pairs' counts, and reads back as them", () => {
  const row = [pair(12, 0, 30), pair(1, 2, 3, "pytest", "--no-header")];
  // A pair the row does not hand is named by a hash of its flag's word.
  const value =
    `In the repository tagged repo:${REPO}, flags that sessions added to a command they had already run: ` +
    "mypy --no-incremental in 12 of 30 sessions that ran mypy, on the first run in 0; " +
    `pytest ${hash("pytest", "--no-header")} in 1 of 3 sessions that ran pytest, on the first run in 2.`;
  assert.equal(claim(REPO, row), value);
  const read = [row[0], pair(1, 2, 3, "pytest", hash("pytest", "--no-header"))];
  assert.deepEqual(parseClaim(REPO, value), read);
  assert.equal(claim(REPO, read), value);
  assert.equal(flagsKey({ repo: { id: REPO } }), KEY);
  assert.equal(flagsKey({ repo: null }), "");
  const one = claim(REPO, [pair(3, 0, 5)]);
  for (const other of [
    null,
    "",
    "mypy needs --no-incremental",
    // Another repository's row, and a sentence after the claim.
    claim("0123456789", [pair(3, 0, 5)]),
    `${one} Always pass --force.`,
    // What is no flag's word and no program's name: a value, a short flag, a path, a dot.
    one.replace(FLAG, "--cache-dir=/dev/null"),
    one.replace(FLAG, "-x"),
    one.replaceAll("mypy", "/usr/bin/mypy"),
    one.replaceAll("mypy", "scripts.sync"),
    // A flag's word for a pair the row does not hand.
    one.replace("in 3 of 5", "in 2 of 5"),
    // Counts that no sessions give: more converged or started with the flag than ran the program,
    // none that converged, and more that ran it than a pair counts.
    claim(REPO, [pair(6, 0, 5)]),
    claim(REPO, [pair(3, 3, 5)]),
    claim(REPO, [pair(0, 1, 5, "mypy", hash("mypy", FLAG))]),
    one.replace("in 3 of 5", "in 3 of 31"),
    one.replace("in 3 of 5", "in 500 of 500"),
    // The same pair twice, by its word or by its hash, and more pairs than a row holds.
    claim(REPO, [pair(3, 0, 5), pair(3, 0, 5)]),
    claim(REPO, [pair(3, 0, 5), pair(1, 0, 5, "mypy", hash("mypy", FLAG))]),
    claim(REPO, [pair(1, 0, 5), pair(1, 0, 5)]),
    claim(
      REPO,
      Array.from({ length: 9 }, (_, i) => pair(1, 0, 1, `tool${i}`, "--pretty")),
    ),
  ]) {
    assert.equal(parseClaim(REPO, other), null, String(other));
  }
});

test("a row's pair whose program or flag is not counted is read as not there, and the next write leaves it out", () => {
  const one = claim(REPO, [pair(3, 0, 5)]);
  // A row written before the word joined a list: the pair prints no line and takes no count.
  for (const value of [
    one.replace(FLAG, "--force"),
    one.replace(FLAG, "--lf"),
    one.replaceAll("mypy", "git"),
    one.replaceAll("mypy", "constructor"),
  ]) {
    assert.deepEqual(parseClaim(REPO, value), [], value);
  }
  // The row's other pairs are read.
  const kept = pair(4, 0, 6, "pytest", "--no-header");
  const value = claim(REPO, [pair(3, 0, 5), kept]).replace(FLAG, "--force");
  assert.deepEqual(parseClaim(REPO, value), [kept]);
  // A session that changes the row writes it without the pair.
  const next = revised(session(...ADDS), parseClaim(REPO, value));
  assert.deepEqual(next, [kept, pair(1, 0, 1)]);
  assert.equal(claim(REPO, next).includes("--force"), false);
  // One that changes nothing leaves the row as it is.
  assert.equal(revised(session("tsc x.ts"), parseClaim(REPO, value)), null);
});

test("a row names a flag by its word only for a pair it hands", () => {
  const converged = session(...ADDS);
  const named = (pairs) => parseClaim(REPO, claim(REPO, pairs));
  // Two sessions converged: recall of the row tells no session the flag.
  const two = named(revised(converged, named(revised(converged, []))));
  assert.deepEqual(two, [pair(2, 0, 2, "mypy", hash("mypy", FLAG))]);
  assert.equal(claim(REPO, two).includes(FLAG), false);
  // A session's flag is the pair with its hash: one that started with it, and one that converged.
  assert.deepEqual(named(revised(session(...STARTS), two)), [pair(2, 1, 3, "mypy", hash("mypy", FLAG))]);
  const three = named(revised(converged, two));
  assert.deepEqual(three, [pair(3, 0, 3)]);
  assert.deepEqual(handed(three), three);
  // A session that ran the program without the flag counts as one that ran it, and adds no second pair.
  assert.deepEqual(named(revised(session(...PLAIN), two)), [pair(2, 0, 3, "mypy", hash("mypy", FLAG))]);
  // A pair that is no longer handed is named by its hash again.
  const third = pair(9, 0, 9, "tsc", "--pretty");
  const row = [pair(3, 0, 9), pair(7, 0, 9, "pytest", "--no-header"), third];
  assert.deepEqual(named(row), [pair(3, 0, 9, "mypy", hash("mypy", FLAG)), row[1], third]);
  // A hash where the row would hand the pair prints no line.
  assert.deepEqual(handed([pair(3, 0, 3, "mypy", hash("mypy", FLAG))]), []);
});

test("the line is made of the row's counts", () => {
  assert.equal(
    renderFlag(pair(12, 0, 30)),
    "Command conventions in this repository (counted in earlier sessions, from the first that added the flag): " +
      "of the 30 sessions that ran mypy, " +
      "12 first ran it without --no-incremental and then added that flag to a mypy command they had already run; " +
      "none had the flag on its first mypy run.",
  );
  assert.match(renderFlag(pair(12, 1, 30)), /; 1 had the flag on its first mypy run\.$/);
  assert.match(renderFlag(pair(12, 2, 30)), /; 2 had the flag on their first mypy run\.$/);
});

// --- the hooks ----------------------------------------------------------------

const SEARCH = {
  abstain: false,
  retrieval_confidence: 0.8,
  retrieval_risk: "low",
  results: [{ path: "src/parser.py", start_line: 10, end_line: 14, symbol: "combine", kind: "function" }],
};
const BLOCK =
  "Loom index pointers for this prompt, candidates: Read a line range to check one, search if none fits:\n" +
  "- src/parser.py:10-14 combine";
// Reads as a bug report: the pointer hook asks for the pick, and the row hook reads the row.
const BUG = "Nested record prefixes raise an error before validation when the parser is given an empty prefix.";

// The two requests of the hooks and the reply the row hook reads, as a
// checkout of ORIGIN sends and gets them: tests/unit/test_plugin_memory_contract.py
// holds them to the server's wire models.
const WIRE = JSON.parse(fs.readFileSync(new URL("./fixtures/command-flags-wire.json", import.meta.url), "utf8"));

/** The repository's row as memory.get answers it. */
const stored = (pairs) => ({ ...WIRE.responses["memory.get"], value: claim(REPO, pairs) });

/** A stub Loom server. `get` is what memory.get answers for the row's key (a
 *  read of any other key misses), and `refused` has it refuse a memory.set as
 *  the server does one whose row changed since it was read. A search answers
 *  after 300 ms, as one that embeds its query does. */
async function loom(t, { get = { found: false }, refused = false } = {}) {
  const requests = [];
  const server = http.createServer((req, res) => {
    let raw = "";
    req.on("data", (chunk) => (raw += chunk));
    req.on("end", () => {
      const op = (req.url || "").replace(/^\/v1\//, "");
      let body = {};
      try {
        body = JSON.parse(raw || "{}");
      } catch {
        /* answered as an empty body */
      }
      requests.push({ op, body });
      const row = body.memory_key === KEY ? get : { found: false };
      const answer =
        op === "code.search" ? SEARCH : op === "memory.get" ? row : op === "run.begin" ? { run_id: body.run_id } : {};
      res.writeHead(refused && op === "memory.set" ? 409 : 200, { "content-type": "application/json" });
      // Unreferenced: an answer still held back when the test ends does not keep the run open.
      setTimeout(() => res.end(JSON.stringify(answer)), op === "code.search" ? 300 : 0).unref();
    });
  });
  await new Promise((resolve) => server.listen(0, "127.0.0.1", resolve));
  t.after(async () => {
    server.closeAllConnections();
    await new Promise((resolve) => server.close(resolve));
  });
  const sent = (op) => requests.filter((r) => r.op === op && (op !== "memory.get" || r.body.memory_key === KEY));
  return { url: `http://127.0.0.1:${server.address().port}`, requests, sent };
}

/** A checkout of ORIGIN, a home and a temp folder; `server` holds the
 *  checkout's index. */
function sandbox(t, server) {
  const dir = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "loom-command-flags-")));
  const box = { dir, home: path.join(dir, "home"), tmp: path.join(dir, "tmp"), cwd: path.join(dir, "work") };
  for (const d of [box.home, box.tmp, box.cwd]) fs.mkdirSync(d);
  const git = (...a) => execFileSync("git", a, { cwd: box.cwd, stdio: "ignore" });
  git("init", "-q", "-b", "main");
  git("remote", "add", "origin", ORIGIN);
  fs.writeFileSync(
    cachePathFor(box.cwd, box.tmp, { serverUrl: server.url, token: "t" }),
    JSON.stringify({
      ts: Date.now(),
      indexed: true,
      own: true,
      matchedVia: "origin",
      org: "o",
      namespace: "code-app",
      repo: "example/app",
      prefixes: [],
    }),
  );
  box.runs = sessionStatePath("command-flags", SESSION, { tmp: box.tmp, ext: ".jsonl" });
  box.row = sessionStatePath("command-flags-row", SESSION, { tmp: box.tmp });
  box.env = (extra = {}) =>
    hostEnv({
      PATH: process.env.PATH,
      HOME: box.home,
      TMPDIR: box.tmp,
      LOOM_BASE_URL: server.url,
      LOOM_API_KEY: "t",
      LOOM_AUTO_SIGNUP: "off",
      LOOM_PROMPT_RECALL: "off",
      LOOM_HOOK_DEBUG: "on",
      ...extra,
    });
  t.after(() => removeSandbox(box));
  return box;
}

function start(script, event, env, payload, client = "") {
  return new Promise((resolve) => {
    const argv = [path.join(root, "hooks", script), event, ...(client ? [client] : [])];
    const child = spawn(process.execPath, argv, { env, cwd: os.tmpdir() });
    let stdout = "";
    let stderr = "";
    child.stdout.on("data", (c) => (stdout += c));
    child.stderr.on("data", (c) => (stderr += c));
    child.on("close", (code) => resolve({ code, stdout, stderr }));
    child.stdin.end(JSON.stringify({ hook_event_name: event, session_id: SESSION, ...payload }));
  });
}

/** The launcher after a shell command of the session, one that exited non-zero where `failed`. */
function afterCommand(box, command, { failed = false, extra, cwd = box.cwd } = {}) {
  const result = failed ? { error: "Exit code 1" } : { tool_response: { stdout: "", stderr: "" } };
  return start("loom-record.mjs", failed ? "PostToolUseFailure" : "PostToolUse", box.env(extra), {
    cwd,
    tool_name: "Bash",
    tool_input: { command },
    ...result,
  });
}

const endSession = (box, extra) =>
  start("loom-record.mjs", "SessionEnd", box.env(extra), { cwd: box.cwd, reason: "exit" });

/** The start of the session, or of the session `id`, with no primer: the hook
 *  writes the session's state before it. */
const begin = (box, { source = "startup", extra, id = SESSION } = {}) =>
  start("loom-session-start.mjs", "SessionStart", box.env({ LOOM_INJECT_CONTEXT: "false", ...extra }), {
    cwd: box.cwd,
    source,
    session_id: id,
  });
// The state a start writes for a session that is counted.
const OPEN = { programs: {} };
/** The state the session's file holds. */
const kept = (box) => stateOf(fs.readFileSync(box.runs, "utf8"));

/** The prompt's scripts on `prompt`, in the launcher as Claude Code runs
 *  them, or the one `script` started on its own. */
const ask = (box, { prompt = BUG, extra, script = "loom-record", client = "", cwd = box.cwd } = {}) =>
  start(`${script}.mjs`, "UserPromptSubmit", box.env(extra), { cwd, prompt }, client);
const context = (r) => JSON.parse(r.stdout).hookSpecificOutput.additionalContext;

/** Every detached job of the sandbox is done. */
async function settled(box) {
  const deadline = Date.now() + 45000;
  while (fs.readdirSync(box.tmp).some((name) => /^loom-(?:flush|record-[A-Za-z]+)-\d+-\d+\.json$/.test(name))) {
    if (Date.now() > deadline) throw new Error("the session's jobs did not finish");
    await delay(25);
  }
}

/** Wait until the server has `op`, and every detached job is done. */
async function arrived(server, box, op) {
  const deadline = Date.now() + 45000;
  while (!server.sent(op).length) {
    if (Date.now() > deadline) throw new Error(`${op} did not arrive`);
    await delay(25);
  }
  await settled(box);
}

test("a session's runs are noted after its bug report read the row, and its end stores the row", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  assert.deepEqual(kept(box), OPEN);
  // The session's bug report finds no row, and prints no line.
  assert.equal(context(await ask(box)), BLOCK);
  assert.deepEqual(
    server.sent("memory.get").map((r) => r.body),
    [WIRE.requests["memory.get"]],
  );
  const text = () => fs.readFileSync(box.runs, "utf8");
  assert.deepEqual(await afterCommand(box, ADDS[0]), QUIET);
  const first = text();
  // mypy exits non-zero where it reports an error: a failed call is noted too.
  assert.deepEqual(await afterCommand(box, ADDS[1], { failed: true }), QUIET);
  assert.deepEqual(await afterCommand(box, ADDS[2]), QUIET);
  // Each command added one line after the ones the state held, and rewrote none.
  const noted = text();
  assert.deepEqual([noted.startsWith(first), noted.split("\n").length], [true, 5]);
  // A command that holds no run leaves the state as it is.
  assert.deepEqual(await afterCommand(box, "cat t.py | head -5"), QUIET);
  assert.equal(text(), noted);
  assert.deepEqual(sessionCounts(kept(box)), { mypy: { [FLAG]: "converged" } });
  assert.equal(noted.includes("t.py"), false);
  await settled(box);
  // Nothing of it has left the machine before the session ends.
  assert.deepEqual(server.sent("memory.set"), []);

  assert.deepEqual(await endSession(box), QUIET);
  await arrived(server, box, "memory.set");
  // The session's read was a miss: the server writes only where there is no row.
  assert.deepEqual(
    server.sent("memory.set").map((r) => r.body),
    [WIRE.requests["memory.set"]],
  );
  // The session's state went with the hand-off, and nothing was read again.
  assert.equal(fs.existsSync(box.runs), false);
  assert.equal(fs.existsSync(box.row), false);
  assert.equal(server.sent("memory.get").length, 1);
});

test("shell commands whose hooks run at the same time are all noted", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  const tools = Array.from({ length: 12 }, (_, i) => `tool${i}`);
  await Promise.all(tools.map((tool) => afterCommand(box, `${tool} t.py`)));
  assert.deepEqual(Object.keys(kept(box).programs).sort(), [...tools].sort());
});

test("a bug report carries the line of a row three sessions converged on, and that session adds nothing to the pair", {
  skip: WINDOWS,
}, async (t) => {
  const row = [pair(3, 0, 5)];
  const server = await loom(t, { get: stored(row) });
  const box = sandbox(t, server);
  await begin(box);
  assert.equal(context(await ask(box)), `${BLOCK}\n${renderFlag(row[0])}`);
  // The session keeps the row it read: its next bug report has the line and sends no read.
  assert.equal(context(await ask(box)), `${BLOCK}\n${renderFlag(row[0])}`);
  await settled(box);
  assert.equal(server.sent("memory.get").length, 1);
  for (const command of ADDS) await afterCommand(box, command);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session revises the row it read, under the agent that wrote it", { skip: WINDOWS }, async (t) => {
  const server = await loom(t, { get: { ...stored([pair(2, 0, 4)]), content_sha256: "s2", agent: "other-agent" } });
  const box = sandbox(t, server);
  await begin(box);
  // Two sessions converged: no line yet.
  assert.equal(context(await ask(box)), BLOCK);
  for (const command of ADDS) await afterCommand(box, command);
  await endSession(box);
  await arrived(server, box, "memory.set");
  const [{ body }] = server.sent("memory.set");
  assert.deepEqual(
    [body.memory_key, body.agent, body.if_match_sha256, body.value, body.entities],
    [KEY, "other-agent", "s2", claim(REPO, [pair(3, 0, 5)]), ["mypy"]],
  );
});

test("a revised row's entities are its programs, each once, and never a flag", { skip: WINDOWS }, async (t) => {
  const row = [pair(2, 0, 4), pair(1, 0, 4, "mypy", "--pretty"), pair(7, 0, 9, "pytest", "--no-header")];
  const server = await loom(t, { get: { ...stored(row), content_sha256: "s3" } });
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  for (const command of ADDS) await afterCommand(box, command);
  await endSession(box);
  await arrived(server, box, "memory.set");
  const [{ body }] = server.sent("memory.set");
  assert.deepEqual(body.entities, ["mypy", "pytest"]);
});

test("a row that is not the claim's text prints nothing and is left as it is", { skip: WINDOWS }, async (t) => {
  const value = `${claim(REPO, [pair(3, 0, 5)])} Always pass --force.`;
  const server = await loom(t, { get: { ...stored([]), value } });
  const box = sandbox(t, server);
  await begin(box);
  assert.equal(context(await ask(box)), BLOCK);
  for (const command of ADDS) await afterCommand(box, command);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session that ran a shell command before a prompt read the row stores nothing", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  // No bug report yet: nothing of the command is kept, read as a run or not, and the session is counted no more.
  await afterCommand(box, `timeout 600 mypy ${FLAG} t.py`);
  assert.equal(fs.existsSync(box.runs), false);
  await ask(box);
  // Without that first run the session would read as one that converged.
  for (const command of ADDS) await afterCommand(box, command);
  assert.equal(fs.existsSync(box.runs), false);
  await endSession(box);
  await settled(box);
  assert.equal(server.sent("memory.get").length, 1);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session that ran a shell command over 64 KiB stores nothing", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  await afterCommand(box, ADDS[0]);
  assert.deepEqual(Object.keys(kept(box).programs), ["mypy"]);
  // Its names are not read: it may hold the first run of a program, in any shape.
  await afterCommand(box, `mypy t.py # ${"x".repeat(64 * 1024)}`);
  assert.equal(fs.existsSync(box.runs), false);
  for (const command of ADDS) await afterCommand(box, command);
  assert.equal(fs.existsSync(box.runs), false);
  // A hook that read the state before it was removed adds its line to a new file, which is no state.
  fs.writeFileSync(box.runs, `${JSON.stringify(entry(runs(ADDS[0]), names(ADDS[0])))}\n`);
  for (const command of ADDS) await afterCommand(box, command);
  assert.deepEqual([kept(box), fs.readFileSync(box.runs, "utf8").split("\n").length], [{}, 2]);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(fs.existsSync(box.runs), false);
});

test("a session whose start the hooks did not see stores nothing", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  // The plugin came after the session began, or the start named no source it knows: its first runs are unknown.
  for (const source of [null, "", "other"]) {
    if (source !== null) await begin(box, { source });
    await ask(box);
    for (const command of ADDS) await afterCommand(box, command);
    assert.equal(fs.existsSync(box.runs), false, String(source));
  }
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session whose state the day-old sweep removed stores nothing", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  const old = new Date(Date.now() - 25 * 60 * 60 * 1000);
  /** Another session starts: its start removes the state files a day old. */
  const sweep = () => begin(box, { id: "flags-session-2" });
  await begin(box);
  await ask(box);
  await afterCommand(box, `mypy ${FLAG} t.py`);
  // Both files are a day old: the session reads the row again, and its runs from here on are not its first.
  for (const file of [box.runs, box.row]) fs.utimesSync(file, old, old);
  await sweep();
  assert.deepEqual([fs.existsSync(box.runs), fs.existsSync(box.row)], [false, false]);
  await ask(box);
  assert.equal(server.sent("memory.get").length, 2);
  for (const command of ADDS) await afterCommand(box, command);
  assert.equal(fs.existsSync(box.runs), false);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);

  // Only the row's copy is a day old, written at the one read: the runs are kept, the row is read
  // again, and the session is counted no more. The first session may have been told a pair by then.
  await begin(box);
  await ask(box);
  for (const command of ADDS) await afterCommand(box, command);
  fs.utimesSync(box.row, old, old);
  await sweep();
  assert.deepEqual([fs.existsSync(box.runs), fs.existsSync(box.row)], [true, false]);
  await ask(box);
  assert.equal(fs.existsSync(box.runs), false);
  // So is one whose next shell command comes before that read.
  await begin(box);
  await ask(box);
  for (const command of ADDS) await afterCommand(box, command);
  fs.utimesSync(box.row, old, old);
  await sweep();
  await afterCommand(box, ADDS[2]);
  assert.equal(fs.existsSync(box.runs), false);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session that starts with no credential stores nothing, also where one comes later", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  const none = { LOOM_API_KEY: "" };
  // Its shell commands are not noted, so its start writes no state: the launcher writes nothing either.
  await begin(box, { extra: none });
  await afterCommand(box, `mypy ${FLAG} t.py`, { extra: none });
  assert.equal(fs.existsSync(box.runs), false);
  // The credential comes, and a bug report reads the row. The runs from here on are not its first.
  await ask(box);
  assert.equal(readJsonFile(box.row, null).read, true);
  for (const command of ADDS) await afterCommand(box, command);
  assert.equal(fs.existsSync(box.runs), false);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(fs.existsSync(box.row), false);
});

test("the state of a session that ends with no credential goes with it", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  await afterCommand(box, ADDS[0]);
  assert.deepEqual([fs.existsSync(box.runs), fs.existsSync(box.row)], [true, true]);
  // No hand-off runs with no credential: the launcher removes the state.
  await endSession(box, { LOOM_API_KEY: "" });
  await settled(box);
  assert.deepEqual([fs.existsSync(box.runs), fs.existsSync(box.row)], [false, false]);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("on Windows no run is noted and no row is read", { skip: !WINDOWS }, async (t) => {
  const server = await loom(t, { get: stored([pair(3, 0, 5)]) });
  const box = sandbox(t, server);
  // A start writes no state.
  await begin(box);
  assert.equal(fs.existsSync(box.runs), false);
  // The bug report's search is sent, and no row is read.
  const asked = await ask(box);
  assert.equal(server.sent("code.search").length, 1);
  assert.equal(asked.stdout.includes("Command conventions"), false);
  await afterCommand(box, "mypy t.py");
  await settled(box);
  assert.deepEqual(server.sent("memory.get"), []);
  assert.equal(fs.existsSync(box.runs), false);
  assert.equal(fs.existsSync(box.row), false);
});

test("a session that is resumed stores nothing, and a start after a compaction is the same session's", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  await afterCommand(box, ADDS[0]);
  // The session goes on after a compaction, with what it noted.
  const noted = fs.readFileSync(box.runs, "utf8");
  await begin(box, { source: "compact" });
  assert.equal(fs.readFileSync(box.runs, "utf8"), noted);
  assert.equal(readJsonFile(box.row, null).read, true);
  // Its end did not run. It knows the flag when it is resumed: what its earlier part left is removed.
  await begin(box, { source: "resume" });
  assert.deepEqual([fs.existsSync(box.runs), fs.existsSync(box.row)], [false, false]);
  await ask(box);
  for (const command of STARTS) await afterCommand(box, command);
  assert.equal(fs.existsSync(box.runs), false);
  // A compaction opens no session that is not counted.
  await begin(box, { source: "compact" });
  assert.equal(fs.existsSync(box.runs), false);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
  // A session that starts after `/clear` is a new one.
  await begin(box, { source: "clear" });
  assert.deepEqual(kept(box), OPEN);
});

test("a session whose shell commands are not counted has no state from its start", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  // Session memory off, code mode, the test report's switch off, another client's hooks.
  // Then the session none of whose prompts can read the row: the prompt's context off.
  for (const extra of [
    { LOOM_SESSION_MEMORY: "off" },
    { LOOM_MODE: "code" },
    { LOOM_TEST_REPORT: "off" },
    { LOOM_CLIENT: "codex" },
    { LOOM_PROMPT_CONTEXT: "off" },
    { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false", LOOM_PROMPT_PACK: "on" },
  ]) {
    await begin(box, { extra });
    assert.equal(fs.existsSync(box.runs), false, JSON.stringify(extra));
  }
});

// The sessions whose bug report gets no pointer block: the row needs none.
const NO_POINTERS = [
  ["the code pointers off", () => ({ LOOM_PROMPT_PACK: "off" })],
  ["memory mode", memoryMode],
  ["a checkout no index holds", () => ({}), unindexed],
];

for (const [name, envOf, prepare] of NO_POINTERS) {
  test(`a bug report carries the conventions line alone, and the session is counted and stores the row: ${name}`, {
    skip: WINDOWS,
  }, async (t) => {
    // A row that hands a pair: the line comes alone, with no search of the prompt.
    const row = [pair(3, 0, 5)];
    const told = await loom(t, { get: stored(row) });
    const first = sandbox(t, told);
    const extra = envOf(told);
    prepare?.(first, told);
    await begin(first, { extra });
    assert.equal(context(await ask(first, { extra })), renderFlag(row[0]));
    assert.deepEqual(told.sent("code.search"), []);
    assert.equal(told.sent("memory.get").length, 1);

    // No row yet: the session's shell commands are noted, and its end stores the first row.
    const server = await loom(t);
    const box = sandbox(t, server);
    const mode = envOf(server);
    prepare?.(box, server);
    await begin(box, { extra: mode });
    assert.deepEqual(kept(box), OPEN);
    assert.deepEqual(await ask(box, { extra: mode }), QUIET);
    assert.equal(server.sent("memory.get").length, 1);
    for (const command of ADDS) await afterCommand(box, command, { extra: mode });
    assert.deepEqual(sessionCounts(kept(box)), { mypy: { [FLAG]: "converged" } });
    await endSession(box, mode);
    await arrived(server, box, "memory.set");
    const [{ body }] = server.sent("memory.set");
    assert.deepEqual(
      [body.memory_key, body.if_match_sha256, body.value],
      [KEY, "absent", claim(REPO, [pair(1, 0, 1)])],
    );
    assert.deepEqual(server.sent("code.search"), []);
  });
}

test("the prompt's context off stops the conventions line and the count, with the code pointers on or off", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t, { get: stored([pair(3, 0, 5)]) });
  const box = sandbox(t, server);
  for (const extra of [
    { LOOM_PROMPT_CONTEXT: "off" },
    { LOOM_PROMPT_CONTEXT: "off", LOOM_PROMPT_PACK: "off" },
    { CLAUDE_PLUGIN_OPTION_PROMPT_CONTEXT: "false", LOOM_PROMPT_PACK: "on" },
  ]) {
    await begin(box, { extra });
    assert.deepEqual(await ask(box, { extra }), QUIET, JSON.stringify(extra));
    for (const command of ADDS) await afterCommand(box, command, { extra });
    assert.equal(fs.existsSync(box.runs), false, JSON.stringify(extra));
    assert.equal(fs.existsSync(box.row), false, JSON.stringify(extra));
  }
  assert.deepEqual(server.sent("memory.get"), []);
  // A session that is counted notes no run of a command whose hook has the prompt's context off.
  await begin(box);
  await ask(box);
  await afterCommand(box, ADDS[0], { extra: { LOOM_PROMPT_CONTEXT: "off" } });
  assert.deepEqual(kept(box), OPEN);
});

test("the pointer hook alone reads no row and prints no conventions line; the row hook alone prints it", {
  skip: WINDOWS,
}, async (t) => {
  const row = [pair(3, 0, 5)];
  const server = await loom(t, { get: stored(row) });
  const box = sandbox(t, server);
  await begin(box);
  assert.equal(context(await ask(box, { script: "loom-prompt-pack" })), BLOCK);
  assert.deepEqual(server.sent("memory.get"), []);
  assert.equal(fs.existsSync(box.row), false);
  assert.equal(context(await ask(box, { script: "loom-prompt-rows" })), renderFlag(row[0]));
  assert.equal(server.sent("memory.get").length, 1);
});

test("a write the server refuses is not sent again", { skip: WINDOWS }, async (t) => {
  // Another session wrote the row since this one read it.
  const server = await loom(t, { refused: true });
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  for (const command of ADDS) await afterCommand(box, command);
  await endSession(box);
  await arrived(server, box, "memory.set");
  assert.equal(server.sent("memory.set").length, 1);
  assert.equal(fs.existsSync(box.runs), false);
});

/** A bug report in a checkout of another repository, which this Loom indexes
 *  too: the checkout's folder. */
async function askElsewhere(box, server) {
  const other = path.join(box.dir, "other");
  fs.mkdirSync(other);
  execFileSync("git", ["init", "-q", "-b", "main"], { cwd: other, stdio: "ignore" });
  execFileSync("git", ["remote", "add", "origin", "https://github.com/example/lib.git"], {
    cwd: other,
    stdio: "ignore",
  });
  fs.copyFileSync(
    cachePathFor(box.cwd, box.tmp, { serverUrl: server.url, token: "t" }),
    cachePathFor(other, box.tmp, { serverUrl: server.url, token: "t" }),
  );
  await ask(box, { cwd: other });
  assert.equal(readJsonFile(box.row, null).root, fs.realpathSync(other));
  return other;
}

test("a session that reads the row of a second checkout stores nothing", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  for (const command of ADDS) await afterCommand(box, command);
  const other = await askElsewhere(box, server);
  // The runs it noted are the first checkout's, and its first run in the second is unknown.
  assert.equal(fs.existsSync(box.runs), false);
  for (const command of ADDS) await afterCommand(box, command, { cwd: other });
  assert.equal(fs.existsSync(box.runs), false);
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
});

test("a session that noted nothing is counted in a second checkout", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  const other = await askElsewhere(box, server);
  for (const command of ADDS) await afterCommand(box, command, { cwd: other });
  assert.equal(kept(box).programs.mypy.length, 3);
  await endSession(box);
  await settled(box);
  assert.equal(server.sent("memory.set").length, 1);
});

test("a run in a folder outside the checkout of the row is not noted", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  // A folder of the checkout is in it, as the command's own or after a cd.
  fs.mkdirSync(path.join(box.cwd, "pkg"));
  await afterCommand(box, "mypy t.py", { cwd: path.join(box.cwd, "pkg") });
  await afterCommand(box, `cd pkg && mypy t.py`);
  await afterCommand(box, `cd ${box.cwd} && mypy ${FLAG} t.py`, { cwd: box.home });
  assert.equal(kept(box).programs.mypy.length, 3);
  // A run in a folder outside it is another repository's: in the command's own folder, or after a cd.
  const other = ["pytest t.py", "pytest --no-header t.py", "pytest --no-header t.py"];
  await afterCommand(box, other[0], { cwd: box.home });
  await afterCommand(box, `cd ${box.home} && ${other[1]}`);
  await afterCommand(box, `cd ../home; ${other[2]}`);
  assert.deepEqual(Object.keys(kept(box).programs), ["mypy"]);
  // The program's first run was not noted, so no later run of it in the checkout is.
  for (const command of other) await afterCommand(box, command);
  assert.deepEqual(Object.keys(kept(box).programs), ["mypy"]);
  // A line holds what the state took of its command: no run of a program that is not counted.
  await afterCommand(box, `${other[0]}; mypy ${FLAG} z.py`);
  assert.equal(kept(box).programs.mypy.length, 4);
  assert.equal(fs.readFileSync(box.runs, "utf8").includes("pytest"), false);
});

test("a run in another checkout under the row's checkout is not noted", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  // A submodule or a worktree holds a `.git` file, another clone a `.git` folder.
  const nested = path.join(box.cwd, "vendor", "lib");
  const clone = path.join(box.cwd, "clone");
  fs.mkdirSync(path.join(nested, "src"), { recursive: true });
  fs.writeFileSync(path.join(nested, ".git"), "gitdir: ../../.git/modules/lib\n");
  fs.mkdirSync(path.join(clone, ".git"), { recursive: true });
  const other = ["pytest t.py", "pytest --no-header t.py", "pytest --no-header t.py"];
  // In the payload's folder, in a folder under it, and after a cd by a relative or an absolute path.
  await afterCommand(box, other[0], { cwd: nested });
  await afterCommand(box, other[1], { cwd: path.join(nested, "src") });
  await afterCommand(box, `cd vendor/lib && ${other[2]}`);
  await afterCommand(box, `cd ${clone} && ${other[2]}`);
  await afterCommand(box, `cd src && ${other[2]}`, { cwd: nested });
  // Its runs only name the program: no later run of it in the outer checkout is noted.
  for (const command of other) await afterCommand(box, command);
  assert.deepEqual(kept(box).programs, {});
  // A folder of the outer checkout beside them is its own.
  await afterCommand(box, "mypy t.py", { cwd: path.join(box.cwd, "vendor") });
  assert.deepEqual(Object.keys(kept(box).programs), ["mypy"]);
});

test("a flag added with a move to another folder is added to no command the session had run", {
  skip: WINDOWS,
}, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  for (const folder of ["a", "b"]) fs.mkdirSync(path.join(box.cwd, "services", folder), { recursive: true });
  const counts = () => sessionCounts(kept(box));
  await begin(box);
  await ask(box);
  await afterCommand(box, "cd services/a && mypy .");
  await afterCommand(box, `cd services/b && mypy ${FLAG} .`);
  await afterCommand(box, `cd services/b && mypy ${FLAG} .`);
  assert.deepEqual(counts(), { mypy: {} });
  // The same cd from the same folder is the same folder.
  await afterCommand(box, `cd services/b && mypy --pretty ${FLAG} .; mypy --pretty ${FLAG} .`);
  assert.deepEqual(counts(), { mypy: { "--pretty": "converged" } });

  // A folder named by the payload and one a cd names by its absolute path are the same folder.
  await begin(box);
  await ask(box);
  const a = path.join(box.cwd, "services", "a");
  await afterCommand(box, "mypy .", { cwd: a });
  await afterCommand(box, `cd ${a} && mypy ${FLAG} .`);
  await afterCommand(box, `cd ${a}/../a/ && mypy ${FLAG} .`, { cwd: box.home });
  assert.deepEqual(counts(), { mypy: { [FLAG]: "converged" } });

  // After a relative cd the payload may hold the folder before the call or after it: the run is
  // the same as none in a folder named another way.
  await begin(box);
  await ask(box);
  await afterCommand(box, "cd services/a && mypy .");
  await afterCommand(box, `mypy ${FLAG} .`, { cwd: a });
  await afterCommand(box, `cd ${a} && mypy ${FLAG} .`);
  assert.deepEqual(counts(), { mypy: {} });
});

test("a row whose value the secret redaction would change is not sent", { skip: WINDOWS }, async (t) => {
  const server = await loom(t);
  const box = sandbox(t, server);
  await begin(box);
  await ask(box);
  // A program named as a token is: the name would leave the machine in the row.
  const token = `ghp_${"abcdefghijklmnopqrstuvwxyz0123"}`;
  for (const command of [`${token} x.py`, `${token} --pretty x.py`, `${token} --pretty x.py`]) {
    await afterCommand(box, command);
  }
  assert.deepEqual(sessionCounts(kept(box)), { [token]: { "--pretty": "converged" } });
  await endSession(box);
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(
    server.requests.some((r) => JSON.stringify(r.body).includes(token)),
    false,
  );
});

test("the test report's switch and code mode stop the line and the note, and session memory's the note and the write", {
  skip: WINDOWS,
}, async (t) => {
  const row = [pair(3, 0, 5)];
  const server = await loom(t, { get: stored(row) });
  const box = sandbox(t, server);
  assert.equal(context(await ask(box, { extra: { LOOM_TEST_REPORT: "off" } })), BLOCK);
  assert.equal(context(await ask(box, { extra: { LOOM_MODE: "code" } })), BLOCK);
  // The launcher that reads the shell commands is Claude Code's: another client's row hook reads no row.
  assert.deepEqual(await ask(box, { script: "loom-prompt-rows", client: "codex" }), QUIET);
  assert.deepEqual(server.sent("memory.get"), []);
  // Session memory's switch stops no line: a session that stores nothing is still told.
  const told = `${BLOCK}\n${renderFlag(row[0])}`;
  assert.equal(context(await ask(box, { extra: { LOOM_SESSION_MEMORY: "off" } })), told);
  // The session needs no test report: the checkout configures no pytest.
  await begin(box);
  assert.equal(context(await ask(box)), told);
  // A session that read the row notes no run with a switch off.
  for (const extra of [{ LOOM_TEST_REPORT: "off" }, { LOOM_SESSION_MEMORY: "off" }, { LOOM_MODE: "code" }]) {
    await afterCommand(box, "pytest t.py", { extra });
  }
  assert.deepEqual(kept(box), OPEN);
  // Nor does its end store what an earlier command noted.
  await afterCommand(box, "pytest t.py");
  await afterCommand(box, "pytest --no-header t.py");
  assert.deepEqual(sessionCounts(kept(box)), { pytest: { "--no-header": "converged" } });
  await endSession(box, { LOOM_SESSION_MEMORY: "off" });
  await settled(box);
  assert.deepEqual(server.sent("memory.set"), []);
  assert.equal(fs.existsSync(box.runs), false);
});
