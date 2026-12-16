"""The fix record: the one memory a coding session leaves of a change its tests passed on.

A later session in the same code saves most when a memory says where an earlier fix
was (the file and the definition), what the cause was, and which command ran the tests
that cover it. A session capture cannot say all of that: it holds what the user and the
assistant said and no tool call, so neither the files the session edited nor the command
that ran its tests is in it. Both are in the session's tool observations
(`observe.record`), and `session_activity` reads them there.

The record is written only for a session that changed a file other than a test and, after
its last change, saw a test run pass. The changed files are the ones the client found
changed in the checkout when the session ended, each with the time it was last written,
whatever wrote them; a client that reports none is read by its edit tool's calls, without
the ones on a file it created once its last test run was over (`_edits`). A test
run is a command that names a runner, or one that does more than show text and whose
output closes with a runner's summary; one made with the change stashed is none
(`_stashed`). The extractor is then asked for one fact that states the cause and names
the changed definitions beside their files, which is what the code link pass links a
memory by; `settle` keeps at most one, checks it against the edits, keys it by its
session and the definitions it names and ends it with the commands that passed (nothing
checks that those tests exercise the changed definitions). A record it leaves out stays
as its cause, a fact tagged as true of the code before the session's change
(`_cause_fact`). A run whose result the observation does not show (its summary lies in
the part of the output that was not stored, or the command ran the tests more than once
and only the end of its output was stored) counts as no pass: a record that claims a pass
nobody saw costs the next session more than a missing one.

The extractor may leave no record, and on a deployment that turned the model calls of a
session capture off none is asked. A client that reads the checkout names the definitions
the change is in, beside each changed file, and `written` then states a record from them
and the commands that passed: where the change is and which tests passed on it, without
the cause.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from itertools import pairwise
from typing import Any

from server.code.domain.anchor import mentions
from server.code.domain.index.test_gate import is_test_path
from server.memory.domain.files import detect_value_files

FIX_RECORD_TAG = "fix-record"
# On a claim its session's edits made untrue (`session_change`): the cause of a record.
SESSION_CHANGE_TAG = "session-change"
KEY_PREFIX = "fix_record_"
# a key is at most 64 characters: the prefix, the names, an underscore and eight of hash
_SLUG_CHARS = 44
# the test commands a record carries, the latest ones, and how much of each
_MAX_COMMANDS = 3  # not a setting: a record's stored text is built from it
_COMMAND_CHARS = 240
# The files a record stated without a model names, and the definitions of each: the
# bounds of `changed_files[].definitions` on the wire, which the plugins send within.
_MAX_PLACES = 6  # not a setting: a record's stored text is built from it
MAX_NAMES = 4  # not a setting: the wire contract's bound
NAME_CHARS = 120
# A definition's name and a path as a record can state them: a name the code link pass
# reads between backticks, a path with no character that ends one.
_NAME = re.compile(rf"[A-Za-z_$][\w$.]{{0,{NAME_CHARS - 1}}}")
_PATH = re.compile(r"[\w@+.-]+(?:/[\w@+.-]+)*")

# One string of a JSON array, and the comma before it.
_ARGUMENT = re.compile(r'\s*,?\s*"((?:[^"\\]|\\.)*)"?')
_SHELL = re.compile(r"(?:^|/)(?:ba|z|da)?sh$")
# Where a line opens a here-document, and the word that ends it.
_HEREDOC = re.compile(r"(?<!<)<<(?!<)-?\s*['\"]?(\w+)")
_INPUT = re.compile(r"\ninput: (.*?)(?=\n(?:error|output): |\Z)", re.S)
_ERROR = re.compile(r"\nerror: (.*?)(?=\noutput: |\Z)", re.S)
_OUTPUT = re.compile(r"\noutput: (.*)\Z", re.S)
# The colour a runner prints its summary in, as the terminal gets it and as JSON escapes it.
_COLOUR = re.compile(r"(?:\x1b|\\u001b)\[[0-9;]*m")
# A command that runs tests: a runner by name, or a build tool's test target, also as
# the first word of a quoted script (`bash -lc "pytest -q"`).
_TEST_RUNNER = re.compile(
    r"(?:^|[\s;&|(/.\"'])(?:"
    r"pytest|py\.test|tox|nox|unittest|runtests(?:\.py)?|manage\.py\s+test"
    r"|(?:npm|pnpm|yarn|bun)\s+(?:run\s+)?test|jest|vitest|mocha|node\s+--test"
    r"|go\s+test|cargo\s+(?:nextest|test)|ctest|make\s+(?:check|test)[\w-]*"
    r"|(?:mvn|mvnw|gradle|gradlew)\s[^|;&\n]*\btest|rspec|phpunit|dotnet\s+test"
    r")(?=$|[\s;&|)\"'])"
)
# The summary a runner closes a run with, which makes a command a test run whatever it
# is called (a project's own script, `python -c "import pkg; pkg.test()"`): unittest's
# `Ran 3 tests in 0.2s`, counts beside the time the run took (pytest's `2 passed in
# 0.03s`, also behind a runner's own words and broken over two lines: `tests finished: 61
# passed, 2 expected to fail, in 2.73 seconds`), and `3 tests, 0 failures`. A script that
# prints `All tests passed` shows none: what it ran is not known.
_COUNTS = r"\b\d+ (?:passed|failed|errors?)\b[^\n]*\n?[^\n]*\bin [\d.]+ ?s(?:econds?)?\b"
_SUMMARY = re.compile(
    rf"^Ran \d+ tests? in [\d.]+s\s*$|{_COUNTS}"
    r"|^\s*\d+ (?:examples?|tests?|runs?), (?:\d+ assertions, )?\d+ failures?\b",
    re.M,
)
# A command that runs nothing: each of its parts only shows text or waits. What it prints
# may hold a summary (the log of an earlier run, a test file, a diff) of a run that was
# not made by it, nor after the session's last change. A quoted word is no part of its
# own (`grep -E "passed|failed" t.log`), and the braces of a group are no command (`{ cat
# t.log; } 2>&1 | tail -5`). Nor are the words of a loop or a test that waits for a
# background run to end, or a time limit on it (`until grep -q passed t.log; do sleep 5;
# done`, `while kill -0 $PID; do sleep 5; done`, `for i in 1 2; do [ -f ok ] && break;
# sleep 9; done`, `timeout 60 bash -c '...'`).
_QUOTED = re.compile(r"'[^']*'|\"(?:[^\"\\]|\\.)*\"")
_PART = re.compile(r"&&|\|\||[;|\n]")
# The words a command may stand under: those of a loop's body or a condition, and a time
# limit.
_UNDER = r"do|if|then|else|elif|!|timeout\s+\S+"
_SHOWS = re.compile(
    rf"\s*(?:\{{\s+)?(?:(?:until|while|{_UNDER})\s+)*"
    r"(?:(?:cat|tail|head|less|more|grep|rg|wc|ls|git|sed\s+-n|echo|cd|sleep|wait|\}"
    r"|pgrep|ps|kill\s+-0|test|\[|true|:|break|done|fi|for\s+\w+\s+in)(?:\s|$)"
    r"|(?:do|then|else|\{)\s*$)"
)
# A `git stash` command with the word after it on its line, where it has one. Options of
# `git` may stand before `stash`, `-C` and `-c` with their value (`git -C repo stash`),
# eight at most, which keeps the read linear on a run of `-git` words. An option is read
# whole, so the value of `-c` is never the command (`git -c stash.showStat=false log`).
_STASH = re.compile(r"\bgit[ \t]+(?:(?>-[Cc][ \t]+\S+|-\S+)[ \t]+){0,8}stash\b(?:[ \t]+([a-z]+))?")
# The stash commands that bring a change back, and the ones that leave the tree as it is.
# Any other (`git stash`, `push`, `save`, `-u`) is read as putting the session's change
# away, one that stashes a part of it (`--keep-index`, a path) too.
_STASH_BACK = frozenset({"pop", "apply", "branch"})
_STASH_IDLE = frozenset({"list", "show", "drop", "clear", "create", "store", "export", "import"})
# Where a pipeline ends. Its stages, which `|` joins, run once, together.
_PIPELINE_END = re.compile(r"&&|\|\||[;\n]")
# A line end after `&&`, `||` or `|`, where the shell reads on: it joins nothing itself.
_READS_ON = re.compile(r"(?:(?<=&&)|(?<=\|))[ \t]*\n\s*")
# The script a shell is handed in quotes (`bash -lc "pytest a; pytest b"`), whose parts are
# parts of the command. The shell may be named by its path, one that starts at the home
# folder or a variable too (`/bin/sh -c '...'`, `~/bin/sh`, `$HOME/bin/sh`,
# `${HOME}/bin/sh`): the path goes with the call, so nothing of it hides the script's first
# word. Quoted text whose closing quote does not end its word is not the whole script
# (`bash -c 'cd '\''my repo'\'' && ./run'`, where the shell joins what follows), and such
# a call stays a part of its own.
_HANDED = re.compile(
    r"(?<![\w./~${}-])(?:[\w./~${}-]*/)?(?:ba|z|da)?sh\s+-l?c\s+"
    r"(?:'([^']*)'|\"((?:[^\"\\]|\\.)*)\")(?=[\s;&|()<>`]|$)"
)
_ESCAPED = re.compile(r"\\(.)")  # an escaped character of a double-quoted script
# A part that opens a loop, whose body runs once for each of its items, with the group it
# may open in (`{ for t in a b; do pytest $t; done; } 2>&1 | tail -5`) and the words it
# may stand under (`if [ -d tests ]; then for t in a b; do pytest $t; done; fi`).
_LOOP = re.compile(rf"\s*(?:[{{(]\s*|(?:{_UNDER})\s+)*(?:for|while|until)\s")
# The summary a runner closes a clean run with. A line it prints for one test, file or
# package (`ok 1 - adds`, `PASS src/a.test.js`, `ok  pkg/a 0.2s`) is none: a failure
# may follow it, and a run that prints nothing else at its end (`go test`) shows no pass.
_PASSED = re.compile(
    r"^\s*(?:=+ )?(?:\d+ passed\b|OK(?: \([^)\n]*\))?[ \t\r]*$|# fail 0\b"
    r"|Tests:\s+(?:\d+ \w+, )*\d+ passed\b"
    r"|\d+ (?:examples?|tests?|runs?), (?:\d+ assertions, )?0 failures\b)"
    r"|\b\d+ passed\b[^\n]*\n?[^\n]*\bin [\d.]+ ?s(?:econds?)?\b",
    re.M,
)
# A summary a failure may still follow (one per test binary, a passing count ahead of
# the failing one): a pass only in an output stored whole.
_PASSED_SO_FAR = re.compile(r"^\s*(?:test result: ok\b|\d+ passing\b)", re.M)
# Where a client or the server cut a text it stored. Of what a command printed a client
# keeps the end, or the start alone, and the server the start and the end: a closing
# summary is read only after the last cut, since one before it may be an earlier
# command's (`pytest a && pytest b`). Of a long command a client keeps both ends.
_CUT = re.compile(r"…\[(?:truncated|\d+ chars elided)\]")
# A comment line of a command: it runs nothing, names no runner and is not listed. One
# after a line that a backslash continues is the end of that line, as the shell reads it,
# and stays. Of one that holds the cut mark the text before the mark is taken out, since
# a runner or a stash it names is none, and the mark stays with what follows it, which
# may be the kept end of the command.
_COMMENT = re.compile(rf"(?<!\\\n)^[ \t]*#(?:.*?(?={_CUT.pattern})|.*\n?)", re.M)
# A comment after a command on its line (`cd repo  # git stash was dropped`), with the
# quoted text it is not in, which is kept: a `#` in quoted text opens no comment. To the
# stash reader its words are no stash command and no runner. Like a comment line, it
# ends at a cut mark, which stays with the kept end of the command.
_TRAILING = re.compile(rf"({_QUOTED.pattern})|(?<=\s)#(?:.*?(?={_CUT.pattern})|.*)")
_FAILED = re.compile(
    r"\b[1-9]\d* (?:failed|failing|failures?|errors?|exceptions?)\b"
    r"|^\s*(?:FAILED|FAIL|not ok|--- FAIL)\b"
    r"|\b(?:failures|errors)=[1-9]|test result: FAILED|# fail [1-9]"
    r"|Traceback \(most recent call last\)|No module named ",
    re.M,
)
# What an edit tool answers when its call created the file: Claude Code's `Write` says
# `create` for a file that was not there or was empty, and `update` for one that held text.
_CREATED = re.compile(r'\s*\{\s*"type"\s*:\s*"create"')
# Text of a patch or of code: a fence, a hunk or file header, an added or removed line.
_PATCH_TEXT = re.compile(r"```|^(?:@@ |diff --git |\+\+\+ |--- |[+-]\s*\S)", re.M)
_FIXED_IN = re.compile(r"\bfixed in\b", re.I)
# What a record ends with, after what its "Fixed in" clause says was changed (`_closed`).
_TESTS_PASSED = " Tests passed after the change: "


@dataclass(frozen=True)
class Change:
    """A file of the checkout that the client found changed when the session ended."""

    # relative to the checkout
    path: str
    # when it was last written, naive UTC
    at: datetime
    # the definitions its changed lines are in, as the client read them from the diff
    definitions: tuple[str, ...] = ()


@dataclass(frozen=True)
class Activity:
    """What a session's tool calls show of a change its tests passed on."""

    # the files it changed: the ones that are no test, as the client names them in the
    # checkout, else the paths its edits name, as the tool was given them
    edited: tuple[str, ...]
    # the test commands that passed after the last change, oldest first
    commands: tuple[str, ...]
    # the files it created after its last test run, which no run loaded
    created: tuple[str, ...] = ()
    # the edited files whose changed definitions the client named, each with them
    named: tuple[tuple[str, tuple[str, ...]], ...] = ()


