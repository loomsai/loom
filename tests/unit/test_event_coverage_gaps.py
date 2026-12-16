"""The `out_of_date_checks_<cause>` health problems: why out-of-date checks do not run for
the repositories whose memories name a PR or issue, by cause, all `info`.

Each process keeps a snapshot of the causes, re-read on the code_repos refresh timer; the
problems read the snapshot. The two reads are faked.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.code.domain.event_coverage import CAUSES
from server.memory.app import event_coverage_gaps as gaps
from server.observability.problems import HealthState, Problem, collect_problems, derive_status
from server.settings import settings
from tests.unit.code_fixtures import repo_config

pytestmark = pytest.mark.asyncio

_HEAD = "a" * 40


def _entry(namespace: str, repo: str, remote: str, **fields: Any) -> Any:
    return repo_config(
        **(
            {"namespace": namespace, "repo": repo, "git_remote": remote, "github_token": "t"}
            | fields
        )
    )


GITHUB = _entry("code-r", "o/r", "https://github.com/o/r.git")
NO_TOKEN = _entry("code-s", "o/s", "https://github.com/o/s.git", github_token="")
NO_TOKEN_2 = _entry("code-t", "o/t", "https://github.com/o/t.git", github_token="")
INTERNAL = _entry("code-u", "git.example.internal/o/u", "https://git.example.internal/o/u.git")
INTERNAL_2 = _entry("code-v", "git.example.internal/o/v", "https://git.example.internal/o/v.git")
OTHER_HOST = _entry("code-w", "scm.example.internal/o/w", "git@scm.example.internal:o/w.git")


class _Reads:
    """The two reads `refresh` makes: the (org, code namespace) pairs whose memories name a
    PR or issue, and every namespace's indexed head."""

    def __init__(self, repos: list[tuple[str, str]], heads: dict[tuple[str, str], str]):
        self.repos, self.heads = repos, heads
        self.fail = False
        self.calls = 0

    async def ref_repos(self, limit: int = 10_000, *, ch: Any = None) -> list[tuple[str, str]]:
        self.calls += 1
        if self.fail:
            raise TimeoutError("read timed out")
        return list(self.repos)

    async def git_heads(self, ch: Any = None) -> dict[tuple[str, str], str]:
        return dict(self.heads)


@pytest.fixture
def entries(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    configured = [GITHUB, NO_TOKEN, NO_TOKEN_2, INTERNAL, INTERNAL_2, OTHER_HOST]
    monkeypatch.setattr(gaps, "configured_repos", lambda: configured)
    monkeypatch.setattr(gaps, "registry_unread", lambda: False)
    return configured


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch, entries: list[Any]) -> _Reads:
    keys = [(e.org, e.namespace) for e in entries]
    reads = _Reads(keys, dict.fromkeys(keys, _HEAD))
    monkeypatch.setattr(gaps.store, "ref_repos", reads.ref_repos)
    monkeypatch.setattr(gaps.code, "git_heads", reads.git_heads)
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(settings, "memory_code_links_enabled", True)
    monkeypatch.setattr(settings, "code_gh_items_enabled", True)
    return reads


def _problems(*, names: bool = False) -> list[Problem]:
    st = HealthState(out_of_date_gaps=gaps.gaps(), out_of_date_names=names)
    return [p for p in collect_problems(settings, st) if p.code.startswith("out_of_date_checks_")]


async def test_the_snapshot_holds_one_row_per_cause_from_the_table(reads: _Reads) -> None:
    assert gaps.gaps() is None and _problems() == []  # not read yet
    await gaps.refresh()
    rows = {row["cause"]: row for row in gaps.gaps() or ()}
    assert set(rows) == {"forge_unsupported", "no_github_token"}  # GITHUB is on
    for cause, row in rows.items():
        text = CAUSES[cause]
        word = {"off": "unavailable", "partial": "partial"}[text.state]
        assert (row["word"], row["reason"], row["setting"], row["action"]) == (
            word,
            text.reason,
            text.setting,
            text.action,
        )
    assert rows["no_github_token"]["names"] == ("github.com/o/s", "github.com/o/t")
    assert rows["no_github_token"]["hosts"] == ()  # its reason names no host
    # `{host}` stays in the reason; the distinct hosts ride apart, sorted
    assert "{host}" in rows["forge_unsupported"]["reason"]
    assert rows["forge_unsupported"]["hosts"] == ("git.example.internal", "scm.example.internal")
    assert rows["forge_unsupported"]["names"] == (
        "git.example.internal/o/u",
        "git.example.internal/o/v",
        "scm.example.internal/o/w",
    )


