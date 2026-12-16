// What a slow shell call costs in this repository, told to a session before
// it starts one: a build, a type check or a test run of any program that
// takes a minute or more. A session that does not know the cost starts the
// call with the default timeout, has it cut or moved to the background there,
// and spends model requests waiting for it.
//
// The clock is the host's: Claude Code hands the hook of a shell call the
// time the call ran (`duration_ms`) and marks one that reached its timeout.
// The launcher (hooks/loom-record.mjs) notes a call that took a minute or
// reached its timeout (`noteCall`), in the session's private state, from the
// prompt that read the repository's row on, where the session's commands are
// counted (`countsRuns` in lib/test-report.mjs). hooks/loom-prompt-rows.mjs
// reads that one memory row by its key at a bug report and prints one line
// for the row's two entries (`commandsLine`). At the session's end
// hooks/loom-session-memory.mjs hands the row with the session's measures to
// the flusher (`commandsPost`) and removes the session's state
// (`endCommands`).
//
// The time is the call's, and a call often holds more than one command: an
// edit, a type check and a test run, or a build and an echo of its status.
// So a call is named by the programs it ran whose time is the repository's
// (`leadsOf`), and the row says what a call that ran those programs can take.
// A call is read as lib/command-flags.mjs reads one (`commandsOf`): its
// simple commands, each by the first stage of its pipeline. Each command is
// one of three (`lead`):
//
// - quick, whatever the repository: one of a closed list (`QUICK`,
//   `READ_PROGRAMS`) of shell builtins and programs that read or move files,
//   and a git command that works on the checkout alone, each named by its
//   bare name; an interpreter given its script inline, by any path. It adds
//   nothing to the call's name.
// - timed: a bare program name that lib/command-flags.mjs counts, or one of
//   `RUNNERS`, a build tool or a package runner, which that library leaves
//   out for their flags. It is named by the program and the bare words that
//   follow it at once, two at most: lower-case letters, digits and `:_-`, a
//   subcommand, a target or a script's name (`cargo test`, `npm run build`,
//   `make check`). `python -m <module>` stands as the program, for a module
//   with no dot that is itself timed (`python -m pip` is not). A program
//   written as a plain path is named by the path's last part (`./gradlew
//   test` is `gradlew test`). Flags, paths and every later word are left
//   out: two calls that differ in them are one. A name that would say
//   nothing of what ran is no name. There are three, each with a word after
//   it: a runner that is the call's program or that a word before it
//   starts (`make -j8 check`, `npm --prefix web run build`,
//   `uv run make -j8 check`), where a redirect after it leaves the runner
//   (`make > build.log`); the `run` of a tool whose `run` takes a program
//   or a file (`RUN_TAKES`: `uv run --extra dev pytest`,
//   `go run ./cmd/server`) and the `exec` of `npm`, `pnpm`, `yarn` or `bun`
//   by any of its spellings, `npm x`, `bun x`, `pnpm dlx` and `yarn dlx`
//   (`EXEC_WORDS`: `npm exec -- tsc`,
//   `pnpm dlx --package typescript tsc`); and a shell, an interpreter or a
//   wrapper that a word before it starts (`starts`:
//   `uv run python scripts/build.py`, `npx tsx build.ts`,
//   `pnpm exec node build.js`). `npx`, `bunx`, `uvx` and `pnpx` start a
//   program only as the call's program or after a word that starts one.
//   Any other word after a program is its own: a target, a script, a
//   folder or a filter (`make eval`, `npm run profile`, `tox run`,
//   `vitest run`, `mypy python`). Not known: a wrapper outside these lists
//   (`corepack npx tsx build.ts` is `corepack npx tsx`), `uv tool run`, and
//   `cargo make` before a flag (`cargo make --no-workspace build` is
//   `cargo make`).
// - of unknown cost: a wrapper, a shell or an interpreter given a script
//   file, a program that acts outside the checkout, a wait. The call's time
//   may be that command's, so the call is not noted.
//
// A call is not noted either where it is not read (a substitution, a loop),
// where a `&` puts a part of it in the background, or where it names no
// timed program or more than three. Every command of a call's text names
// it, whether or not the shell ran it: `make build || make clean` is a call
// of both.
//
// The row keeps the longest time a call of the same programs took, whether
// it failed or not, or the longest timeout such a call ran past where none
// ended after longer. A build that finds its outputs made and a test run
// that finds its results cached end sooner, so a shorter call lowers nothing.
//
// A call whose one timed program is a pytest run of one test file, in a
// session that has the test report, is the test cost row's
// (lib/test-cost.mjs), and is not noted here.
//
// The row is the namespace's: who can write there can store an entry. What
// such an entry can make the line say is bounded by what is read back
// (`parseClaim`): `MAX_CALLS` entries of `MAX_LEADS` names, each one that
// `lead` itself would give (a program name, for python `-m` and a module
// name, and two short lower-case words), and a cost of `MAX_SECONDS` at
// most.
//
// What leaves the machine is the names of the timed programs of each call
// and seconds, under the repository's id, where the secret redaction leaves
// the row's text as it is. A bare word after a program is part of its name,
// a folder of one lower-case word too (`pytest tests`). No other flag than
// python's `-m` is, and no word with a `/`; a `.` only in an interpreter's
// version (`python3.11`). The session's state holds the same names and no
// other text of a command.

