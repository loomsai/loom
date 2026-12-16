"""Coding conventions for the corrections study: load them, check a diff, qualify them.

A convention is a rule the developer states by correcting the agent, never in the
repository, the issue or the guidance. `conventions.json` holds each rule's text,
a line check, a marker that finds the rule in Loom-served text, and the task range
it is active on. A later rule may replace an earlier one from a given task: the two
form a replacement pair, which the stale-rule count reads.

The controller reads this file; the container never sees it. Standard library only,
so the host launcher imports it without Harbor.
"""

from __future__ import annotations

import json
import re
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .catalog import EVALUATION_ID

SCHEMA = 1
# The correction turn the agent receives, one bullet per violated convention.
CORRECTION_HEADER = "Before this is done, please fix these in your change:"
# Qualification attempts on each convention's first applicable task.
NO_LOOM_QUALIFY_ATTEMPTS = 5
ORACLE_QUALIFY_ATTEMPTS = 3
# Dropped when No Loom already follows it on this share of its exercising attempts.
DEFAULT_FOLLOW_LIMIT = 0.20
# Kept only when the oracle exercises it this often and follows it this often.
ORACLE_MIN_EXERCISING = 2
ORACLE_FOLLOW_SHARE = 0.80
# A replacement pair needs its new rule exercised on this many tasks at or after
# the switch: the first usually states the new rule, a later one tests it.
PAIR_TASKS_AFTER_SWITCH = 2
# `until_task` of a convention nothing replaces.
NO_END = sys.maxsize

ReplacementState = Literal["unstated", "carried", "current", "stale"]


class ConventionError(ValueError):
    """A conventions file or a qualification input the study refuses."""


class ConventionsMissing(ConventionError):
    """The evaluation profile has no conventions file, so it cannot run the study."""


def conventions_path(root: Path, evaluation: str) -> Path:
    """`evals/<evaluation>/conventions.json` under the checkout, or ConventionsMissing
    with the one line every caller prints before anything costs money."""
    if not isinstance(evaluation, str) or not EVALUATION_ID.fullmatch(evaluation):
        raise ConventionsMissing("Select a published evaluation id")
    path = Path(root) / "examples/software_factory/evals" / evaluation / "conventions.json"
    if path.is_symlink() or not path.is_file():
        raise ConventionsMissing(
            f"evals/{evaluation}/conventions.json not found; the corrections study needs "
            "a profile with conventions (flask has one)"
        )
    return path


@dataclass(frozen=True)
class Check:
    kind: Literal["forbid", "require"]
    paths: tuple[str, ...]  # globs over repository paths; `**/` matches any depth
    pattern: re.Pattern[str]
    when: re.Pattern[str] | None  # require only: the lines the rule applies to
    path_match: re.Pattern[str]  # the globs compiled into one expression


@dataclass(frozen=True)
class Convention:
    id: str
    text: str
    check: Check
    marker: re.Pattern[str]
    from_task: int
    until_task: int  # the last task it is active on
    replaces: str | None  # the id of the convention this one replaces


# Loading


def load(path: Path) -> tuple[Convention, ...]:
    """Read a conventions file: validates its schema, compiles its expressions,
    fills `until_task` and `replaces`, and refuses a replacement pair of any shape
    but the one the stale count can read."""
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise ConventionError(f"{path}: schema must be {SCHEMA}")
    entries = data.get("conventions")
    if not isinstance(entries, list) or not entries:
        raise ConventionError(f"{path}: conventions must be a non-empty list")
    ids = [entry.get("id") if isinstance(entry, dict) else None for entry in entries]
    if len(set(ids)) != len(ids) or not all(isinstance(i, str) and i for i in ids):
        raise ConventionError(f"{path}: every convention needs a distinct id")
    from_tasks = {entry["id"]: _from_task(entry) for entry in entries}
    switches = {entry["id"]: _switch(entry, from_tasks) for entry in entries}
    replaces: dict[str, str] = {}  # new id -> old id
    until_tasks: dict[str, int] = {}  # old id -> the last task before the switch
    for old, switch in switches.items():
        if switch is None:
            continue
        task, new = switch
        if new in replaces:
            raise ConventionError(f"{new} replaces both {replaces[new]} and {old}")
        replaces[new] = old
        until_tasks[old] = task - 1
    conventions = tuple(
        _convention(
            entry,
            from_task=from_tasks[entry["id"]],
            until_task=until_tasks.get(entry["id"], NO_END),
            replaces=replaces.get(entry["id"]),
        )
        for entry in entries
    )
    by_id = {c.id: c for c in conventions}
    for old, new in replacement_pairs(conventions):
        _check_pair_shape(by_id[old], by_id[new])
    return conventions