async def test_tag_rows_raise_no_problem(reads: _Reads) -> None:
    """The repositories read are those the org indexes; one whose entry was removed since
    its refs were written is not indexed, and no `repo_not_indexed` problem is built."""
    reads.repos = [("o", "code-gone"), ("o", "code-r")]
    await gaps.refresh()
    assert gaps.gaps() == ()
    assert _problems() == []


async def test_a_first_index_not_finished_is_its_own_cause(reads: _Reads) -> None:
    reads.repos = [("o", "code-r")]
    reads.heads = {}
    await gaps.refresh()
    assert [row["cause"] for row in gaps.gaps() or ()] == ["awaiting_first_index"]


async def test_links_off_is_one_row_naming_no_repository(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_code_links_enabled", False)
    await gaps.refresh()
    assert reads.calls == 0  # nothing keeps the refs: not read
    (row,) = gaps.gaps() or ()
    assert (row["cause"], row["names"]) == ("link_worker_off", ())
    (problem,) = _problems()
    assert problem.message == (
        "unavailable: out-of-date checks — memory code links are off, so no memory is checked"
    )
    assert problem.fix == "the Loom operator sets LOOM_MEMORY_CODE_LINKS_ENABLED=true"
    # with no repository configured, there is nothing to check
    monkeypatch.setattr(gaps, "configured_repos", lambda: [])
    await gaps.refresh()
    assert gaps.gaps() == () and _problems() == []


async def test_a_failed_read_keeps_the_snapshot(reads: _Reads) -> None:
    await gaps.refresh()
    before = gaps.gaps()
    reads.fail = True
    await gaps.refresh()  # never raises
    assert gaps.gaps() == before and before


async def test_an_unread_registry_keeps_the_snapshot(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gaps, "registry_unread", lambda: True)
    await gaps.refresh()
    assert gaps.gaps() is None and reads.calls == 0


async def test_problems_are_info_and_count_first(reads: _Reads) -> None:
    await gaps.refresh()
    problems = {p.code: p for p in _problems()}
    assert set(problems) == {
        "out_of_date_checks_forge_unsupported",
        "out_of_date_checks_no_github_token",
    }
    assert {(p.severity, p.source) for p in problems.values()} == {("info", "workers")}
    token = problems["out_of_date_checks_no_github_token"]
    assert token.message == (
        "partial: out-of-date checks — 2 repositories whose memories name a PR or issue: "
        "no GitHub token"
    )
    assert (
        token.fix == "the Loom operator sets LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)"
    )
    # info never degrades the deployment
    assert derive_status(True, list(problems.values())) == "ok"


async def test_health_problem_names_no_host(reads: _Reads) -> None:
    """`/v1/health` answers anyone: the forge host of one org's entry, usually an internal
    name, never reaches it, and `their` follows the count it refers to. The doctor names
    the hosts and the repositories."""
    await gaps.refresh()
    (health,) = [p for p in _problems() if p.code == "out_of_date_checks_forge_unsupported"]
    assert health.message == (
        "unavailable: out-of-date checks — 3 repositories whose memories name a PR or issue: "
        "their remotes have no PR history in Loom"
    )
    assert "example.internal" not in health.message + health.fix
    assert health.fix == "nothing to do"
    (doctor,) = [
        p for p in _problems(names=True) if p.code == "out_of_date_checks_forge_unsupported"
    ]
    assert doctor.message == (
        "(optional) unavailable: out-of-date checks — 3 repositories whose memories name a PR "
        "or issue: git.example.internal, scm.example.internal remotes have no PR history in "
        "Loom (git.example.internal/o/u, git.example.internal/o/v, scm.example.internal/o/w)"
    )


async def test_the_doctor_gives_the_operator_fix_and_names_five(
    reads: _Reads, monkeypatch: pytest.MonkeyPatch
) -> None:
    many = [
        _entry(f"code-{i}", f"o/n{i}", f"https://github.com/o/n{i}.git", github_token="")
        for i in range(7)
    ]
    monkeypatch.setattr(gaps, "configured_repos", lambda: many)
    reads.repos = [(e.org, e.namespace) for e in many]
    reads.heads = dict.fromkeys(reads.repos, _HEAD)
    await gaps.refresh()
    (doctor,) = _problems(names=True)
    assert doctor.fix == "set LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)"
    assert doctor.message.startswith("(optional) partial: out-of-date checks — 7 repositories")
    assert doctor.message.endswith(
        "(github.com/o/n0, github.com/o/n1, github.com/o/n2, github.com/o/n3, github.com/o/n4, …)"
    )
