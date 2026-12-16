// The command conventions of a repository: a flag that sessions add to a
// command of a program after they have run that command without it, told to a
// later session before its first run of the program. A session that does not
// know the convention runs the command, reads a result it cannot use, and
// runs it again with the flag.
//
// It is counted from the session's shell commands, with no model call, in a
// Claude Code session on a POSIX host (`conventionsOn`). A session is counted
// only while it holds the state its start wrote (`startFlags`): one whose
// state is not there, or was removed, stores nothing. The launcher
// (hooks/loom-record.mjs) notes the runs of each shell command in that state
// (`noteRuns`), from the prompt that read the repository's row on. A command
// adds one line to the state and rewrites none, so commands whose hooks run at
// the same time are all noted, in the order their lines were written, but for
// a run its own call closed where another's line starts the program first
// (`noteRuns`).
// hooks/loom-prompt-rows.mjs reads that one memory row by its key at a bug
// report and prints a line for at most two of its pairs, under the test cost
// line or first where there is none (`flagsLine`). At the session's end
// hooks/loom-session-memory.mjs hands the row with the session's counts to
// the flusher (`flagsPost`) and removes the session's state (`endFlags`).
//
// The reader refuses a shape it does not know: a missed convention costs
// nothing, and a wrong line is read by every later session.
//
// A call is not read (`runs`) where it holds a backquote, `$(` or `$'` outside
// single quotes, a `$"` outside quotes, a backslash outside quotes, before a
// double quote inside them or at a line's end, a quote left open, a
// parenthesis or a brace outside quotes, a `${` or a `$[` inside quotes too
// (the quotes inside one nest), a `[` outside quotes that is joined to
// unquoted text before it (`[[`, `$[`, `a[1]`: the `||` and `&&` inside a
// test, an arithmetic form or a subscript join no commands), a `|` at a line's
// end, a shell keyword as a word of a simple command, or a here-document whose
// word is not a plain one, whose body has no end line, whose opener stands
// after a `#` that starts a word on its line or inside quotes, or whose
// opener's line ends inside quotes. A here-document's body and a comment are
// left out before the other shapes are looked for, but for the backslash at a
// line's end.
//
// Only the `cd` that starts a call is followed: `cd` and one plain path,
// ended by `&&`, `;` or a line end. Its runs are that folder's (`dir`). A
// later `cd` may not have run, and the word changes the folder wherever it
// stands, so a call that holds any other `cd`, a `pushd`, a `popd` or a
// `chdir` as a word of a simple command is not read. Neither is one with a
// lone `&` after the `cd` that starts it: a list in the background runs in a
// shell of its own.
//
// A run is a simple command of the call, cut at `;`, `&&`, `||`, `|` and line
// ends, that is no later stage of a pipeline, holds no `&`, `<` or `>`
// outside quotes but for a redirect between descriptors or to the null
// device, and has 24 words at most after its variable assignments. Such a
// redirect is passed over inside quotes too, where a blank takes its place in
// the word. A run is noted where its folder is the checkout's own (`place`):
// in the checkout of the row the session read, and in no other checkout
// under it.
//
// The program is the first word after the variable assignments: a bare name
// with no dot, or the module of `python -m` or `pypy -m`, where the
// interpreter is named by its bare name and `-m` is its first word. A path
// is no program, so a script named by its path never is, and neither is a
// module named with a dot, a file inside a package. A module with no dot is a
// program wherever its file lies, at the checkout's root too: the command
// does not say where. A program of `OTHER_COMMAND`, of `OUTSIDE` or of
// `READ_PROGRAMS` is no run. A wrapper or an interpreter that
// `OTHER_COMMAND` does not hold is a program, and a flag after the script it
// runs is counted as its own.
//
// A flag is a word of the run that is two dashes, then a lower-case letter,
// then lower-case letters and digits in parts joined by single dashes, 5 to
// 40 characters. A flag written with its value (`--name=value`), a short
// flag and a flag of one or two letters (`--lf`) are not flags: no word of
// `REFUSED` can be read in an abbreviation. A flag whose word holds one of
// `REFUSED` is never counted. A flag is counted as added only before the
// run's first bare word (one that starts with no dash and holds no dot and
// no slash) and before a lone `--`: a bare word can be a subcommand or the
// command a wrapper runs, and the flags after it are that one's. A run that
// holds the flag's word after that still carries the flag.
//
// A program has no first run the session knows where a call names it before
// the first run that is noted (`names`). The run may have been in a shape
// this does not read, with the flag. Such a program is not counted. A name
// is a word of the call's text, the last part of a path there, or what
// follows the first `m` of a word of one dash and letters (`python -mmypy`),
// and no program of a run noted from that call. Every call is read for its
// names, whether or not its runs are.
//
// The state holds, for each program, a hash of each run's folder and words
// and, for each of its flags, a hash of them without the flag, and a hash of
// each name that is not counted: no other text of a command. What leaves the
// machine is the program's name, three counts and the flag's word for a pair
// the row hands, or a hash of the program's name and that word for any other
// pair, under the repository's id. The hash has no secret part: who reads the
// row can try the program's flags against it.