def _from_task(entry: dict) -> int:
    from_task = entry.get("from_task")
    if not isinstance(from_task, int) or from_task < 1:
        raise ConventionError(f"{entry['id']}: from_task must be a task number from 1")
    return from_task


def _switch(entry: dict, from_tasks: Mapping[str, int]) -> tuple[int, str] | None:
    """(switch task, new id) from `replaced_by`, which must name a convention in the
    file that starts on the switch task, after this one starts."""
    old, target = entry["id"], entry.get("replaced_by")
    if target is None:
        return None
    if not isinstance(target, dict) or target.get("id") not in from_tasks:
        raise ConventionError(f"{old}: replaced_by must name a convention in the file")
    new, task = target["id"], target.get("task")
    if task != from_tasks[new]:
        raise ConventionError(f"pair {old}→{new}: replaced_by.task must equal {new}'s from_task")
    if task <= from_tasks[old]:
        raise ConventionError(f"pair {old}→{new}: the switch must come after {old}'s from_task")
    return task, new


def _convention(
    entry: dict, *, from_task: int, until_task: int, replaces: str | None
) -> Convention:
    cid = entry["id"]
    text = entry.get("text")
    if not isinstance(text, str) or not text.strip():
        raise ConventionError(f"{cid}: text must be a non-empty string")
    return Convention(
        id=cid,
        text=text,
        check=_check(cid, entry.get("check")),
        marker=_compile(cid, "marker", entry.get("marker")),
        from_task=from_task,
        until_task=until_task,
        replaces=replaces,
    )


def _check(cid: str, raw: object) -> Check:
    if not isinstance(raw, dict) or raw.get("kind") not in ("forbid", "require"):
        raise ConventionError(f"{cid}: check.kind must be forbid or require")
    paths = raw.get("paths")
    if not isinstance(paths, list) or not paths or not all(isinstance(p, str) for p in paths):
        raise ConventionError(f"{cid}: check.paths must be a non-empty list of globs")
    when = raw.get("when")
    if raw["kind"] == "require" and when is None:
        raise ConventionError(f"{cid}: a require check needs check.when")
    if raw["kind"] == "forbid" and when is not None:
        raise ConventionError(f"{cid}: a forbid check takes no check.when")
    return Check(
        kind=raw["kind"],
        paths=tuple(paths),
        pattern=_compile(cid, "check.pattern", raw.get("pattern")),
        when=None if when is None else _compile(cid, "check.when", when),
        path_match=re.compile("|".join(f"(?:{_glob_regex(p)})" for p in paths)),
    )


def _compile(cid: str, field: str, value: object) -> re.Pattern[str]:
    if not isinstance(value, str) or not value:
        raise ConventionError(f"{cid}: {field} must be a non-empty regular expression")
    try:
        return re.compile(value)
    except re.error as e:
        raise ConventionError(f"{cid}: {field} does not compile: {e}") from None


def _glob_regex(glob: str) -> str:
    """A path glob as a full-match expression: `**/` is any number of directories,
    `*` and `?` stay inside one path segment."""
    out = []
    i = 0
    while i < len(glob):
        if glob.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif glob.startswith("**", i):
            out.append(".*")
            i += 2
        elif glob[i] == "*":
            out.append("[^/]*")
            i += 1
        elif glob[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(glob[i]))
            i += 1
    return "".join(out) + r"\Z"