import path from "node:path";

import { commandsOf, INTERPRETER, KEYWORDS, MAX_CALL, OTHER_COMMAND, OUTSIDE, own, PROGRAM } from "./command-flags.mjs";
import { pathUnder, redactSecrets } from "./loom-client.mjs";
import { heldRow, rowPost } from "./repo-row.mjs";
import { READ_PROGRAMS } from "./shell-command.mjs";
import {
  apart,
  CALL_TIMEOUT_SECONDS,
  MAX_CALL_TIMEOUT_SECONDS,
  MIN_WHOLE_SECONDS,
  neededSeconds,
} from "./test-cost.mjs";
import { fileRun } from "./test-gate.mjs";
import { conventionsOn, seenReport } from "./test-report.mjs";
import { readPrivateFile, readSessionState, removeFile, sessionStatePath, writePrivateFile } from "./tmp-state.mjs";

const wordSet = (words) => new Set(words.split(" "));

// Programs whose time is the repository's and that lib/command-flags.mjs
// leaves out: a build tool and a package runner.
export const RUNNERS = wordSet(
  "npm pnpm yarn cargo go make just rake tox nox invoke ninja cmake gradle mvn bazel " +
    "uv poetry pdm hatch pipenv npx bunx uvx pnpx deno bun swift dart",
);
// The runners whose next word is a program (`npx tsc`), those whose `run`
// takes one (`uv run pytest`), those with a word of their own that does
// (`pnpm exec tsc`, `bun x vite`: any other word after them is a script's
// name), and those whose `run` takes a program, a script or a file.
const LAUNCHERS = wordSet("npx bunx uvx pnpx");
const RUN_LAUNCHERS = wordSet("uv poetry pdm hatch pipenv");
const EXEC_WORDS = new Map([
  ["npm", wordSet("exec x")],
  ["pnpm", wordSet("exec dlx")],
  ["yarn", wordSet("exec dlx")],
  ["bun", wordSet("exec x")],
]);
const RUN_TAKES = new Set([...RUN_LAUNCHERS, ...wordSet("npm pnpm yarn bun deno go cargo swift dart bazel")]);
// A command whose time is not the repository's, beside the programs that
// only read (`READ_PROGRAMS`): a shell builtin, a program that moves files
// or says what the machine is, a feeder of a pipeline.
const QUICK = wordSet(
  "false : export unset set source . test [ date rm mkdir cp mv touch ln chmod type " +
    "exit return ulimit umask trap read local declare shift yes shopt alias hash let readonly typeset " +
    "printenv jq file ps whoami uname nproc realpath readlink md5sum sha256sum fd ag ack",
);
// The git commands that work on the checkout alone.
const QUICK_GIT = wordSet("status diff log show add stash checkout restore branch rev-parse apply reset");
// A program that only waits.
const IDLE = wordSet("sleep wait");
// What an interpreter is given in place of a script file: a script in the
// call's own text.
const INLINE = /^(?:-c|-|<<.*)$/;
const SUB = /^[a-z][a-z0-9:_-]{0,39}$/;
const MODULE = /^[A-Za-z_]\w*$/;
// A program written as a path: no redirect and no assignment is one.
const PATH_WORD = /^[\w./+@-]+$/;
// A redirect, as a word of a command.
const REDIRECT = /^\d*[<>]/;
const MAX_SUBS = 2;
const MAX_LEAD = 120;
const MAX_LEADS = 3;
// The entries a row holds: the ones a prompt is told.
const MAX_CALLS = 2;
// The longest a call is taken to run: beyond any timeout a call can ask for.
const MAX_SECONDS = 3600;
const MAX_VALUE = 1024;

