"""Out-of-date-check coverage: the cause of a repository entry, checked in the order the
entry, the forge, the global switches, then the entry's own state, so the fix named always
cures the cause; and the words every surface prints for it."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app import event_coverage as app
from server.code.app import index_status, memory_links
from server.code.domain import event_coverage as ec
from server.code.domain.event_coverage import (
    CAUSES,
    NO_REPOSITORY,
    CoverageCause,
    coverage_cause,
    coverage_for,
    fix_text,
    forge_host,
    gap_of,
)
from server.code.domain.index.remote import repo_tag
from server.settings import settings
from tests.unit.code_fixtures import repo_config

_GITHUB = "https://github.com/o/r.git"
_FORGEJO = "https://git.example.internal/o/r.git"
_GITLAB = "https://gitlab.example.internal/o/r.git"


@pytest.fixture(autouse=True)
def _all_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(settings, "memory_code_links_enabled", True)
    monkeypatch.setattr(settings, "code_gh_items_enabled", True)


def _entry(**fields: Any) -> Any:
    return repo_config(**({"repo": "o/r", "git_remote": _GITHUB, "github_token": "t"} | fields))


# Each case also holds the condition of the cause after it, so every cause is shown to win
# over the next one.
_IN_ORDER: list[tuple[str, dict[str, Any], dict[str, Any], bool]] = [
    # the forge comes before the switches: turning PR history on cures nothing there
    ("forge_unsupported", {"git_remote": _GITLAB}, {"code_pr_history_enabled": False}, False),
    (
        "pr_history_off",
        {},
        {"code_pr_history_enabled": False, "memory_code_links_enabled": False},
        False,
    ),
    ("link_worker_off", {}, {"memory_code_links_enabled": False}, False),
    ("awaiting_first_index", {"forge": "forgejo", "git_remote": _FORGEJO}, {}, False),
    (
        "forge_merged_only",
        {"forge": "forgejo", "git_remote": _FORGEJO, "github_token": ""},
        {},
        True,
    ),
    ("no_github_token", {"github_token": ""}, {"code_gh_items_enabled": False}, True),
    ("issue_sync_off", {}, {"code_gh_items_enabled": False}, True),
    ("", {}, {}, True),
]


@pytest.mark.parametrize(
    ("cause", "fields", "switches", "has_head"), _IN_ORDER, ids=[c[0] or "on" for c in _IN_ORDER]
)
def test_every_cause_in_order(
    monkeypatch: pytest.MonkeyPatch,
    cause: str,
    fields: dict[str, Any],
    switches: dict[str, Any],
    has_head: bool,
) -> None:
    for name, value in switches.items():
        monkeypatch.setattr(settings, name, value)
    assert coverage_cause(_entry(**fields), has_head=has_head) == cause


def test_unsupported_forge_wins_over_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turning a switch on would change nothing for a forge Loom reads no PR history from."""
    for name in ("code_pr_history_enabled", "memory_code_links_enabled", "code_gh_items_enabled"):
        monkeypatch.setattr(settings, name, False)
    entry = _entry(git_remote=_GITLAB, github_token="")
    assert coverage_cause(entry, has_head=False) == "forge_unsupported"


def test_an_entry_read_from_its_git_history_has_merged_prs_only() -> None:
    entry = _entry(git_remote="https://git.example.internal/o/r.git", forge="git")
    assert coverage_cause(entry, has_head=True) == "forge_merged_only"


def test_a_repository_not_indexed_comes_first() -> None:
    assert coverage_cause(None, has_head=True) == "repo_not_indexed"


def test_registry_entry_without_token_is_added_without_token() -> None:
    """A self-service entry takes only the token given to code.repo.add, never
    LOOM_CODE_GITHUB_TOKEN; an operator entry already folds that setting into its own."""
    assert coverage_cause(_entry(github_token="", source="registry"), has_head=True) == (
        "added_without_token"
    )
    assert coverage_cause(_entry(github_token=""), has_head=True) == "no_github_token"


def test_a_self_service_entry_never_awaits_its_first_index() -> None:
    """A registry entry builds its own first index; only a configured one waits for
    `loom code backfill`."""
    assert coverage_cause(_entry(source="registry"), has_head=False) == ""
    assert coverage_cause(_entry(), has_head=False) == "awaiting_first_index"