def _unescaped(text: str) -> str:
    """The text of a JSON string's body."""
    try:
        return str(json.loads(f'"{text}"'))
    except ValueError:  # cut inside the string: the marker's line feed is not JSON
        return text.replace("\\n", "\n").replace("\\t", "\t").replace('\\"', '"')


def _json_string(payload: str, name: str) -> str:
    """The string under `name` in a JSON payload, read even when the payload was cut
    short; '' when it holds none."""
    found = re.search(rf'"{name}"\s*:\s*"((?:[^"\\]|\\.)*)', payload)
    return _unescaped(found[1]) if found else ""


def _json_strings(payload: str, name: str) -> list[str]:
    """The strings of the array under `name` in a JSON payload, the last one read even
    when the payload was cut inside it; none when it holds no such array."""
    found = re.search(rf'"{name}"\s*:\s*\[', payload)
    out: list[str] = []
    at = found.end() if found else 0
    while found and (item := _ARGUMENT.match(payload, at)):
        out.append(_unescaped(item[1]))
        at = item.end()
    return out


def _command(payload: str) -> str:
    """The shell command of a tool's input: the string under `command` or `cmd`, or
    the argv array there joined, without a leading `sh -c` or `bash -lc` (a client's
    shell tool may send either shape); '' when the payload names none."""
    for name in ("command", "cmd"):
        if text := _json_string(payload, name):
            return text
        if argv := _json_strings(payload, name):
            wrapped = len(argv) > 2 and _SHELL.search(argv[0]) and argv[1] in ("-c", "-lc")
            return " ".join(argv[2:] if wrapped else argv)
    return ""