// The session's noted calls, one line each: `{ leads, seconds, cut }`, with
// `cut` for a call that reached its timeout. A call adds one line and
// rewrites none, so calls whose hooks run at the same time are all noted.
const CALLS = "command-cost";
const callsPath = (sessionId) => sessionStatePath(CALLS, sessionId, { ext: ".jsonl" });
// The repository's row as the session read it (`heldRow` in
// lib/repo-row.mjs). Its `entries` are null for a value that is not `claim`'s
// text.
const ROW = "command-cost-row";

/** Whether calls of `program` are timed. */
const timed = (program) =>
  !IDLE.has(program) && (RUNNERS.has(program) || !(OTHER_COMMAND.has(program) || OUTSIDE.has(program)));

/**
 * What the `words` of one simple command add to the name of its call (the
 * rules are above): the name of a timed program, "" for a quick command, and
 * null for one of unknown cost. A quick program written as a path is of
 * unknown cost: `./test` is the repository's script. So is a first word
 * with a `/` that is no plain path (`2>/tmp/log`, `PATH+=:tools/bin`), a
 * module that is not timed, a name over
 * `MAX_LEAD`, one with a shell keyword as a word, which no call that is read
 * holds, and one the secret redaction changes. A name this gives reads back
 * as itself, which is how a row's entry is known for one (`parseClaim`).
 */
function lead(words) {
  const [first, ...rest] = words;
  const program = first.slice(first.lastIndexOf("/") + 1);
  const bare = first === program;
  if (!bare && !PATH_WORD.test(first)) return null;
  if (bare && program === "git") return QUICK_GIT.has(rest[0]) ? "" : null;
  if (QUICK.has(program) || READ_PROGRAMS.has(program)) return bare ? "" : null;
  const named = [program];
  if (INTERPRETER.test(program)) {
    if (!rest.length || INLINE.test(rest[0])) return "";
    if (rest[0] !== "-m" || !MODULE.test(rest[1] || "") || !timed(rest[1])) return null;
    named.push(...rest.splice(0, 2));
  } else if (!PROGRAM.test(program) || !timed(program)) return null;
  const head = named.length;
  while (named.length - head < MAX_SUBS && SUB.test(rest[0] || "")) named.push(rest.shift());
  // A name that says nothing of what ran, where a word follows it (the three
  // are above). `starts(i)`: the word after `named[i]` is a program. A
  // launcher after any other word is that word's target (`make npx`).
  const starts = (i) =>
    (LAUNCHERS.has(named[i]) && (i === head - 1 || starts(i - 1))) ||
    (named[i] === "run" && RUN_LAUNCHERS.has(named[i - 1])) ||
    Boolean(EXEC_WORDS.get(named[i - 1])?.has(named[i]));
  const at = named.length - 1;
  const last = named[at];
  const runner = RUNNERS.has(last) && (named.length === head || starts(at - 1));
  const run = last === "run" && RUN_TAKES.has(named[at - 1]);
  const started = starts(at - 1) && (OTHER_COMMAND.has(last) || INTERPRETER.test(last));
  const empty = runner || run || starts(at) || started;
  if (empty && rest.length && !(runner && REDIRECT.test(rest[0]))) return null;
  const name = named.join(" ");
  const plain = name.length <= MAX_LEAD && !named.some((word) => KEYWORDS.has(word)) && redactSecrets(name) === name;
  return plain ? name : null;
}