def test_status_line_for_off_partial_and_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    off = coverage_for(_entry(), "pr_history_off")
    assert off.line == (
        "unavailable: out-of-date checks for github.com/o/r — PR history is off; "
        "the Loom operator sets LOOM_CODE_PR_HISTORY_ENABLED=true"
    )
    partial = coverage_for(_entry(github_token=""), "no_github_token")
    assert (partial.state, partial.line) == (
        "partial",
        "partial: out-of-date checks for github.com/o/r (merged PRs only) — no GitHub token; "
        "the Loom operator sets LOOM_CODE_GITHUB_TOKEN (or the entry's github_token)",
    )
    on = coverage_for(_entry(), "")
    assert (on.state, on.cause, on.line, on.repo_tag) == ("on", "", "on", repo_tag(_GITHUB))


def test_coverage_keeps_the_tag_its_caller_asked_about() -> None:
    """The tag a caller resolved the entry from stays, even when the trunk's own remote
    hashes to another (a fork entry is a member of the repository)."""
    assert coverage_for(_entry(), "", tag="repo:0123456789").repo_tag == "repo:0123456789"
    assert coverage_for(_entry(), "").repo_tag == repo_tag(_GITHUB)


def test_a_repository_known_only_by_its_tag_is_named_by_it() -> None:
    cov = coverage_for(None, "repo_not_indexed", tag="repo:0123456789")
    assert (cov.repo, cov.repo_tag) == ("", "repo:0123456789")
    assert cov.line == (
        "unavailable: out-of-date checks for repo:0123456789 — this repository is not indexed "
        "on this Loom; tell the user, and index it only at their request (code.repo.add)"
    )


def test_no_repository_names_none() -> None:
    assert NO_REPOSITORY.line == (
        "unavailable: out-of-date checks — no repository is indexed on this Loom; "
        "tell the user, and index one only at their request (code.repo.add)"
    )
    assert gap_of(NO_REPOSITORY) is not None


@pytest.mark.parametrize("cause", list(CAUSES))
def test_fix_text_names_the_operator_and_never_says_set(cause: CoverageCause) -> None:
    text, fix = CAUSES[cause], fix_text(coverage_for(_entry(), cause))
    assert not fix.startswith("set ")
    if text.setting:
        assert fix == f"the Loom operator sets {text.setting}"
    else:
        assert fix == text.action and fix


def test_gap_of_is_none_when_on_or_nobody_can_fix_it() -> None:
    assert gap_of(coverage_for(_entry(), "")) is None
    for cause, text in CAUSES.items():
        gap = gap_of(coverage_for(_entry(), cause))
        if not text.setting and text.action == ec.NOTHING:
            assert gap is None, cause
            continue
        assert gap is not None, cause
        partial = " (merged PRs only)" if text.state == "partial" else ""
        assert (gap.state, gap.feature, gap.cause) == (
            text.state,
            f"out-of-date checks{partial}",
            text.reason,
        )
        assert gap.fix == fix_text(coverage_for(_entry(), cause))


def test_every_startup_gap_line_fits_forty_tokens() -> None:
    """The plugin prints a gap as `gapLine` or `partialLine`; a line over 160 characters
    (40 tokens) would be cut."""
    covs = [coverage_for(_entry(), cause) for cause in CAUSES] + [NO_REPOSITORY]
    for cov in covs:
        gap = gap_of(cov)
        if gap is None:
            continue
        word = "unavailable" if gap.state == "off" else "partial"
        line = f"{word}: {gap.feature} — {gap.cause}; {gap.fix}"
        assert len(line) <= 160, line


@pytest.mark.parametrize(
    ("remote", "repo", "host"),
    [
        ("https://git.example.internal/o/r.git", "", "git.example.internal"),
        ("git@git.example.internal:o/r.git", "", "git.example.internal"),
        ("", "o/r", "github.com"),  # a bare owner/name is a GitHub repository
        ("file:///srv/r.git", "", ""),  # parses as neither
    ],
    ids=["https", "scp", "slug", "unparsable"],
)
def test_forge_host(remote: str, repo: str, host: str) -> None:
    assert forge_host(repo_config(repo=repo, git_remote=remote)) == host


def test_a_forge_cause_names_its_own_host() -> None:
    entry = _entry(forge="forgejo", git_remote=_FORGEJO, repo="git.example.internal/o/r")
    cov = coverage_for(entry, coverage_cause(entry, has_head=True))
    assert cov.cause == "forge_merged_only"
    assert cov.reason == "git.example.internal remotes have merged PRs only in Loom"
    assert cov.repo == "git.example.internal/o/r"  # never the entry's org/namespace label
    assert gap_of(cov) is None


# --- the code-app read --------------------------------------------------------------