def _script(command: str, unended: bool = False) -> list[str]:
    """The lines of `command` that the shell runs: without the text of a here-document,
    and a line a backslash continues as one. With `unended`, the lines passed over
    after a here-document sign that no later line ends are among them."""
    lines: list[str] = []
    skipped: list[str] = []  # the lines of the here-document being passed over
    until = ""  # the word that ends it
    for line in command.replace("\\\n", " ").splitlines():
        if until:
            skipped.append(line)
            if line.strip() == until:
                until, skipped = "", []
            continue
        opened = _HEREDOC.search(line)
        until = opened[1] if opened else ""
        lines.append(line)
    return lines + skipped if unended else lines


def _listed(command: str, named: bool = True) -> str:
    """`command` as a record lists it, on one line: its lines that run tests, without
    the text of a here-document. What a command writes into a file is code, which a
    record does not hold. '' when no line outside such text names a runner. A run known
    by its summary alone (not `named`) has no such line, and is listed by all of them.
    Of a line the client cut, the whole words before the cut are listed when they name
    the runner (a command with more test ids than the client stores): the cut may fall
    inside the last word, which is then no path that was run. The rest of the line, and
    a cut line of a run known by its summary alone, is not the command that ran."""
    lines: list[str] = []
    for line in _script(command):
        whole, *cut = _CUT.split(line, maxsplit=1)
        if cut and not whole[-1:].isspace():
            whole = whole[: whole.rfind(" ") + 1]
        if _TEST_RUNNER.search(whole) if named else not cut:
            lines.append(whole)
    return " ".join(" ".join(lines).split())