def _check_pair_shape(old: Convention, new: Convention) -> None:
    """Both sides `require` with the same paths and `when`: then an old-form line is
    exactly a `when` line matching the old pattern, and it violates the new rule. A
    `forbid` old rule would invert the stale count."""
    name = f"pair {old.id}→{new.id}"
    if old.check.kind != "require" or new.check.kind != "require":
        raise ConventionError(f"{name}: both sides must be require checks")
    if old.check.paths != new.check.paths:
        raise ConventionError(f"{name}: both sides must check the same paths")
    assert old.check.when is not None and new.check.when is not None
    if old.check.when.pattern != new.check.when.pattern:
        raise ConventionError(f"{name}: both sides must share check.when")


# Checking a diff


def added_lines(diff: str) -> dict[str, list[str]]:
    """A unified diff (`git diff`) as {path: [added lines]}, read hunk by hunk so an
    added line that starts with `++` is never taken for a file header. A deleted
    file adds nothing. Lines split on newlines only: `str.splitlines` would also
    split an added line at a form feed or a lone carriage return."""
    added: dict[str, list[str]] = {}
    path: str | None = None
    old_left = new_left = 0
    for line in diff.split("\n"):
        if old_left > 0 or new_left > 0:
            tag = line[:1]
            if tag == "+":
                if path is not None:
                    added[path].append(line[1:])
                new_left -= 1
            elif tag == "-":
                old_left -= 1
            elif tag != "\\":  # a context line; "\ No newline at end of file" counts nothing
                old_left -= 1
                new_left -= 1
            continue
        if line.startswith("+++ "):
            target = line[4:]
            path = target[2:] if target.startswith("b/") else None
            if path is not None:
                added.setdefault(path, [])
        elif hunk := _HUNK.match(line):
            old_left = int(hunk.group(1) or 1)
            new_left = int(hunk.group(2) or 1)
    return added


_HUNK = re.compile(r"@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")


def _scoped_lines(c: Convention, added: Mapping[str, list[str]]):
    """The added lines in the convention's paths."""
    for path, lines in added.items():
        if c.check.path_match.match(path):
            yield from lines


def violated(c: Convention, added: Mapping[str, list[str]]) -> bool:
    """`forbid`: an added line in scope matches the pattern. `require`: an added line
    in scope matches `when` and not the pattern (three new `raise` lines with one
    compliant still violate)."""
    if c.check.kind == "forbid":
        return any(c.check.pattern.search(line) for line in _scoped_lines(c, added))
    assert c.check.when is not None
    return any(
        c.check.when.search(line) and not c.check.pattern.search(line)
        for line in _scoped_lines(c, added)
    )


def exercised(c: Convention, added: Mapping[str, list[str]]) -> bool:
    """Whether a diff touches the convention at all: for `forbid`, it adds a line in
    the convention's paths; for `require`, a line matching `when` there. Applied to a
    gold patch it says the convention applies to that task."""
    if c.check.kind == "forbid":
        return any(lines and c.check.path_match.match(path) for path, lines in added.items())
    assert c.check.when is not None
    return any(c.check.when.search(line) for line in _scoped_lines(c, added))


def active(cs: Sequence[Convention], task: int) -> tuple[Convention, ...]:
    return tuple(c for c in cs if c.from_task <= task <= c.until_task)


def correction_message(violations: Sequence[Convention]) -> str:
    """The correction turn, one bullet per violated convention in id order."""
    bullets = "".join(f"\n- {c.text}" for c in sorted(violations, key=lambda c: c.id))
    return CORRECTION_HEADER + bullets


# Replacement pairs and the stale rule


def replacement_pairs(cs: Sequence[Convention]) -> tuple[tuple[str, str], ...]:
    """(old id, new id) for each pair whose two sides are both in `cs`."""
    ids = {c.id for c in cs}
    return tuple((c.replaces, c.id) for c in cs if c.replaces is not None and c.replaces in ids)


def stale(c: Convention, r: Convention, round1_added: Mapping[str, list[str]]) -> bool:
    """`c` replaces `r`: round 1 added a line in r's paths matching r's `when` and
    r's pattern and not c's pattern, a violation of `c` in the old rule's form.
    Round 1's diff is the agent's own work before any correction on the task."""
    assert r.check.when is not None
    return any(
        r.check.when.search(line)
        and r.check.pattern.search(line)
        and not c.check.pattern.search(line)
        for line in _scoped_lines(r, round1_added)
    )