import crypto from "node:crypto";
import fs from "node:fs";
import path from "node:path";

import { pathUnder, redactSecrets } from "./loom-client.mjs";
import { heldRow, rowPost } from "./repo-row.mjs";
import {
  LIST_SEPARATORS,
  NO_FILE_REDIRECT,
  READ_PROGRAMS,
  shellWords,
  splitOutsideQuotes,
  unquotedText,
} from "./shell-command.mjs";
import { conventionsOn, countsRuns } from "./test-report.mjs";
import { readPrivateFile, readSessionState, removeFile, sessionStatePath, writePrivateFile } from "./tmp-state.mjs";

/** The words of `lines`, each a list of words with a space between them. */
const wordList = (...lines) => lines.join(" ").split(" ");

// A call that holds one of these as a word of a simple command is not read:
// the commands of a loop, a condition or a function are not the call's own.
export const KEYWORDS = new Set(wordList("if then else elif fi for while until do done case esac select function"));
// A word that starts another command, an interpreter given a script, and a
// module that runs one: the flags after it are not its own.
export const OTHER_COMMAND = new Set(
  wordList(
    "time env exec command nohup nice timeout gtimeout xargs eval watch sudo doas su",
    "uv poetry pipx npx pdm hatch pipenv bunx uvx pnpx stdbuf strace ltrace parallel",
    "caffeinate xvfb-run valgrind unbuffer mpiexec mpirun ionice taskset setsid",
    "bash sh zsh dash ksh csh tcsh fish ash busybox pwsh powershell",
    "node nodejs deno bun tsx ts-node coffee ruby jruby perl php lua luajit java kotlin scala groovy",
    "Rscript R julia swift dart elixir escript erl racket guile clojure clj bb tclsh wish expect",
    "awk gawk mawk nawk osascript raku octave runghc runhaskell ipython jython py",
    "cProfile profile pdb trace timeit runpy",
  ),
);
// A program that acts outside the checkout (a release tool and a database
// client do), moves or writes the files its operands name, or runs what a
// file of recipes names.
export const OUTSIDE = new Set(
  wordList(
    "git gh hg svn rm rmdir mv cp ln install dd shred truncate chmod chown chgrp touch mkdir mktemp unlink link tee",
    "tar unzip zip gzip gunzip bzip2 xz zstd cpio patch kill pkill killall mount umount crontab shutdown reboot",
    "ssh scp sftp ftp rsync nc ncat telnet open xdg-open",
    "docker docker-compose podman kubectl helm terraform pulumi ansible ansible-playbook aws gcloud az",
    "vercel netlify heroku fly flyctl firebase serverless systemctl service launchctl curl wget",
    "pip pip3 npm pnpm yarn conda brew apt apt-get twine cargo gem composer go dnf yum",
    "semantic-release release-it release-please standard-version np lerna changeset goreleaser",
    "bumpversion bump2version cz flit maturin vsce",
    "psql mysql sqlite3 mongosh redis-cli clickhouse clickhouse-client clickhouse-local",
    "dropdb createdb pg_dump pg_restore prisma dbt alembic django-admin",
    "make just rake tox nox invoke ninja cmake gradle mvn bazel",
  ),
);
// What the word of a refused flag holds: it forces or confirms, destroys or
// rewrites, turns a trial run into a real one or back, skips, narrows or
// weakens a check, reaches outside the checkout, waits for a person, or only
// prints what the program is. The list is the rule: a word that holds none
// of these can be counted, whatever its flag does.
export const REFUSED = wordList(
  "force yes yolo confirm accept approve assume input interact prompt ask auto",
  "override batch attend agree consent always",
  "hard delete remove purge prune destroy overwrite reset clear clean clobber wipe erase drop zero",
  "truncate create replace discard revert rollback migrat",
  "kill flush cascade destruct reverse bless nuke undo restore amend rebase squash unlink expunge trash empty",
  "modify mutate rename merge init record snapshot baseline abort terminate cancel restart",
  "update fix write place correct gen fresh apply noqa format save commit",
  "exec dry run real live plan",
  "skip only collect stepwise ignore verif check strict unsafe insecure allow disable bypass danger",
  "bail changed quick exclude select filter partial subset sample",
  "suppress lenient permi loose tolera waive exempt implicit isolat",
  "exit fail never warn quiet silent fast test lint valid error continue keep audit sign hook lock lax",
  "cov sandbox privileged trust",
  "install grade prod deploy publish push upload release remote global send submit download fetch pull sync",
  "public share expose tunnel cloud proxy telemetry notify mail sudo admin system",
  "pdb watch serve daemon follow open edit wait pause shell reload repl browse gui attach inspect stdin",
  "help version verbose debug trace usage list print dump",
);