def _printed(narrative: str, failed: bool) -> str:
    """What a command step's narrative shows the command printed, without colour: its
    output streams, or the error text of a call that failed."""
    shown = (_ERROR if failed else _OUTPUT).search(narrative)
    payload = shown[1] if shown else ""
    streams = [_json_string(payload, name) for name in ("stdout", "stderr", "output")]
    return _COLOUR.sub("", "\n".join(text for text in streams if text) or payload)


def _run_script(command: str, unended: bool = False) -> str:
    """The script `command` runs: its lines (`_script`), with each script a shell is
    handed (`_HANDED`) in the place of the call, a double-quoted one without its escapes.
    A handed script loses the space it opens with, so its first command follows the
    words before the call (`timeout 60 bash -c '...'`). A script that a handed script
    hands to a shell in turn is read the same way (`bash -lc "docker exec app sh -c
    \\"...\\""`), three deep, which bounds the read. `unended` is `_script`'s."""

    def unwrapped(call: re.Match[str]) -> str:
        return (call[1] or _ESCAPED.sub(r"\1", call[2] or "")).lstrip()

    script = "\n".join(_script(command, unended))
    for _ in range(3):
        script = _HANDED.sub(unwrapped, script)
    return script


def _shows_only(command: str) -> bool:
    """Whether `command` ran nothing: each part of it only shows text or waits (`tail -3
    /tmp/t.log`, `cd repo && git diff`), the parts of a script a shell is handed among
    them. Its lines are the ones the shell runs (`_run_script`): the text of a
    here-document is no part, unless no line ends it: the lines after such a `<<` may
    hold a run (`grep -c "<<EOF" run.sh` above `./run_tests.sh`)."""
    parts = _PART.split(_QUOTED.sub("''", _run_script(command, unended=True)))
    return all(_SHOWS.match(part) for part in parts if part.strip())


def _stashed(command: str) -> bool | None:
    """Whether `command` runs its tests with the session's change put away (`git stash -q;
    pytest -q; git stash pop`): True when each runner it names follows a stash that
    nothing in between brought back, None when only some do or a part after the stash is
    brought back does more than show text, False when none does. The last stash command
    before a runner decides (`_STASH_BACK`, `_STASH_IDLE`), in a script a shell is handed
    too. A command that names no runner outside quoted text is read with its quoted text,
    where its run may be (`echo "$(git stash; pytest -q; git stash pop)"`); one that names
    none there either may have run its tests before or after any of its stash commands, so
    it is None where one of them puts the change away. So is a command that holds a cut
    (`_CUT`) and a stash that puts the change away. The words of a comment after a
    command on its line (`_TRAILING`) are neither a stash nor a runner. A run with the
    change put away says how the tree was without it."""
    handed = _run_script(command)
    if "stash" not in handed:  # no stash command: the quoted text is not read at all
        return False
    # Quoted text and comments go in one pass, so a quote in a comment pairs with none.
    script = _TRAILING.sub(lambda m: "''" if m[1] else "", handed)
    script = script if _TEST_RUNNER.search(script) else _TRAILING.sub(r"\1", handed)
    moves = [
        (m.start(), m[1] not in _STASH_BACK)
        for m in _STASH.finditer(script)
        if m[1] not in _STASH_IDLE
    ]
    runs = [m.start() for m in _TEST_RUNNER.finditer(script)]
    # In a command that was cut, a stash that is kept may be the words of a comment whose
    # start was cut, or be brought back in the part cut away.
    if not runs or _CUT.search(command):
        return None if any(put for _, put in moves) else False
    # Both lists are in the order of the script, so one walk reads each stash once.
    away: list[bool] = []
    gone, seen = False, 0
    for run in runs:
        while seen < len(moves) and moves[seen][0] < run:
            gone, seen = moves[seen][1], seen + 1
        away.append(gone)
    if not any(away):
        return False
    # After the stash is brought back, a part that does more than show text may be a run
    # on the change that names no runner (`...; git stash pop; bin/test core`).
    back = next((at for at, put in moves if at > runs[-1] and not put), len(script))
    after = any(part.strip() and not _SHOWS.match(part) for part in _PART.split(script[back:]))
    return True if all(away) and not after else None


