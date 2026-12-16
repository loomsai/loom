"""The words `loom runs` prints of a run (`loom.cli_run_words`): its state, its checks, its
short id, its worktree and who sees it.

These tests fail when the CLI words a state or a check otherwise than the cases of
tests/fixtures/run_words.json, which the dashboard answers too, when two listed runs
print the same short id, when a home directory is not written `~` or another directory
is, when `loom runs show .` opens a run whose worktree only shares the start of the
directory's name, and when a run with no summary or a section of a run that holds
nothing says another thing than the dashboard."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import PurePath
from typing import Any

import pytest
from loom import cli_person
from loom.cli_run_ref import run_at
from loom.cli_run_words import (
    checks_text,
    failing_check,
    person,
    short_home,
    short_run_ids,
    state_text,
    state_words,
    summary_empty,
    visible_to_line,
    who,
)

from tests.unit.test_cli_person import RUN_WORDS

NOW = datetime.fromisoformat(RUN_WORDS["now"]).timestamp()


@pytest.mark.parametrize("case", RUN_WORDS["states"], ids=lambda case: case["name"])
def test_a_state_reads_as_the_fixture_says(case: dict[str, Any]) -> None:
    lead, detail, _ = state_words(case["row"], own=case["own"], now=NOW)
    assert (lead, detail) == (case["lead"], case["detail"])
    assert state_text(case["row"], own=case["own"], now=NOW) == case["want"]


@pytest.mark.parametrize("case", RUN_WORDS["checks"], ids=lambda case: case["name"])
def test_the_checks_read_as_the_fixture_says(case: dict[str, Any]) -> None:
    assert checks_text(case["checks"]) == case["want"]


def test_the_failing_check_named_is_the_longest_streak_then_the_latest() -> None:
    checks = [
        {"name": "ruff", "latest": "fail", "streak": 3, "last_ran_at": "2026-01-10T11:00:00Z"},
        {"name": "mypy", "latest": "error", "streak": 3, "last_ran_at": "2026-01-10T11:30:00Z"},
        {"name": "pytest", "latest": "pass", "streak": 9, "last_ran_at": "2026-01-10T11:50:00Z"},
    ]
    assert failing_check(checks) == checks[1]
    assert failing_check(checks[2:]) is None
    # A state this build does not know reads as its name.
    assert state_text({"state": "paused_by_operator"}, own=True, now=NOW) == "Paused by operator"


def test_whom_a_run_names() -> None:
    assert [who(a, own=False) for a in ("human:maya", "process:sa:bot-1", "")] == [
        "maya",
        "a person",
        "a person",
    ]
    assert who("human:maya", own=True) == "you"
    assert [person(a, own=False) for a in ("human:maya", "process:ci-bot", "")] == [
        "maya",
        "ci-bot",
        "",
    ]


def test_short_ids_differ_from_each_other() -> None:
    plugin, sdk = "cc-1a2b3c4d5e6f7a8b", "0123456789abcdef"
    assert short_run_ids([plugin, sdk]) == {plugin: "cc-1a2b3c4d", sdk: "0123456789ab"}
    # Two ids that share their first 11 characters are lengthened until they differ; a
    # third that differs early keeps its short form.
    twins = ["cc-1a2b3c4d5", "cc-1a2b3c4d6", "cx-00000000ff"]
    assert short_run_ids(twins) == {
        "cc-1a2b3c4d5": "cc-1a2b3c4d5",
        "cc-1a2b3c4d6": "cc-1a2b3c4d6",
        "cx-00000000ff": "cx-00000000",
    }
    # An id that is the start of another is told apart by the other's next character.
    nested = ["0123456789abc", "0123456789abcd"]
    shorts = short_run_ids(nested)
    assert shorts == {"0123456789abc": "0123456789abc", "0123456789abcd": "0123456789abcd"}
    assert short_run_ids(["r1", "r1"]) == {"r1": "r1"}


@pytest.mark.parametrize(
    ("cwd", "shown"),
    [
        ("/home/sam/wt/api", "~/wt/api"),
        ("/Users/sam/wt/api", "~/wt/api"),
        ("/root/wt", "~/wt"),
        ("/home/sam", "~"),
        ("C:\\Users\\sam\\wt\\api", "~\\wt\\api"),
        ("/srv/wt/api", "/srv/wt/api"),
        ("/home2/sam/wt", "/home2/sam/wt"),
        ("/rooted/wt", "/rooted/wt"),
    ],
)
def test_a_home_directory_reads_as_tilde(cwd: str, shown: str) -> None:
    assert short_home(cwd) == shown


def _own(run_id: str, cwd: str, *, at: str = "2026-01-10T11:00:00Z", own: bool = True) -> Any:
    return {"run_id": run_id, "namespace": "team", "cwd": cwd, "own": own, "last_activity_at": at}


@pytest.mark.parametrize(
    ("directory", "found"),
    [
        ("/home/sam/wt/api", "api"),
        ("/home/sam/wt/api/docs", "api"),
        # The deepest worktree holding the directory wins over the one above it.
        ("/home/sam/wt/api/server/src", "server"),
        ("/home/sam/wt/api/server", "server"),
        # A worktree whose name only starts like the directory's holds nothing of it.
        ("/home/sam/wt/api-2", None),
        ("/home/sam/wt", None),
    ],
)
def test_the_run_of_a_directory_is_the_nearest_worktree_holding_it(
    directory: str, found: str | None
) -> None:
    rows = [
        _own("api", "/home/sam/wt/api"),
        _own("server", "/home/sam/wt/api/server"),
        # Another's run is never yours, and a run with no worktree is nowhere.
        _own("other", "/home/sam/wt/api-2", own=False),
        _own("nowhere", ""),
    ]
    # As `loom runs show .` reads it: the real path, as the worktrees are read.
    answer = run_at(rows, PurePath(os.path.realpath(directory)))
    assert answer == (None if found is None else ("team", found))


def test_of_two_runs_in_one_worktree_the_latest_active_is_opened() -> None:
    rows = [
        _own("older", "/home/sam/wt/api", at="2026-01-10T10:00:00Z"),
        _own("newer", "/home/sam/wt/api", at="2026-01-10T11:59:00Z"),
        _own("oldest", "/home/sam/wt/api", at="2026-01-10T09:00:00Z"),
    ]
    assert run_at(rows, PurePath(os.path.realpath("/home/sam/wt/api"))) == ("team", "newer")


def test_who_sees_a_run() -> None:
    entries = [
        {"kind": "you", "name": ""},
        {"kind": "namespace_readers", "name": "my-team"},
        {"kind": "repo_maintainers", "name": "acme/api"},
        {"kind": "repo_readers", "name": "acme/api"},
    ]
    said = "you, readers of my-team, maintainers of acme/api, readers of acme/api's code"
    assert visible_to_line(entries) == said
    assert visible_to_line([]) == ""


def test_a_run_with_no_summary_says_what_the_dashboard_says() -> None:
    words = RUN_WORDS["summary_empty"]
    for client in RUN_WORDS["plugin_clients"]:
        assert summary_empty("active", client) == words["plugin_active"]
        assert summary_empty("completed", client) == words["plugin_closed"]
    assert summary_empty("active", "sdk-python") == words["other"]
    assert summary_empty("completed", "") == words["other"]


def test_the_run_words_are_the_fixtures() -> None:
    assert cli_person.LINK_SOURCE_WORDS == RUN_WORDS["link_source"]
    assert cli_person.PENDING_CAUSE_WORDS == RUN_WORDS["pending_cause"]
    assert cli_person.UNREAD_QUESTION == RUN_WORDS["unread_question"]
    assert list(cli_person.PLUGIN_CLIENTS) == RUN_WORDS["plugin_clients"]
    assert cli_person.SUMMARY_EMPTY == RUN_WORDS["summary_empty"]
    assert cli_person.SECTION_EMPTY == RUN_WORDS["section_empty"]