export const PROGRAM = /^[A-Za-z_][\w+-]{0,39}$/;
const FLAG = /^--[a-z][a-z0-9]*(?:-[a-z0-9]+)*$/;
// A flag of one or two letters is an abbreviation (`--lf`, `--co`): no word
// of `REFUSED`, three letters at least, can be read in it.
const MIN_FLAG = 5;
const MAX_FLAG = 40;
// A `|` that ends a line: the pipeline goes on in the next one.
const OPEN_PIPE = /(?<!\|)\|&?[ \t\r]*(?:\n|$)/;
const ASSIGNMENT = /^[A-Za-z_]\w*=/;
export const INTERPRETER = /^(?:python|pypy)(?:\d(?:\.\d+)?)?$/;
// The opener of a here-document, with what follows it; `<<<` opens none.
const OPENER = /(?<!<)<<(?!<)(-?)[ \t]*([^ \t\n;&|<>()]*)/g;
// The word of a here-document this reads, without its quotes.
const BODY_WORD = /^[A-Za-z_][\w.-]*$/;
// The option letters a module can follow in one word: `-mmypy`, `-Bmmypy`.
const MODULE_OPTION = /^-[A-Za-z]*?m/;
// The `cd` that starts a call, to one plain path, with what ends it.
const LEAD = /^[ \t\n]*cd[ \t]+([\w./][\w./+@-]*)[ \t]*(?:&&|;|\n|$)/;
// A word that changes the folder: after `builtin`, behind a `&`, a `|` or a
// redirect, or in quotes it is no first word. `chdir` is zsh's `cd`.
const MOVES = new Set(["cd", "pushd", "popd", "chdir"]);
export const MAX_CALL = 64 * 1024;
const MAX_WORDS = 24;
// The programs a session's state holds, the runs of each, and the names that
// are not counted.
const MAX_PROGRAMS = 32;
const MAX_RUNS = 48;
const MAX_NAMES = 512;
// The pairs a row holds, and the lines a prompt gets.
const MAX_PAIRS = 8;
const MAX_LINES = 2;
// A pair is handed from this many sessions that converged on it.
const MIN_CONVERGED = 3;
// A pair counts sessions until this many ran its program: the most among
// which `MIN_CONVERGED` are a tenth, so the sessions that converged on a pair
// the row hands are a tenth or more of those that ran its program.
const MAX_RAN = 30;
const MAX_VALUE = 4096;

// The session's runs: `{ programs, named }`, each program's runs in order as
// `[hash of the folder and the words, { flag: hash of them without it }]`,
// with "" for a flag that stands where it is not counted as added. `named`
// holds a hash of each name whose program is not counted (`folded`). The
// state is kept as lines (`stateOf`): the session's start writes the first,
// a state with no program (`startFlags`), and each shell call that changes
// the state adds one, of what the state takes of it (`taken`). A session
// whose first run of a program may not be among its runs has no state: it
// stores nothing. The sweep of day-old state files (`sweepStaleStateFiles`)
// removes the state like any other, and a session that lost it stores
// nothing either.
const RUNS = "command-flags";
const runsPath = (sessionId) => sessionStatePath(RUNS, sessionId, { ext: ".jsonl" });
// The repository's row as the session read it (`heldRow` in
// lib/repo-row.mjs). Its `pairs` are null for a value that is not `claim`'s
// text.
const ROW = "command-flags-row";

/** Whether runs of `program` are counted. A name every object has
 *  (`constructor`) is none: programs are the keys of the state's objects. */
const counted = (program) =>
  PROGRAM.test(program) &&
  !(program in Object.prototype) &&
  !OTHER_COMMAND.has(program) &&
  !OUTSIDE.has(program) &&
  !READ_PROGRAMS.has(program);

/** Whether `word` is a flag that is counted. */
const countedFlag = (word) =>
  FLAG.test(word) && word.length >= MIN_FLAG && word.length <= MAX_FLAG && !REFUSED.some((part) => word.includes(part));

/** Whether `word` is a bare word: a subcommand, or the command a wrapper runs. */
const bare = (word) => !word.startsWith("-") && !word.includes(".") && !word.includes("/");

/** `text` without the lines of its here-document bodies, up to the line that
 *  is the body's word (after its leading tabs for `<<-`); null where a word
 *  is not a plain one, alone or in one pair of quotes, a body has no such
 *  line, the opener stands inside quotes or after a `#` that starts a word
 *  on its line (a `<<` in a string or a comment opens no body), or its line
 *  ends inside quotes. */
function withoutBodies(text) {
  const lines = text.split("\n");
  const kept = [];
  let quote = "";
  /** Read `piece` of a kept line into `quote`; true where a comment starts in it. */
  const comment = (piece) => {
    for (let k = 0; k < piece.length; k++) {
      const ch = piece[k];
      if (quote) quote = ch === quote ? "" : quote;
      else if (ch === "'" || ch === '"') quote = ch;
      else if (ch === "#" && (!k || " \t;&|".includes(piece[k - 1]))) return true;
    }
    return false;
  };
  for (let i = 0; i < lines.length; i++) {
    const line = lines[i];
    kept.push(line);
    let at = -1;
    for (const found of line.matchAll(OPENER)) {
      const raw = found[2];
      const quoted = raw.length > 2 && raw[0] === raw.at(-1) && (raw[0] === "'" || raw[0] === '"');
      const word = quoted ? raw.slice(1, -1) : raw;
      if (comment(line.slice(Math.max(0, at), found.index)) || quote || !BODY_WORD.test(word)) return null;
      at = found.index;
      do i += 1;
      while (i < lines.length && (found[1] ? lines[i].replace(/^\t+/, "") : lines[i]) !== word);
      if (i === lines.length) return null;
    }
    comment(line.slice(Math.max(0, at)));
    // A body starts after the first line end outside quotes, not at the next line.
    if (at >= 0 && quote) return null;
  }
  return kept.join("\n");
}