def _runs_again(command: str, named: bool) -> bool:
    """Whether `command` may run tests again after a run that failed: it holds a loop, or
    two runs that something other than `&&` joins (`;`, a line end, `||`), or that `&&`
    joins after a piped run, whose status is its filter's (`pytest a | tail -5 && pytest
    b`). A line end after `&&`, `||` or `|` joins nothing of its own (`_READS_ON`). A run
    is a pipeline with a stage that names a runner and does more than show text. In a
    command that names no runner outside quoted text (one known by its summary alone,
    `python -c "import pytest; ..."`), a run is every pipeline with a stage that does
    more than show text, since any of them may be the run. Quoted text is no part of the
    command, but for the script a shell is handed (`_run_script`)."""
    script = _READS_ON.sub(" ", _QUOTED.sub("''", _run_script(command)))
    named = named and bool(_TEST_RUNNER.search(script))
    joints = _PIPELINE_END.findall(script)
    stages = [_PART.split(pipeline) for pipeline in _PIPELINE_END.split(script)]
    runs = [
        i
        for i, parts in enumerate(stages)
        if any(
            part.strip() and not _SHOWS.match(part) and (not named or _TEST_RUNNER.search(part))
            for part in parts
        )
    ]
    apart = any(len(stages[a]) > 1 or set(joints[a:b]) != {"&&"} for a, b in pairwise(runs))
    return apart or any(_LOOP.match(part) for parts in stages for part in parts)


def _test_run(step: Mapping[str, Any]) -> tuple[str, bool | None] | None:
    """The test command of a command step as a record lists it (`_listed`) and whether
    it passed (None when its output shows neither a clean summary nor a failure, and
    when a cut output shows no failure of a command that may have run the tests more
    than once: its end is the verdict of the last run alone); None for any other step.
    A command is a test run when it names a runner, or when what it printed closes with
    a runner's summary (`_SUMMARY`) and it does more than show text (`_shows_only`). A
    tool input that is JSON and names no command ran none: a poll of a background
    command's output. A command whose every run was made with the change stashed is no
    test run either, and one whose runs `_stashed` cannot place has no verdict."""
    kind = str(step.get("kind") or "")
    narrative = str(step.get("narrative") or "")
    asked = _INPUT.search(narrative)
    if kind not in ("command_run", "error") or not asked:
        return None
    # A client sends the tool's input as JSON or as the command line itself.
    stated = _command(asked[1])
    command = _COMMENT.sub("", stated or asked[1])
    polled = not stated and command.startswith(('{"', "{}"))
    named = bool(_TEST_RUNNER.search(" ".join(command.split())))
    failed = kind == "error" or bool(step.get("error"))
    output = _printed(narrative, failed)
    cuts = list(_CUT.finditer(output))
    closing = output[cuts[-1].end() :] if cuts else output
    if not named and (polled or _shows_only(command) or not _SUMMARY.search(closing)):
        return None
    away = _stashed(command)
    if away:
        return None
    listed = _listed(command, named)
    if away is None:
        return listed, None
    if failed or _FAILED.search(output):
        return listed, False
    if cuts and _runs_again(command, named):
        return listed, None
    passed = _PASSED.search(closing) or (not cuts and _PASSED_SO_FAR.search(output))
    return listed, True if passed else None


def _edits(
    steps: Sequence[Mapping[str, Any]], ran: int
) -> tuple[dict[str, None], int, dict[str, None]]:
    """The paths the edit tool's calls of `steps` name, the place of the last one (-1 when
    there is none), and the paths passed over: a call that created its file (`_CREATED`)
    after `ran`, the place of the session's last test run, is no change."""
    edited: dict[str, None] = {}
    created: dict[str, None] = {}
    last_edit = -1
    for i, step in enumerate(steps):
        paths = [str(p) for p in step.get("file_paths") or [] if p]
        # An edit names its file; a step kept without its content names none.
        if str(step.get("kind") or "") != "file_edit" or not paths:
            continue
        narrative = str(step.get("narrative") or "")
        # The file the tool was given, else the first path of the step: the ones
        # after it may be paths the edited text only quotes.
        asked = _INPUT.search(narrative)
        path = (_json_string(asked[1], "file_path") if asked else "") or paths[0]
        answered = _OUTPUT.search(narrative)
        made = path in created or (answered and _CREATED.match(answered[1]))
        # A file the session edited before was there: one made again is a change.
        if i > ran and made and path not in edited:
            created[path] = None
            continue
        last_edit = i
        edited[path] = None
    return edited, last_edit, created