@pytest.mark.asyncio
async def test_event_coverage_reads_the_head_only_when_the_answer_turns_on_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[tuple[str, str]] = []
    head = {"code-x": ""}

    async def _head(org: str, ns: str) -> str:
        asked.append((org, ns))
        return head[ns]

    monkeypatch.setattr(app, "indexed_head", _head)
    tag = repo_tag(_GITHUB)
    assert (await app.event_coverage("o", tag, cfg=_entry())).cause == "awaiting_first_index"
    head["code-x"] = "a" * 40
    cov = await app.event_coverage("o", tag, cfg=_entry())
    assert (cov.state, cov.repo, cov.repo_tag) == ("on", "github.com/o/r", tag)
    assert asked == [("o", "code-x")] * 2
    monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    assert (await app.event_coverage("o", tag, cfg=_entry())).cause == "pr_history_off"
    assert len(asked) == 2  # an earlier cause decides without the head


@pytest.mark.asyncio
async def test_event_coverage_of_no_entry_is_known_by_its_tag_only() -> None:
    cov = await app.event_coverage("o", "repo:0123456789", cfg=None)
    assert (cov.cause, cov.repo, cov.repo_tag) == ("repo_not_indexed", "", "repo:0123456789")


def test_entry_for_tag_is_the_trunk_of_the_tagged_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trunk = repo_config(namespace="code-r", repo="o/r", git_remote=_GITHUB, git_branch="main")
    branch = repo_config(namespace="code-r-25", repo="o/r", git_remote=_GITHUB, git_branch="25.8")
    other = repo_config(
        org="p", namespace="code-r", repo="o/r", git_remote=_GITHUB, git_branch="main"
    )
    monkeypatch.setattr(memory_links, "configured_repos", lambda: [branch, other, trunk])
    assert memory_links.entry_for_tag("o", repo_tag(_GITHUB)) == trunk
    assert memory_links.entry_for_tag("o", "repo:0123456789") is None
    assert memory_links.entry_for_tag("q", repo_tag(_GITHUB)) is None


@pytest.mark.asyncio
async def test_git_heads_is_one_read_of_every_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[list[str]] = []

    class _Repo:
        def __init__(self, ch: Any = None) -> None:
            pass

        async def state_values_for_keys(self, keys: list[str]) -> dict[str, Any]:
            asked.append(keys)
            return {"git_head": {("o", "code-r"): "a" * 40}}

    monkeypatch.setattr(memory_links, "CodeRepo", _Repo)
    assert await memory_links.git_heads() == {("o", "code-r"): "a" * 40}
    assert asked == [["git_head"]]


# --- code.index_status --------------------------------------------------------------


@pytest.mark.asyncio
async def test_index_status_carries_the_entry_coverage(monkeypatch: pytest.MonkeyPatch) -> None:
    """From the entry and the head the call already holds: no extra read, and the
    settings as they are now, not as the cached status saw them."""
    from server.code.api.models_status import CodeIndexStatusInput, CodeIndexStatusOutput

    entry = _entry(github_token="")
    cached = CodeIndexStatusOutput(repo="o/r", branch="main", namespace="code-x")

    async def _status(cfg: Any, **_: Any) -> CodeIndexStatusOutput:
        return cached

    async def _state(org: str, ns: str) -> dict[str, Any]:
        return {"git_head": {"value": "a" * 40}}

    async def _summary(org: str, ns: str, **_: Any) -> tuple[int, str]:
        return 0, ""

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(index_status, "resolve_code_identity", lambda org, ns: ("o", "code-x"))
    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: entry)
    monkeypatch.setattr(index_status, "_repo_status_cached", _status)
    monkeypatch.setattr(index_status, "_state_for_status", _state)
    monkeypatch.setattr(index_status, "symbol_stats_summary_cached", _summary)
    monkeypatch.setattr(index_status, "unit_risk_summary_cached", _summary)

    out = await index_status.handle_code_index_status(CodeIndexStatusInput(brief=True))
    assert out.event_coverage is not None
    assert out.event_coverage.cause == "no_github_token"
    assert out.event_coverage.line.startswith("partial: out-of-date checks for github.com/o/r")
    assert "the Loom operator sets LOOM_CODE_GITHUB_TOKEN" in out.event_coverage.line
    assert cached.event_coverage is None  # set on the call's copy

    monkeypatch.setattr("server.code.domain.index.repos.repo_for_namespace", lambda org, ns: None)
    out = await index_status.handle_code_index_status(CodeIndexStatusInput())
    assert out.event_coverage is None  # no entry indexes the namespace