/** What the shell call `command` is named by: its `leads`, the distinct
 *  names of the timed programs it ran, sorted, and the folder the `cd` that
 *  starts the call changed to (`dir`, "" for none). null for a call that is
 *  not noted (the rules are above). */
export function leadsOf(command) {
  const text = String(command || "");
  const parts = text.length <= MAX_CALL ? commandsOf(text)?.filter((one) => one.words.length) : null;
  if (!parts?.length || parts.some((one) => one.background)) return null;
  const all = parts.map((one) => lead(one.words));
  if (all.includes(null)) return null;
  const leads = [...new Set(all.filter(Boolean))].sort();
  return leads.length && leads.length <= MAX_LEADS ? { leads, dir: parts[0].cwd } : null;
}

/** The seconds after which the call of `payload` reached its timeout, 0 for
 *  a call that ended before it: the host moved it to the background there
 *  (`timedOutAfterMs`) or ended it, and says so in the failure's text. */
function cutAfter(payload) {
  const moved = Number(payload.tool_response?.timedOutAfterMs);
  if (moved > 0) return moved / 1000;
  return /^Command timed out after /m.test(String(payload.error || "")) ? payload.duration_ms / 1000 : 0;
}

/**
 * Note the shell call of `payload`, a PostToolUse or PostToolUseFailure of
 * the Bash tool, in the session's state: where the host gave the call's
 * time or the timeout it was moved to the background at, the call took
 * `MIN_WHOLE_SECONDS` or reached a timeout that long and
 * no more than `MAX_SECONDS`, it ran in the foreground until it ended or
 * reached its timeout (a call the person stopped or moved to the background
 * has no time of its own), it has a name (`leadsOf`), and it ran in the
 * checkout of the row the session read. The payload's folder is the
 * session's before the call or after it, so both that folder and the one
 * the call's `cd` leads to from it are the checkout's own (`own` in
 * lib/command-flags.mjs). A call whose one timed program is a pytest run of
 * one test file is the test cost row's in a session that has the report.
 */
export function noteCall(sessionId, payload) {
  try {
    const input = payload.tool_input || {};
    const reply = payload.tool_response || {};
    const over = cutAfter(payload);
    const seconds = Math.round(over || payload.duration_ms / 1000);
    const stopped = payload.is_interrupt || reply.interrupted || (reply.backgroundTaskId && !over);
    const whole = seconds >= MIN_WHOLE_SECONDS && seconds <= MAX_SECONDS;
    if (!sessionId || !whole || input.run_in_background || stopped) return;
    const held = readSessionState(ROW, sessionId);
    const found = held.read ? leadsOf(input.command) : null;
    if (!found || (found.leads.length === 1 && seenReport(sessionId) && fileRun(input.command))) return;
    const cwd = payload.cwd || process.cwd();
    const inside = (at) => own(held.root, pathUnder(held.root, at));
    if (!inside(cwd) || !inside(path.resolve(cwd, found.dir))) return;
    const call = { leads: found.leads, seconds, cut: over > 0 };
    writePrivateFile(callsPath(sessionId), `${JSON.stringify(call)}\n`, { append: true });
  } catch {
    /* nothing noted */
  }
}

/** The session's calls, in order; a last line with no line end is being
 *  written, and is not read. */
function readCalls(sessionId) {
  try {
    return readPrivateFile(callsPath(sessionId))
      .split("\n")
      .slice(0, -1)
      .map((line) => JSON.parse(line));
  } catch {
    return [];
  }
}

/** What two calls of the same programs share: no name holds the character. */
const keyOf = (leads) => leads.join("\0");

/**
 * What a session's `calls` say of each set of programs, `{ leads, ended?,
 * over? }`: the seconds of its longest call that ended, and the longest
 * timeout a call of it reached.
 */
export function measured(calls) {
  const sets = new Map();
  for (const { leads, seconds, cut } of calls) {
    const seen = sets.get(keyOf(leads)) || { leads };
    const part = cut ? "over" : "ended";
    sets.set(keyOf(leads), { ...seen, [part]: Math.max(seen[part] ?? 0, seconds) });
  }
  return [...sets.values()];
}

/** What an entry of a row costs, in seconds: a measure, or the timeout its
 *  call ran past. */