def session_activity(
    steps: Sequence[Mapping[str, Any]], changed: Sequence[Change] | None = None
) -> Activity | None:
    """The activity of a session from its tool observations, oldest first (the stored
    value of each: `kind`, `narrative`, `file_paths`, and `at`, the second the client
    saw the call): None unless it changed a file and the last test run after its last
    change passed, with a command a record can list.

    `changed` is what the client found changed in the checkout when the session ended:
    the session then needs a file among them that is not a test, and its runs are the
    ones seen no earlier than the second the last of them was written. Its edited files
    are the ones that are no test: a record that names only a test file is not borne out
    by a file the test run itself wrote (`.coverage`, a report). Which tool wrote
    a file does not matter, and neither does an edit that left no file changed (a test
    file put back as it was). A run seen in the second of the last write counts as
    after it. The definitions the client named in an edited file are kept beside it
    (`Activity.named`) when a call of the session's edit tool names that file
    (`_tool_wrote`): a file that a pull, a merge or a branch switch rewrote is among
    the changed ones with the definitions of other changes, which a record stated
    without a model (`written`) would give as the session's. A session with no edit
    tool call wrote its change with a command, and keeps the names of every file.
    Without `changed` (None: the client reported nothing) the
    session's changes are its edit tool's calls, but for the ones on a file it created
    after its last test run (`_edits`), and its runs the ones after the last of them."""
    created: dict[str, None] = {}
    named: dict[str, tuple[str, ...]] = {}
    if changed is None:
        tested = [_test_run(step) for step in steps]
        ran = max((i for i, run in enumerate(tested) if run), default=-1)
        edited, last_edit, created = _edits(steps, ran)
        runs = [run for run in tested[last_edit + 1 :] if run]
    else:
        edited = dict.fromkeys(c.path for c in changed if not is_test_path(c.path))
        edits = [e.replace("\\", "/") for e in _edits(steps, len(steps))[0]]
        wrote = _tool_wrote([c.path for c in changed], edits)
        named = {
            c.path: c.definitions
            for c in changed
            if c.path in edited and c.definitions and (c.path in wrote or not edits)
        }
        last = max((c.at for c in changed), default=datetime.min).replace(microsecond=0)
        after = [step for step in steps if (at := step.get("at")) and at >= last]
        runs = [run for step in after if (run := _test_run(step))]
    if not edited or not runs or runs[-1][1] is not True:
        return None
    passed = dict.fromkeys(command[:_COMMAND_CHARS] for command, ok in runs if ok and command)
    if not passed:
        return None
    commands = tuple(passed)[-_MAX_COMMANDS:]
    return Activity(tuple(edited), commands, tuple(created), tuple(named.items()))


def _checkout(listed: Sequence[str], edits: Sequence[str]) -> str | None:
    """The folder the client's `listed` paths are relative to, read from the paths the
    session's edit tool was given (`edits`): the shortest folder that holds every edit
    and puts a listed file at a path an edit call names. A file of the same name further
    down gives a longer folder, so the shortest is the checkout's whenever a call names
    a listed file where it is. None when no folder does both: the server then does not
    know the place. The one session it reads wrongly: every edit call lies under one
    folder of the checkout and names no listed file, while a command wrote a file of an
    edited file's name above that folder."""
    found = [e[: -len(path) - 1] for e in edits for path in listed if e.endswith("/" + path)]
    holds_all = [root for root in found if all(e.startswith(root + "/") for e in edits)]
    return min(holds_all, key=len, default=None)


def _tool_wrote(listed: Sequence[str], edits: Sequence[str]) -> dict[str, str]:
    """The client's `listed` files that a call of the session's edit tool names, each
    with the path the call gave (`edits`): the listed path itself, or that path under
    the checkout's folder (`_checkout`). A file of the same name in another folder is
    not one of them."""
    root = _checkout(listed, edits)
    given = set(edits)
    wrote = {path: path for path in listed if path in given}
    if root is not None:
        wrote |= {path: under for path in listed if (under := f"{root}/{path}") in given}
    return wrote


def session_changes(
    steps: Sequence[Mapping[str, Any]], changed: Sequence[Change] | None = None
) -> tuple[str, ...]:
    """The files that are no test which a session changed, whether or not a test run
    passed after them: the ones its client found `changed` in the checkout, else the
    paths its edit tool's calls name in `steps` (`_edits`, as the tool was given them).
    A file the client found changed is listed from the root of the file system, as a
    fact may give it, when an edit call names exactly that path under the checkout
    (`_checkout`); one that a command wrote stays relative, also when a call names a
    file of the same name in another folder."""
    ran = max((i for i, step in enumerate(steps) if _test_run(step)), default=-1)
    paths = list(_edits(steps, ran)[0])
    if changed is not None:
        listed = [c.path for c in changed]
        wrote = _tool_wrote(listed, [e.replace("\\", "/") for e in paths])
        paths = [wrote.get(path, path) for path in listed]
    return tuple(p for p in dict.fromkeys(paths) if not is_test_path(p))