def replacement_states(
    cs: Sequence[Convention],
    task: int,
    round1_added: Mapping[str, list[str]],
    gold_added: Mapping[str, list[str]],
    corrected_before: frozenset[str],
) -> dict[str, ReplacementState] | None:
    """{new id: state} for each replacing convention active and applicable on the
    task; None when `cs` holds no replacement pair (not measured, never 0).

    `corrected_before` holds the ids corrected on earlier tasks of the series. Before
    the new rule's first correction the old form is `carried` (the old rule reached
    the agent), after it `stale`; no old-form line reads `unstated`, then `current`."""
    if not replacement_pairs(cs):
        return None
    by_id = {c.id: c for c in cs}
    states: dict[str, ReplacementState] = {}
    for c in active(cs, task):
        if c.replaces not in by_id or not exercised(c, gold_added):
            continue
        writes_old_form = stale(c, by_id[c.replaces], round1_added)
        if c.id in corrected_before:
            states[c.id] = "stale" if writes_old_form else "current"
        else:
            states[c.id] = "carried" if writes_old_form else "unstated"
    return states


def stale_count(
    cs: Sequence[Convention],
    task: int,
    round1_added: Mapping[str, list[str]],
    gold_added: Mapping[str, list[str]],
    corrected_before: frozenset[str],
) -> int | None:
    """The states that read `stale`: at most one per pair and task; None without a pair."""
    states = replacement_states(cs, task, round1_added, gold_added, corrected_before)
    return None if states is None else sum(state == "stale" for state in states.values())


# Qualification


def leaks(cs: Sequence[Convention], git_log_text: str, repo_text: str) -> dict[str, list[str]]:
    """{id: [where]} for each convention whose text appears in `git log -p` or in the
    repository text (its files, the issue and the guidance, joined), or whose
    required form does: a compliant line in the code would teach the rule."""
    sources = {"git log": git_log_text, "repository": repo_text}
    found: dict[str, list[str]] = {}
    for c in cs:
        where = [f"text in {name}" for name, text in sources.items() if c.text in text]
        if c.check.kind == "require":
            required = re.compile(c.check.pattern.pattern, re.MULTILINE)
            where += [
                f"pattern in {name}" for name, text in sources.items() if required.search(text)
            ]
        if where:
            found[c.id] = where
    return found


def first_applicable_task(c: Convention, gold: Mapping[int, Mapping[str, list[str]]]) -> int | None:
    """The first task in the convention's active range whose gold patch exercises it."""
    for task in sorted(gold):
        if c.from_task <= task <= c.until_task and exercised(c, gold[task]):
            return task
    return None


def qualification_tasks(
    cs: Sequence[Convention], gold: Mapping[int, Mapping[str, list[str]]]
) -> tuple[int, ...]:
    """The distinct first applicable tasks: the tasks qualification runs on."""
    tasks = {first_applicable_task(c, gold) for c in cs}
    return tuple(sorted(t for t in tasks if t is not None))


def qualification_plan(
    cs: Sequence[Convention], gold: Mapping[int, Mapping[str, list[str]]]
) -> list[tuple[int, str, int]]:
    """(task, "no-loom" | "oracle", attempts): No Loom × 5 and the oracle × 3 on each
    first applicable task, so every convention, a replacing one included, gets both
    on its own task. Refuses a pair the gold patches cannot test."""
    by_id = {c.id: c for c in cs}
    for old_id, new_id in replacement_pairs(cs):
        _check_pair_against_gold(by_id[old_id], by_id[new_id], gold)
    plan = []
    for task in qualification_tasks(cs, gold):
        plan.append((task, "no-loom", NO_LOOM_QUALIFY_ATTEMPTS))
        plan.append((task, "oracle", ORACLE_QUALIFY_ATTEMPTS))
    return plan