const cost = (entry) => entry.seconds ?? entry.over;

/**
 * The entry of a set of programs after a session, from the row's `entry`
 * (null for a set the row does not hold) and what the session `seen` of it
 * (`measured`): `entry` itself for no change.
 *
 * A call that ended after longer than the entry holds raises the measure,
 * where the entry has none or one more than a quarter and two seconds below
 * (`apart`). A timeout a call reached that is longer than what the entry
 * holds takes the measure's place. Nothing lowers an entry.
 */
function revisedEntry(entry, seen) {
  let { seconds, over } = entry || {};
  const raised = seen.ended > (seconds ?? over ?? 0) && (seconds === undefined || apart(seen.ended, seconds));
  if (raised) [seconds, over] = [seen.ended, undefined];
  if (seen.over > (seconds ?? over ?? 0)) [seconds, over] = [undefined, seen.over];
  const same = entry && seconds === entry.seconds && over === entry.over;
  return same ? entry : { leads: seen.leads, ...(over === undefined ? { seconds } : { over }) };
}

/**
 * The row's entries after a session, or null for no change. `seen` is what
 * the session measured (`measured`) and `entries` the row as the session
 * read it. An entry the session measured is revised (`revisedEntry`). A set
 * of programs the row does not hold enters it: into a free place of the
 * row's `MAX_CALLS`, else in the place of the row's cheapest entry where it
 * costs over a quarter more.
 */
export function revised(seen, entries) {
  const of = (entry) => seen.find((one) => keyOf(one.leads) === keyOf(entry.leads));
  const next = entries.map((entry) => (of(entry) ? revisedEntry(entry, of(entry)) : entry));
  let changed = next.some((entry, at) => entry !== entries[at]);
  for (const one of seen) {
    if (entries.some((entry) => of(entry) === one)) continue;
    const fresh = revisedEntry(null, one);
    const least = next.reduce((low, entry, at) => (low < 0 || cost(entry) < cost(next[low]) ? at : low), -1);
    if (next.length < MAX_CALLS) next.push(fresh);
    else if (cost(fresh) > cost(next[least]) * 1.25) next[least] = fresh;
    else continue;
    changed = true;
  }
  return changed ? next : null;
}

/** The programs of a call, as a sentence names them. */
const ran = (leads) => leads.map((one) => `\`${one}\``).join(" and ");

/** The row's value for the repository whose id is `repo`: one plain-text
 *  claim. It names the repository by the tag a session is told at its start,
 *  so recall in another repository of the namespace does not serve it as
 *  that repository's. */
export function claim(repo, entries) {
  const each = entries.map(({ leads, seconds, over }) => {
    const took = seconds === undefined ? `ran past a timeout of ${over} s` : `can take about ${seconds} s`;
    return `a call that ran ${ran(leads)} ${took}`;
  });
  return `In the repository tagged repo:${repo}, shell calls that take a minute or more: ${each.join("; ")}.`;
}