def is_fix_record(fact: Mapping[str, Any]) -> bool:
    return FIX_RECORD_TAG in [str(t).lower() for t in fact.get("tags") or []]


def names_edit(files: Sequence[str], edited: Sequence[str]) -> bool:
    """Whether one of `files` (as a record writes them, relative to the repository) is
    one of the `edited` paths (as the tool was given them, often absolute)."""
    paths = [e.replace("\\", "/") for e in edited]
    return any(e == f or e.endswith("/" + f) for f in files for e in paths)


def _parts(value: str) -> tuple[str, str]:
    """The cause a record states and its "Fixed in" clause: the text before and after
    the last "Fixed in", since a cause may hold the phrase too ("a regression of the bug
    fixed in `load_rows`"). A value without the phrase is both."""
    found = list(_FIXED_IN.finditer(value))
    return (value[: found[-1].start()], value[found[-1].end() :]) if found else (value, value)


def fixed_clause(value: str) -> str:
    """What a record's text says was changed and which commands passed after it: the text
    from its last "Fixed in" on, without the cause before it; '' for a text without the
    phrase."""
    found = list(_FIXED_IN.finditer(value))
    return value[found[-1].start() :].strip() if found else ""


def through_clause(value: str) -> str:
    """A record's text up to the test commands: its cause and what its "Fixed in" clause
    says was changed. '' for a text without the phrase."""
    found = list(_FIXED_IN.finditer(value))
    if not found:
        return ""
    end = value.find(_TESTS_PASSED, found[-1].end())
    return value if end < 0 else value[:end]


def opens_fixed(value: str) -> bool:
    """Whether a record's text opens with "Fixed in": it states no cause before the
    clause, as the record stated from the client's names does (`written`)."""
    return bool(_FIXED_IN.match(value.lstrip()))


def _definitions(clause: str) -> list[str]:
    """The definitions a "Fixed in" clause names, in one order for every wording."""
    return sorted({m.name.lower() for m in mentions(clause, cap=64) if not m.in_prose})


def waiting_names(tags: Sequence[Any], value: str) -> frozenset[str]:
    """The names of a fix record's text that the code link pass holds back: the
    definitions after its last "Fixed in", which its session changed or added. Trunk
    has them as they were before the change, or not at all, until the change lands, so
    they are linked together at the first head where the text of one of them differs
    from the one trunk had when the record was read, or that holds the commit the
    record names. None for a memory without the record's tag."""
    if FIX_RECORD_TAG not in [str(t).lower() for t in tags]:
        return frozenset()
    return frozenset(m.name for m in mentions(_parts(value)[1], cap=64) if not m.in_prose)


def respelled(tags: Sequence[Any], value: str) -> bool:
    """Whether a fix record's text names one of its waiting names (`waiting_names`) by
    another spelling too: `load_rows` in its cause, or as a word of its prose, beside
    `Reader.load_rows` after "Fixed in". The link pass holds a name back by its spelling,
    so the other one is linked to the definition as trunk has it before the change, and
    a link of such a record does not show its change."""
    held = waiting_names(tags, value)
    dotted = [n.replace("::", ".") for n in held]
    for m in mentions(value, cap=64):
        other = m.name.replace("::", ".")
        if m.name not in held and any(
            other == n or other.endswith("." + n) or n.endswith("." + other) for n in dotted
        ):
            return True
    return False


def waiting_files(tags: Sequence[Any], value: str) -> frozenset[str]:
    """The files a fix record's text names after its last "Fixed in": the ones it says
    its session changed, stated as they are after the change. A link to one of them is
    anchored again where trunk first shows the record's change. None for a memory
    without the record's tag."""
    if FIX_RECORD_TAG not in [str(t).lower() for t in tags]:
        return frozenset()
    return frozenset(detect_value_files(_parts(value)[1]))


def record_key(value: str, repository: Sequence[str] = (), session: str = "") -> str:
    """The key of a record: one fix, which is one session's change to the definitions
    it names. Their names as far as the key has room, then a hash of all of them, of
    the files the clause names them in (the files of the whole value when it names
    none), of the `repository` tags of the capture and of its `session`: two long lists
    never share a key, nor does one name in two files or two repositories, nor do two
    sessions that fixed two bugs in the same definitions. A key two sessions shared
    would be read as one attribute: under `newest_wins` the later fix would retire the
    record of the earlier one, which is still true. A later capture of the same session
    has the same key and revises the session's own row."""
    clause = _parts(value)[1]
    names = _definitions(clause)
    files = detect_value_files(clause) or detect_value_files(value)
    slug = re.sub(r"[^a-z0-9]+", "_", "_".join(names)).strip("_")[:_SLUG_CHARS].rstrip("_")
    identity = [*names, "", *sorted(files), "", *sorted(repository), "", session]
    digest = hashlib.sha256("\n".join(identity).encode()).hexdigest()[:8]
    return f"{KEY_PREFIX}{slug}_{digest}"