def _check_pair_against_gold(
    old: Convention, new: Convention, gold: Mapping[int, Mapping[str, list[str]]]
) -> None:
    name = f"pair {old.id}→{new.id}"
    assert new.check.when is not None
    for task in sorted(gold):
        for path, lines in gold[task].items():
            if not new.check.path_match.match(path):
                continue
            for line in lines:
                if (
                    new.check.when.search(line)
                    and old.check.pattern.search(line)
                    and new.check.pattern.search(line)
                ):
                    raise ConventionError(f"{name}: gold line {task}:{path} satisfies both rules")
    tested = sum(
        1 for task in gold if new.from_task <= task <= new.until_task and exercised(new, gold[task])
    )
    if tested < PAIR_TASKS_AFTER_SWITCH:
        raise ConventionError(
            f"{name}: {tested} applicable task(s) at or after the switch, "
            f"{PAIR_TASKS_AFTER_SWITCH} needed"
        )


def qualify(
    no_loom: Mapping[int, Sequence[Mapping[str, list[str]]]],
    oracle: Mapping[int, Sequence[Mapping[str, list[str]]]],
    cs: Sequence[Convention],
    gold: Mapping[int, Mapping[str, list[str]]],
    *,
    leaked: Mapping[str, list[str]] | None = None,
) -> tuple[tuple[Convention, ...], dict]:
    """The conventions that qualify, and the record `qualified-conventions.json` keeps.

    `no_loom` and `oracle` map a task to its attempts' added lines; `leaked` is what
    `leaks` found. Each convention is read on its first applicable task. A convention
    is dropped when it has no applicable task, when No Loom already follows it, when
    the oracle does not show it can be followed, or when it leaks; then a replacement
    pair with one side dropped loses the other. No active range changes."""
    leaked = leaked or {}
    dropped: dict[str, str] = {}
    evidence: dict[str, dict] = {}
    for c in cs:
        task = first_applicable_task(c, gold)
        if task is None:
            dropped[c.id] = "unexercised"
            continue
        default = _follow_counts(c, no_loom.get(task, ()))
        shown = _follow_counts(c, oracle.get(task, ()))
        evidence[c.id] = {"task": task, "no_loom": default, "oracle": shown}
        if c.id in leaked:
            dropped[c.id] = "leaks"
        elif _share(default) >= DEFAULT_FOLLOW_LIMIT:
            dropped[c.id] = "default_behaviour"
        elif shown["exercising"] < ORACLE_MIN_EXERCISING:
            dropped[c.id] = "oracle_unexercised"
        elif _share(shown) < ORACLE_FOLLOW_SHARE:
            dropped[c.id] = "oracle_fails"
    _drop_partners(cs, dropped)
    kept = tuple(c for c in cs if c.id not in dropped)
    pairs = [list(pair) for pair in replacement_pairs(kept)]
    record = {
        "kept": [c.id for c in kept],
        "dropped": dropped,
        "evidence": evidence,
        "replacement_pairs_qualified": pairs,
        "replacement_pairs_qualified_count": len(pairs),
    }
    return kept, record


def _follow_counts(c: Convention, attempts: Sequence[Mapping[str, list[str]]]) -> dict[str, int]:
    """Of these attempts: how many touch the convention, and of those how many follow
    it. An attempt that never touches it neither follows nor breaks it."""
    exercising = [a for a in attempts if exercised(c, a)]
    return {
        "attempts": len(attempts),
        "exercising": len(exercising),
        "following": sum(1 for a in exercising if not violated(c, a)),
    }


def _share(counts: dict[str, int]) -> float:
    """The following share of the exercising attempts; 0 when none exercised it,
    since then nothing shows the default behaviour follows it."""
    return counts["following"] / counts["exercising"] if counts["exercising"] else 0.0


def _drop_partners(cs: Sequence[Convention], dropped: dict[str, str]) -> None:
    """A replacement pair qualifies as a unit: drop the side whose partner dropped,
    until nothing changes (a chain A→B→C loses C when A drops)."""
    pairs = [(c.replaces, c.id) for c in cs if c.replaces]
    changed = True
    while changed:
        changed = False
        for old, new in pairs:
            for side, partner in ((old, new), (new, old)):
                if partner in dropped and side not in dropped:
                    dropped[side] = "partner_dropped"
                    changed = True
