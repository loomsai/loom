"""The scope of `code.agent_use` (`resolve_scope`): which repositories a report covers in
each of its three forms, grouped by mirror and ranked by the window's activity. An
unreadable namespace answers as one with no repository, never a 403."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_agent_use import CodeAgentUseInput
from server.code.app import agent_use as app
from server.code.app.reach import CodeReach
from server.code.domain import agent_use as au
from server.core.datetimes import utc_now
from server.core.errors import NotFoundError, ValidationError

ORG = "o"
WINDOW = au.report_window(utc_now(), 28)


def cfg(ns: str, git_dir: str, repo: str, org: str = ORG) -> SimpleNamespace:
    return SimpleNamespace(org=org, namespace=ns, git_dir=git_dir, repo=repo)


CONFIGS = [
    cfg("api", "/m/api", "acme/api"),
    cfg("api-rel", "/m/api", "acme/api"),
    cfg("api-old", "/m/api", "acme/api"),
    cfg("web", "/m/web", "acme/web"),
    cfg("fork", "/m/fork", "acme/web"),
    cfg("tools", "/m/tools", "acme/tools"),
    cfg("theirs", "/m/theirs", "acme/theirs", org="other"),
]


class _Repo:
    def __init__(self, activity: dict[str, tuple[int, int]]) -> None:
        self.activity = activity
        self.asked: list[list[str] | None] = []

    async def scope_activity(
        self, org: str, window: au.Window, clients: tuple[str, ...], *, namespaces: Any = None
    ) -> dict[str, tuple[int, int]]:
        self.asked.append(namespaces)
        return {ns: n for ns, n in self.activity.items() if namespaces is None or ns in namespaces}


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: CONFIGS)
    monkeypatch.setattr(app, "configured_repos", lambda: CONFIGS)
    stub = _Repo({ns: (1, 1) for ns in ("api", "api-rel", "api-old", "web", "fork", "tools")})
    monkeypatch.setattr(app, "CodeRepo", lambda: stub)
    return stub


def resolve(readable: set[str], **kw: Any) -> app.Scope:
    reach = CodeReach(readable=frozenset(readable), admin=frozenset())
    return asyncio.run(
        app.resolve_scope(
            CodeAgentUseInput(**kw),
            op=app.OP,
            org=ORG,
            reach=reach,
            window=WINDOW,
            clients=("claude-code",),
        )
    )


def test_a_repository_is_every_readable_branch_on_its_mirror(repo: _Repo) -> None:
    scope = resolve({"api", "api-rel", "web"}, namespace="api-rel")
    assert scope.kind == "repository"
    assert scope.repos == {"acme/api": ["api", "api-rel"]}
    assert repo.asked == [["api", "api-rel"]]


def test_a_branch_narrows_the_repository_to_itself(repo: _Repo) -> None:
    scope = resolve({"api", "api-rel"}, namespace="api", branch="api-rel")
    assert scope.repos == {"acme/api": ["api-rel"]}
    outside = resolve({"api", "api-rel", "web"}, namespace="api", branch="web")
    assert (outside.repos, outside.candidates) == ({}, ())


@pytest.mark.parametrize("ns", ["api", "nowhere", "theirs"])
def test_an_unreadable_or_unknown_namespace_is_an_empty_scope(repo: _Repo, ns: str) -> None:
    scope = resolve({"web"}, namespace=ns)
    assert (scope.repos, scope.candidates) == ({}, ())
    assert repo.asked == []


def test_a_group_reads_its_members_repositories(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    called: list[tuple[str, str, str]] = []

    async def authorize(org: str, group: str, *, op: str) -> list[str]:
        called.append((org, group, op))
        return ["api", "tools"]

    monkeypatch.setattr(app.groups, "authorize", authorize)
    scope = resolve({"api", "api-rel", "tools", "web"}, repo_group="core")
    assert called == [(ORG, "core", "code.agent_use")]
    assert scope.kind == "repo_group"
    assert scope.repos == {"acme/api": ["api", "api-rel"], "acme/tools": ["tools"]}
    assert scope.members_left_out == 0
    assert repo.asked == [["api", "api-rel", "tools"]]


def test_a_group_refusal_reaches_the_caller(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    async def authorize(org: str, group: str, *, op: str) -> list[str]:
        raise NotFoundError(f"{op}: no repository group {group!r}")

    monkeypatch.setattr(app.groups, "authorize", authorize)
    with pytest.raises(NotFoundError):
        resolve({"api"}, repo_group="nope")


def test_every_readable_repository_ranked_with_twins_told_apart(repo: _Repo) -> None:
    repo.activity = {"api": (5, 0), "web": (9, 0), "fork": (1, 0), "theirs": (99, 0)}
    scope = resolve({"api", "api-rel", "web", "fork", "tools"})
    assert scope.kind == "readable"
    assert list(scope.repos) == ["acme/web (web)", "acme/api", "acme/web (fork)"]
    assert scope.candidates == ("api", "api-rel", "fork", "tools", "web")
    assert repo.asked == [None]  # org-wide, filtered to the readable ones


def test_past_50_repositories_the_rest_are_left_out(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    many = [cfg(f"n{i:02d}", f"/m/{i}", f"acme/r{i:02d}") for i in range(53)]
    monkeypatch.setattr(app, "configured_repos", lambda: many)
    repo.activity = {c.namespace: (i + 1, 0) for i, c in enumerate(many)}
    scope = resolve({c.namespace for c in many})
    assert len(scope.repos) == 50 and scope.left_out == 3
    assert next(iter(scope.repos)) == "acme/r52"


def test_the_first_repository_keeps_its_busiest_namespaces(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(au, "MAX_SCOPE_NAMESPACES", 2)
    repo.activity = {"api": (1, 0), "api-rel": (3, 0), "api-old": (2, 0)}
    scope = resolve({"api", "api-rel", "api-old"}, namespace="api")
    assert scope.repos == {"acme/api": ["api-old", "api-rel"]}
    assert scope.capped


@pytest.mark.parametrize(
    ("kw", "text"),
    [
        ({"namespace": "api", "repo_group": "core"}, "not both.*pass namespace='' with repo_group"),
        ({"branch": "api-rel"}, "branch needs namespace"),
    ],
)
def test_scope_rules_are_validation_errors(kw: dict[str, str], text: str) -> None:
    with pytest.raises(ValidationError, match=text):
        app.check_scope(CodeAgentUseInput(**kw), app.OP)


def test_the_named_namespace_survives_the_transports_default() -> None:
    inp = CodeAgentUseInput(repo_group="core")
    filled = inp.model_copy(update={"namespace": "code-default"})
    app.check_scope(filled, app.OP)
    assert filled.named_namespace == ""


def test_a_blank_namespace_is_the_sdk_agents_group_form() -> None:
    # An SDK Agent stamps its own namespace under the body; the body blanks it.
    inp = CodeAgentUseInput(namespace="", repo_group="core")
    app.check_scope(inp, app.OP)
    assert inp.named_namespace == ""


def test_an_unknown_client_is_refused() -> None:
    with pytest.raises(ValueError, match="client must be one of"):
        CodeAgentUseInput(client="vim")
    assert CodeAgentUseInput(client="codex").client == "codex"