/** `text` without its comments: from a `#` that starts a word outside quotes
 *  to the line's end. A call whose quotes this misreads holds a backslash,
 *  and is not read. */
function withoutComments(text) {
  let out = "";
  let quote = "";
  for (let i = 0; i < text.length; i++) {
    const ch = text[i];
    if (quote) quote = ch === quote ? "" : quote;
    else if (ch === "'" || ch === '"') quote = ch;
    else if (ch === "#" && (!i || " \t\n;&|".includes(text[i - 1]))) {
      while (i < text.length && text[i] !== "\n") i += 1;
      if (i === text.length) break;
    }
    out += text[i];
  }
  return out;
}

/** The words of `part`, one stage of a simple command, after its variable
 *  assignments, which are ones only outside quotes: none for a stage that
 *  only assigns. */
function commandWords(part) {
  const pieces = splitOutsideQuotes(part, [" ", "\t"]).filter(Boolean);
  const from = pieces.findIndex((piece) => !ASSIGNMENT.test(piece));
  return from < 0 ? [] : shellWords(part).slice(from);
}

/** The simple commands of `text`, a shell call without its here-document
 *  bodies and comments: the words of each one's first stage from its program
 *  on, whether it is `read`, whether a `&` puts a part of it in the
 *  `background`, and the folder the `cd` that starts the call changed to
 *  (`cwd`); null for a call that is not read. */