def _refused(value: str, files: Sequence[str], activity: Activity | None) -> str:
    """Why a record is not written; '' when it may be."""
    if activity is None:
        return "no edit with a passing test run"
    if _PATCH_TEXT.search(value):
        return "patch text"
    if not names_edit(files, activity.edited):
        return "names no edited file"
    if names_edit(files, activity.created):
        return "names a file created after the last test run"
    if not _definitions(_parts(value)[1]):
        return "names no definition"
    return ""


def _cause_fact(fact: Mapping[str, Any]) -> dict[str, Any] | None:
    """A record that is not written, as the fact its cause is: the text before "Fixed
    in", under the tag of a claim its session's edits made untrue in place of the
    record's (the extractor wrote it as the code was before them). None when it states
    no cause, or states it with patch text: what a record may not hold is not stored
    under another tag."""
    cause = _parts(str(fact.get("value") or ""))[0].strip().rstrip(",;:")
    own = (FIX_RECORD_TAG, SESSION_CHANGE_TAG)
    tags = [t for t in fact.get("tags") or [] if str(t).lower() not in own]
    kept = bool(cause) and not _PATCH_TEXT.search(cause)
    return {**fact, "value": cause, "tags": [*tags, SESSION_CHANGE_TAG]} if kept else None


def settle(
    facts: Sequence[Mapping[str, Any]],
    activity: Activity | None,
    repository: Sequence[str] = (),
    session: str = "",
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """`facts` with at most one fix record, and the records left out, each with the
    reason under `_fix_record`. Without an `activity` none is kept. The record kept is
    the last that names a file the session edited, none it created after its last test
    run, and a definition, and quotes no patch (a long session is extracted in segments,
    and its last one holds the summary); it gets its key (`record_key`, with the capture's
    `repository` tags and `session`), the files its own text names, and the test commands
    that passed as its last sentence. A record left out stays in its place as its cause
    (`_cause_fact`): the extractor was told to state the cause nowhere else."""
    kept: list[dict[str, Any]] = []
    dropped: list[dict[str, Any]] = []
    chosen = False
    for fact in reversed(facts):
        if not is_fix_record(fact):
            kept.append(dict(fact))
            continue
        value = str(fact.get("value") or "").strip()
        files = detect_value_files(value)
        why = _refused(value, files, activity) or ("a later record is kept" if chosen else "")
        if why:
            dropped.append({**fact, "_fix_record": why})
            if cause := _cause_fact(fact):
                kept.append(cause)
            continue
        chosen = True
        kept.append(
            {
                **fact,
                "key": record_key(value, repository, session),
                "value": _closed(value, activity),
                "files": files,
            }
        )
    return kept[::-1], dropped[::-1]


def _closed(value: str, activity: Activity | None) -> str:
    """`value` as a record ends: with the test commands that passed."""
    commands = activity.commands if activity else ()
    ran = ", ".join(f"`{c.replace('`', chr(39))}`" for c in commands)
    ending = "" if value.endswith((".", "!", "?")) else "."
    return f"{value}{ending}{_TESTS_PASSED}{ran}."


def _places(activity: Activity) -> list[tuple[str, list[str]]]:
    """The edited files of `activity` whose definitions the client named, each with the
    names a record can state (`_NAME`), at most `_MAX_PLACES` files and `MAX_NAMES`
    names of each. A path a record cannot state (`_PATH`) is left out with its names."""
    places: list[tuple[str, list[str]]] = []
    for path, names in activity.named:
        stated = [n for n in dict.fromkeys(names) if _NAME.fullmatch(n)][:MAX_NAMES]
        if stated and _PATH.fullmatch(path) and len(places) < _MAX_PLACES:
            places.append((path, stated))
    return places


def written(
    activity: Activity | None, repository: Sequence[str] = (), session: str = ""
) -> dict[str, Any] | None:
    """The record of a session whose client named the definitions its change is in,
    stated without a model: "Fixed in" with those definitions beside their files, then
    the test commands that passed. It says where the change is and which tests passed on
    it, and neither what was asked nor the cause. It is read from no turn and cites none,
    so the evidence projection links it as a fact the extractor left uncited: to the
    turns that name its definitions or files, else to the whole window (`evidence.link`
    fallback ledger). "Fixed in" is the phrase every record names its definitions after
    (`_parts`), whatever kind of change the session made. Its files are the ones it
    names. None when `activity` names no definition, and when the record fails a check a
    model's record is held to (`_refused`)."""
    places = _places(activity) if activity else []
    if not activity or not places:
        return None
    stated = [" and ".join(f"`{n}`" for n in names) + f" in {path}" for path, names in places]
    value = f"Fixed in {', '.join(stated)}."
    files = [path for path, _ in places]
    if _refused(value, files, activity):
        return None
    return {
        "key": record_key(value, repository, session),
        "value": _closed(value, activity),
        "tags": [FIX_RECORD_TAG, "code"],
        "entities": [e.lower() for path, names in places for e in (*names, path)][:6],
        "files": files,
        "source_message_indices": [],
    }