const CLAIM = /^In the repository tagged repo:(\w+), shell calls that take a minute or more: (.+)\.$/;
const ENTRY = /^a call that ran `([^`]+(?:` and `[^`]+){0,2})` (can take about|ran past a timeout of) (\d{1,4}) s$/;

/** The entries a row's value claims of the repository whose id is `repo`,
 *  `{ leads, seconds | over }` each; null for a value that is not `claim`'s
 *  text: a cost under `MIN_WHOLE_SECONDS` or over `MAX_SECONDS`, a set of
 *  programs twice, or more entries than `MAX_CALLS`. An entry with a program
 *  that is not its own name (`lead`), as one this version does not time, or
 *  whose programs are not in `leadsOf`'s order, is left out, and the next
 *  session that writes the row drops it. */
export function parseClaim(repo, value) {
  const found = typeof value === "string" && value.length <= MAX_VALUE ? CLAIM.exec(value) : null;
  if (!found || found[1] !== repo) return null;
  const all = [];
  for (const text of found[2].split("; ")) {
    const part = ENTRY.exec(text);
    const took = Number(part?.[3]);
    if (!part || took < MIN_WHOLE_SECONDS || took > MAX_SECONDS) return null;
    const leads = part[1].split("` and `");
    const named = leads.every((one) => lead(one.split(" ")) === one);
    if (!named || keyOf([...new Set(leads)].sort()) !== keyOf(leads)) continue;
    all.push({ leads, ...(part[2] === "can take about" ? { seconds: took } : { over: took }) });
  }
  const distinct = new Set(all.map((entry) => keyOf(entry.leads)));
  return all.length <= MAX_CALLS && distinct.size === all.length ? all : null;
}

/** What a prompt's line says of one entry. It is made of the entry's parts
 *  and never of the stored text, so a row written by another hand adds no
 *  sentence. */
export function renderCall({ leads, seconds, over }) {
  const named = `A shell call that ran ${ran(leads)}`;
  if (seconds === undefined) return `${named} ran past a timeout of ${over * 1000} ms.`;
  const timeout = neededSeconds(seconds);
  const limit =
    timeout <= MAX_CALL_TIMEOUT_SECONDS
      ? `the default ${CALL_TIMEOUT_SECONDS * 1000} ms`
      : `the longest a call can ask for, ${MAX_CALL_TIMEOUT_SECONDS * 1000} ms`;
  const needs =
    timeout > CALL_TIMEOUT_SECONDS ? `; it may need a timeout of about ${timeout * 1000} ms, more than ${limit}` : "";
  return `${named} can take about ${seconds} s${needs}.`;
}

/** The program a name starts with, the module for an interpreter's:
 *  `pytest` of `python -m pytest`. */
const programOf = (name) => {
  const [first, flag, module] = name.split(" ");
  return flag === "-m" ? module : first;
};

/** The key of the row of the repository of `scope` (`resolveScope`), "" for a
 *  checkout with no remote: `<scope>/<kind>/<id>`. */
export const commandsKey = (scope) => (scope?.repo?.id ? `repo:${scope.repo.id}/command-cost/shell` : "");

/**
 * The line for a prompt of a session that is told (`conventionsOn` in
 * lib/test-report.mjs), in the checkout at `root`, or "": what the
 * repository's row says of each of its entries. It goes under the
 * command conventions lines, and the row is read and kept in the session's
 * state as theirs is (`heldRow` in lib/repo-row.mjs). A read of the row
 * drops the calls noted so far: they are another checkout's.
 */
export async function commandsLine(sessionId, root, scopeOf, options) {
  try {
    if (!conventionsOn()) return "";
    const parse = (repo, value) => ({ entries: parseClaim(repo, value) });
    const held = await heldRow(ROW, sessionId, root, scopeOf, commandsKey, parse, options);
    if (held?.fresh) removeFile(callsPath(sessionId));
    const told = (held?.row?.entries || []).map(renderCall);
    return told.length ? `Command cost in this repository (measured in earlier sessions). ${told.join(" ")}` : "";
  } catch {
    return "";
  }
}

/**
 * The flusher's post that stores the row with what the session measured
 * (`rowPost` in lib/repo-row.mjs), or null: one `memory.set` where `revised`
 * changes the row the session read, a miss included. The session's calls
 * are that row's checkout's: a read of another row drops them
 * (`commandsLine`). A row another session wrote since refuses it. A row
 * whose value is not `claim`'s text is left as it is. The value is sent only
 * where the secret redaction leaves it as it is.
 */
export function commandsPost(sessionId) {
  try {
    const held = readSessionState(ROW, sessionId);
    const calls = held.read && !(held.row && !held.row.entries) ? readCalls(sessionId) : [];
    const next = calls.length ? revised(measured(calls), held.row?.entries || []) : null;
    if (!next) return null;
    const value = claim(held.repo, next);
    const programs = [...new Set(next.flatMap((entry) => entry.leads.map(programOf)))];
    return redactSecrets(value) === value ? rowPost(held, value, "command-cost", programs) : null;
  } catch {
    return null;
  }
}

/** Remove the session's state. It goes with the session, whatever the
 *  session stores. */
export function endCommands(sessionId) {
  for (const file of [callsPath(sessionId), sessionStatePath(ROW, sessionId)]) removeFile(file);
}