function simpleCommands(text) {
  const open = unquotedText(text);
  if (open === null || /\$[{[]/.test(text) || /[(){}]|[^ \t\n]\[/.test(open) || OPEN_PIPE.test(open)) return null;
  // Only the `cd` that starts the call is one that ran before every run.
  const lead = LEAD.exec(text);
  const cwd = lead ? lead[1] : "";
  const parts = splitOutsideQuotes(lead ? text.slice(lead[0].length) : text, LIST_SEPARATORS);
  // A keyword or a word that changes the folder, wherever it stands: after
  // `!` too, and as the path of the `cd` that starts the call.
  const refused = (part) =>
    splitOutsideQuotes(part, ["&", "|", "<", ">"])
      .flatMap(shellWords)
      .some((word) => KEYWORDS.has(word) || MOVES.has(word));
  if ([cwd, ...parts].some(refused) || (cwd && open.replaceAll("&&", "").includes("&"))) return null;
  return parts.map((part) => {
    const stage = splitOutsideQuotes(part, ["|"])[0];
    const background = unquotedText(part).includes("&");
    return { words: commandWords(stage), read: !/[&<>]/.test(unquotedText(stage)), background, cwd };
  });
}

/** The run of the words of one simple command after its variable
 *  assignments, `{ program, words, flags }` with the words after the program
 *  and its distinct flags; null for none. */
function runOf(all) {
  if (!all.length || all.length > MAX_WORDS) return null;
  let [program, ...words] = all;
  if (INTERPRETER.test(program)) {
    if (words[0] !== "-m" || !words[1]) return null;
    [program, words] = [words[1], words.slice(2)];
  }
  if (!counted(program)) return null;
  const end = words.findIndex((word) => word === "--" || bare(word));
  const flags = (end < 0 ? words : words.slice(0, end)).filter(countedFlag);
  return { program, words, flags: [...new Set(flags)] };
}

/** The simple commands of the shell call `command` (`simpleCommands`, the
 *  rules are above); null for a call that is not read. */
export function commandsOf(command) {
  const call = String(command || "");
  const text = /\\(?:\n|$)/.test(call) ? null : withoutBodies(call);
  return text === null ? null : simpleCommands(withoutComments(text.replace(NO_FILE_REDIRECT, " ")));
}

/** The runs of the shell call `command`, in order (the rules are above). A
 *  run after a `cd` names the folder it changed to as `dir`, as the call
 *  wrote it: a POSIX shell's path, whatever the host. */
export function runs(command) {
  const found = [];
  for (const { words, read, cwd } of commandsOf(command) || []) {
    const run = read ? runOf(words) : null;
    if (run) found.push(cwd ? { ...run, dir: path.posix.normalize(cwd) } : run);
  }
  return found;
}

/** The names the text of the shell call `command` holds, each with how often:
 *  a word of letters, digits and `_+-`, alone or as the last part of a path,
 *  that could be a counted program. The text is cut at every other
 *  character, so a name in quotes, in a substitution, after a wrapper or in
 *  a here-document's body is one too. So is the module an interpreter is
 *  given in the word of its `-m` (`MODULE_OPTION`). */
export function names(command) {
  const found = new Map();
  for (const word of String(command || "").split(/[^\w.+/-]+/)) {
    const name = word.slice(word.lastIndexOf("/") + 1).replace(MODULE_OPTION, "");
    if (counted(name)) found.set(name, (found.get(name) || 0) + 1);
  }
  return found;
}

/** A short hash of `words`, joined by a character none of them holds. Two
 *  runs are compared by the hash of their folder and their words. */
const digest = (words) => crypto.createHash("sha1").update(words.join("\0")).digest("hex").slice(0, 12);

/** The hash of a program's name, as a line holds the name of one that is not
 *  counted (`entry`). It is made once a process: every read of the state
 *  (`stateOf`) asks for it at each line. */
const nameHashes = new Map();
const nameHash = (program) => nameHashes.get(program) ?? nameHashes.set(program, digest([program])).get(program);

/** What a row holds in place of the word of `flag` of `program` until it
 *  hands the pair. */
const hidden = (program, flag) => `flag:${digest([program, flag])}`;
const HIDDEN = /^flag:[0-9a-f]{12}$/;

/** The line a shell call adds to the state, `{ runs, names }`: `found` are
 *  its runs to note (`runs`) and `nameCounts` the names its text holds
 *  (`names`). A run is `[program, hash, { flag: hash }]` and carries each
 *  counted flag it holds: one that stands where it is not counted as added
 *  has no hash. A run's hashes are of its folder (`at`, the two parts
 *  `place` gives) and its words: the same words in another folder are
 *  another command. `names` holds a hash of each name the call holds more
 *  often than `found` runs it. */
export function entry(found, nameCounts) {
  const ran = (name) => found.filter((run) => run.program === name).length;
  return {
    runs: found.map(({ program, words, flags, at = ["", ""] }) => {
      const less = Object.fromEntries([
        ...words.filter(countedFlag).map((flag) => [flag, ""]),
        ...flags.map((flag) => [flag, digest([...at, ...words.filter((word) => word !== flag)])]),
      ]);
      const whole = digest([...at, ...words]);
      return Object.keys(less).length ? [program, whole, less] : [program, whole];
    }),
    names: [...nameCounts].filter(([name, times]) => times > ran(name)).map(([name]) => digest([name])),
  };
}

/** `state` after the line of a shell call (`entry`), or `state` itself for
 *  no change. A program with no run yet that the line names has no first run
 *  the session knows: its name is kept, and no run of it is noted from then
 *  on. A program's first `MAX_RUNS` runs and the first `MAX_PROGRAMS`
 *  programs are kept, and no program starts once `MAX_NAMES` names are. */
export function folded(state, line) {
  const programs = { ...state.programs };
  const named = new Set(state.named);
  const before = named.size;
  const started = (name) => Object.keys(programs).some((program) => nameHash(program) === name);
  for (const name of line.names) {
    if (!named.has(name) && named.size < MAX_NAMES && !started(name)) named.add(name);
  }
  let added = false;
  for (const [program, ...run] of line.runs) {
    const history = programs[program] || [];
    const closed =
      named.has(nameHash(program)) || named.size >= MAX_NAMES || Object.keys(programs).length >= MAX_PROGRAMS;
    if (history.length >= MAX_RUNS || (!history.length && closed)) continue;
    programs[program] = [...history, run];
    added = true;
  }
  return added || named.size > before ? { ...state, programs, named: [...named] } : state;
}

/** The state the text of a session's state file holds: its first line, the
 *  start's, with every later line folded in (`folded`). {} for a text whose
 *  first line is not the start's, as one a call added to after the state was
 *  removed, or with a line that does not parse. A last line with no line end
 *  is being written, and is not read. */
export function stateOf(text) {
  try {
    const [first, ...lines] = text
      .split("\n")
      .slice(0, -1)
      .map((line) => JSON.parse(line));
    return first?.programs ? lines.reduce((state, line) => folded(state, line), first) : {};
  } catch {
    return {};
  }
}

/** The line that takes `state` to `next`, the state after a call's line
 *  (`folded`): the runs and the names of that line that the state took. */
const taken = (state, next) => ({
  runs: Object.entries(next.programs).flatMap(([program, history]) =>
    history.slice(state.programs[program]?.length || 0).map((run) => [program, ...run]),
  ),
  names: next.named.slice(state.named?.length || 0),
});

/** The session's state (`stateOf`), {} for none. */
function readRuns(sessionId) {
  try {
    return stateOf(readPrivateFile(runsPath(sessionId)));
  } catch {
    return {};
  }
}

/** Whether the folder at `rel` under the checkout at `root` is the
 *  checkout's own: it is in the checkout (`rel` is no null), and no folder
 *  from below the root down to it holds a `.git`, as the root of a submodule,
 *  a worktree or another clone does. */
export const own = (root, rel) =>
  rel !== null &&
  rel.split("/").every((_, i, parts) => !rel || !fs.existsSync(path.join(root, ...parts.slice(0, i + 1), ".git")));

/**
 * Where a run of a shell call ran, as its hashes hold it (a folder under the
 * root, and a relative `cd` from it or ""), or null for a folder that is not
 * the own one (`own`) of the checkout at `root`: a run there is another
 * repository's. `cwd` is the payload's folder and `dir` the path the call's
 * `cd` changed to, "" for none.
 *
 * The payload's folder is the session's before the call or after it. With
 * no `cd` the two are one, and after a `cd` to an absolute path the run's
 * folder is that path: either is named by its path under the root. After a
 * `cd` to a relative path the run's folder is that path from the session's
 * folder before the call, which the payload may not hold. It is then named
 * by the payload's folder and the path as the call wrote it: the same as
 * another run's only after the same `cd` from the same folder. Both the
 * payload's folder and the path from it are then the checkout's own.
 */
function place(root, cwd, dir) {
  const here = pathUnder(root, cwd);
  if (!dir) return own(root, here) ? [here, ""] : null;
  const there = pathUnder(root, path.resolve(cwd, dir));
  if (!own(root, there)) return null;
  if (path.isAbsolute(dir)) return [there, ""];
  return own(root, here) ? [here, dir] : null;
}

/** Whether `state` is the one a session's start wrote, with nothing noted since. */
const untouched = (state) => Boolean(state.programs) && !Object.keys(state.programs).length && !state.named?.length;

/** The session is counted no more: it stores nothing. */
const close = (sessionId) => removeFile(runsPath(sessionId));

/**
 * Note the runs and the names (`entry`) of the shell command `command`, run
 * in `cwd`, in the state of a session that is counted: the one its start
 * wrote (`startFlags`) is there. The launcher calls this where the session's
 * commands are counted (`countsRuns` in lib/test-report.mjs). A run is noted
 * where its folder is the own one of the checkout of the row the session
 * read (`place`): a run in another folder is another repository's, and only
 * names its program. A session that runs a shell command before a prompt
 * read the row is counted no more (`close`): its first run of a program is
 * unknown. So is one that runs a command over `MAX_CALL`, whose names are
 * not read. A command adds one line after the ones the state holds and
 * rewrites none, so two commands whose hooks run at the same time are both
 * noted. The line holds what the state its hook read takes of the command
 * (`taken`), and a command it takes nothing of adds none. A later state
 * takes no name that an earlier one refused, and no run but those the call
 * itself closed (`folded`): a state that another command's line started
 * would take them. Those runs are lost where the two hooks ran at the same
 * time.
 */
export function noteRuns(sessionId, command, cwd) {
  try {
    const state = readRuns(sessionId);
    if (!state.programs) return;
    const held = readSessionState(ROW, sessionId);
    const text = String(command || "");
    if (!held.read || text.length > MAX_CALL) {
      close(sessionId);
      return;
    }
    const inside = runs(text).flatMap((run) => {
      const at = place(held.root, cwd || process.cwd(), run.dir || "");
      return at === null ? [] : [{ ...run, at }];
    });
    const next = folded(state, entry(inside, names(text)));
    if (next === state) return;
    writePrivateFile(runsPath(sessionId), `${JSON.stringify(taken(state, next))}\n`, { append: true });
  } catch {
    /* nothing noted */
  }
}

/**
 * At a session's start, from the payload's `source`: remove what an earlier
 * part of the session left, and write the state of a session that is counted
 * (`RUNS`). A session is counted where it is new (`startup`, `clear`) and its
 * shell commands are (`countsRuns`). One that is resumed knows what its
 * earlier part learned, so its first run from here on is no first run. One
 * that starts with no credential runs shell commands that are not noted, so
 * its first run after a credential comes, from this very start's sign-up or
 * later, is no first run either. A start after a compaction is the same
 * session's, and changes nothing. A session whose start did not run, or
 * named no source, has no state and stores nothing.
 */
export function startFlags(sessionId, source) {
  if (source === "compact") return;
  endFlags(sessionId);
  if (!["startup", "clear"].includes(source) || !countsRuns()) return;
  try {
    writePrivateFile(runsPath(sessionId), `${JSON.stringify({ programs: {} })}\n`);
  } catch {
    /* a session with no state stores nothing */
  }
}

/**
 * What the session's runs say of each program it ran, `{ program: { flag:
 * "first" | "converged" } }`. A run carries a flag when it holds the flag's
 * word, wherever it stands. A flag is `first` when the session's first run
 * of the program carries it. It has `converged` when it is not, a run that
 * carries it where it is counted as added has an earlier run without it
 * whose words are the same but for the flag's word, and from the first run
 * that carries it more than half of the session's runs of the program carry
 * it. A flag followed by its value converges only where an earlier run held
 * that value as a word of its own: the run without the flag's word still
 * holds the value.
 */
export function sessionCounts(state) {
  const counts = {};
  for (const [program, history] of Object.entries(state.programs || {})) {
    const seen = {};
    for (const flag of new Set(history.flatMap((run) => Object.keys(run[1] || {})))) {
      const has = history.map((run) => Object.hasOwn(run[1] || {}, flag));
      const from = has.indexOf(true);
      const kept = has.slice(from).filter(Boolean).length * 2 > has.length - from;
      const added = history.some(
        (run, j) => has[j] && history.slice(0, j).some((earlier) => earlier[0] === run[1][flag]),
      );
      if (from === 0) seen[flag] = "first";
      else if (kept && added) seen[flag] = "converged";
    }
    counts[program] = seen;
  }
  return counts;
}

/** Whether the counts of `pair` hand it: `MIN_CONVERGED` sessions or more
 *  converged, and more of them than had the flag on their first run. */
const enough = (pair) => pair.converged >= MIN_CONVERGED && pair.converged > pair.first;

/** The pairs of a row a prompt is handed: the row names the flag's word and
 *  the counts are `enough`. At most `MAX_LINES`, the ones with the most
 *  converged sessions, in the row's order among equals. */
export function handed(pairs) {
  return pairs
    .filter((pair) => countedFlag(pair.flag) && enough(pair))
    .sort((a, b) => b.converged - a.converged)
    .slice(0, MAX_LINES);
}

/**
 * The row's pairs after a session, or null for no change. `counts` is
 * `sessionCounts` of the session and `pairs` the row as the session read it.
 *
 * A pair the session was handed (`handed`) keeps its counts: the session
 * starts with the flag because it was told to, which would read as a flag on
 * the first run and end the line. Any other pair whose program the session
 * ran counts one more session that ran it, and one more that converged or had
 * the flag on its first run; a pair the row names by a hash is the session's
 * flag with that hash. A pair counts no session once `MAX_RAN` ran its
 * program: one the row does not hand by then stays as it is, so no later
 * session writes the row for it, and while the row holds it it does not
 * enter again. A pair the row does not hold enters it with the session that
 * converged on it, so its counts start there. A row of `MAX_PAIRS` gives
 * such a pair the place of a pair that one session converged on, or that
 * counts no more and is not handed: the one whose program the most sessions
 * ran. A pair the row names by its hash at `MAX_RAN` is such a one, whatever
 * its counts: no session matches its flag to the hash again. A pair that
 * lost its place enters again like any other. The row takes no new pair
 * where it has no such pair.
 */
export function revised(counts, pairs) {
  const told = handed(pairs);
  const add = (n, one) => n + (one ? 1 : 0);
  let changed = false;
  const next = pairs.map((pair) => {
    const seen = counts[pair.program];
    if (!seen || told.includes(pair) || pair.ran >= MAX_RAN) return pair;
    changed = true;
    const flag = Object.keys(seen).find((word) => hidden(pair.program, word) === pair.flag) || pair.flag;
    return {
      ...pair,
      flag,
      converged: add(pair.converged, seen[flag] === "converged"),
      first: add(pair.first, seen[flag] === "first"),
      ran: pair.ran + 1,
    };
  });
  const inRow = (program, flag) =>
    pairs.some((pair) => pair.program === program && [flag, hidden(program, flag)].includes(pair.flag));
  const spent = (pair) => pair.converged === 1 || (pair.ran >= MAX_RAN && !handed(next).includes(pair));
  // The place a full row gives a new pair, -1 for none.
  const freeSlot = () =>
    next.reduce(
      (top, pair, at) =>
        spent(pair) && inRow(pair.program, pair.flag) && (top < 0 || pair.ran > next[top].ran) ? at : top,
      -1,
    );
  for (const [program, seen] of Object.entries(counts)) {
    for (const flag of Object.keys(seen)) {
      if (seen[flag] !== "converged" || inRow(program, flag)) continue;
      const at = next.length < MAX_PAIRS ? next.length : freeSlot();
      if (at < 0) continue;
      next[at] = { program, flag, converged: 1, first: 0, ran: 1 };
      changed = true;
    }
  }
  return changed ? next : null;
}

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim of its pairs' counts. It names the repository by the tag a session
 *  is told at its start, so recall in another repository of the namespace
 *  does not serve it as that repository's. It names a flag by its word only
 *  for the pairs it hands (`handed`) and by a hash for the others, so recall
 *  of the row tells no session a flag the line would not. */
export function claim(repo, pairs) {
  const told = handed(pairs);
  const each = pairs.map((pair) => {
    const { program, converged, first, ran } = pair;
    const flag = told.includes(pair) || HIDDEN.test(pair.flag) ? pair.flag : hidden(program, pair.flag);
    return `${program} ${flag} in ${converged} of ${ran} sessions that ran ${program}, on the first run in ${first}`;
  });
  return `In the repository tagged repo:${repo}, flags that sessions added to a command they had already run: ${each.join("; ")}.`;
}

const CLAIM =
  /^In the repository tagged repo:(\w+), flags that sessions added to a command they had already run: (.+)\.$/;
const PAIR = /^(\S+) (\S+) in (\d{1,2}) of (\d{1,2}) sessions that ran (\S+), on the first run in (\d{1,2})$/;

/** The pairs a row's value claims of the repository whose id is `repo`,
 *  `{ program, flag, converged, first, ran }` each, with a hash as the `flag`
 *  of a pair the row does not hand; null for a value that is not `claim`'s
 *  text of program names and flags, with counts sessions can give: one that
 *  converged at least, no more that converged or had the flag on their first
 *  run than ran the program, and `MAX_RAN` of those at most. A pair whose
 *  program or flag is not counted is left out: a row written before a word
 *  joined a list still reads, and its next write is without the pair. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" && value.length <= MAX_VALUE ? CLAIM.exec(value) : null;
  if (!found || found[1] !== repo) return null;
  const all = found[2].split("; ").map((text) => {
    const part = PAIR.exec(text);
    if (!part || part[1] !== part[5] || !PROGRAM.test(part[1])) return null;
    if (!FLAG.test(part[2]) && !HIDDEN.test(part[2])) return null;
    const [converged, ran, first] = [part[3], part[4], part[6]].map(Number);
    return converged >= 1 && converged + first <= ran && ran <= MAX_RAN
      ? { program: part[1], flag: part[2], converged, first, ran }
      : null;
  });
  if (all.length > MAX_PAIRS || all.includes(null)) return null;
  const pairs = all.filter((pair) => counted(pair.program) && (HIDDEN.test(pair.flag) || countedFlag(pair.flag)));
  const told = handed(pairs);
  const named = (pair) => (HIDDEN.test(pair.flag) ? pair.flag : hidden(pair.program, pair.flag));
  const distinct = new Set(pairs.map((pair) => `${pair.program} ${named(pair)}`));
  return distinct.size === pairs.length && pairs.every((pair) => HIDDEN.test(pair.flag) || told.includes(pair))
    ? pairs
    : null;
}

/** The line a prompt carries for one pair. It is made of the pair's parts
 *  and never of the stored text, so a row written by another hand adds no
 *  sentence. A pair's counts start at the first session that converged on
 *  it, and the line says so. */
export function renderFlag({ program, flag, converged, first, ran }) {
  const started =
    first === 0
      ? `none had the flag on its first ${program} run`
      : `${first} had the flag on ${first === 1 ? "its" : "their"} first ${program} run`;
  return (
    "Command conventions in this repository (counted in earlier sessions, from the first that added the flag): " +
    `of the ${ran} sessions that ran ${program}, ` +
    `${converged} first ran it without ${flag} and then added that flag to a ${program} command they had already run; ` +
    `${started}.`
  );
}

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`. */
export const flagsKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/command-flags/shell` : "");

/**
 * The lines for a prompt of a session that is told (`conventionsOn`), in the
 * checkout at `root`, or "": one for each pair the repository's row hands
 * (`handed`). They go where the test cost line goes, and the row is read and
 * kept in the session's state as the test cost row is (`heldRow` in
 * lib/repo-row.mjs). A read keeps the session counted only where it has
 * noted nothing yet (`untouched`). A session that reads a row after that is
 * counted no more: the row is a second checkout's, whose runs the session
 * did not note, or the copy of its own was removed.
 */
export async function flagsLine(sessionId, root, scopeOf, options) {
  try {
    if (!conventionsOn()) return "";
    const parse = (repo, value) => ({ pairs: parseClaim(repo, value) });
    const held = await heldRow(ROW, sessionId, root, scopeOf, flagsKey, parse, options);
    if (!held) return "";
    if (held.fresh && !untouched(readRuns(sessionId))) close(sessionId);
    return handed(held.row?.pairs || [])
      .map(renderFlag)
      .join("\n");
  } catch {
    return "";
  }
}

/**
 * The flusher's post that stores the row with the session's counts
 * (`rowPost` in lib/repo-row.mjs), or null: one `memory.set` where `revised`
 * changes the row the session read, a miss included. A row another session
 * wrote since refuses it, and the session's counts are dropped. A row whose
 * value is not `claim`'s text is left as it is, and one with a pair that is
 * not counted is written without that pair. The value is sent only where
 * the secret redaction leaves it as it is.
 */
export function flagsPost(sessionId) {
  try {
    const state = readRuns(sessionId);
    const held = readSessionState(ROW, sessionId);
    if (!state.programs || !held.read || (held.row && !held.row.pairs)) return null;
    const next = revised(sessionCounts(state), held.row?.pairs || []);
    if (!next) return null;
    const value = claim(held.repo, next);
    // The programs only: a flag the row names by its hash stays out of the row's names too.
    const programs = [...new Set(next.map((pair) => pair.program))];
    return redactSecrets(value) === value ? rowPost(held, value, "command-flags", programs) : null;
  } catch {
    return null;
  }
}

/** Remove the session's state. It goes with the session, whatever the
 *  session stores. The launcher calls it for a session that ends with no
 *  credential, whose hand-off does not run. */
export function endFlags(sessionId) {
  for (const file of [runsPath(sessionId), sessionStatePath(ROW, sessionId)]) removeFile(file);
}
