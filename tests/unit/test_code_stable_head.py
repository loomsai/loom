"""A result built at one indexed head (`server/code/app/stable_head.py`): built again
while the head moves under it, and keepable only when nothing degraded it."""

from __future__ import annotations

import asyncio
import contextvars
from typing import Any

import pytest

from server.code.app.stable_head import at_stable_head
from server.core.errors import OverloadedError
from server.observability import degradations
from server.settings import settings


class _Repo:
    def __init__(self, head: str = "h0") -> None:
        self.head = head
        self.reads = 0

    async def get_state(self, org: str, ns: str, key: str) -> str:
        assert (org, ns, key) == ("acme", "repo", "git_head")
        self.reads += 1
        return self.head


def _run(repo: _Repo, build: Any) -> tuple[tuple[Any, str, bool], list[str]]:
    """(at_stable_head's answer, the request's notes after it)."""

    async def main() -> tuple[tuple[Any, str, bool], list[str]]:
        degradations.begin()
        got = await at_stable_head(repo, "acme", "repo", build, what="drawing the diagram")  # type: ignore[arg-type]
        return got, degradations.current()

    return contextvars.copy_context().run(asyncio.run, main())


def test_a_stable_head_returns_the_value_the_head_and_keepable():
    repo = _Repo()
    seen: list[str] = []

    async def build(head: str) -> str:
        seen.append(head)
        return f"built at {head}"

    (value, head, kept), notes = _run(repo, build)
    assert (value, head, kept) == ("built at h0", "h0", True)
    assert seen == ["h0"] and repo.reads == 2
    assert notes == []


def test_the_first_attempt_builds_at_the_head_the_caller_read():
    repo = _Repo("h1")
    seen: list[str] = []

    async def build(head: str) -> str:
        seen.append(head)
        return head

    async def main() -> tuple[str, str, bool]:
        degradations.begin()
        return await at_stable_head(repo, "acme", "repo", build, what="x", head="h1")  # type: ignore[arg-type]

    assert contextvars.copy_context().run(asyncio.run, main()) == ("h1", "h1", True)
    assert seen == ["h1"] and repo.reads == 1, "only the read after the build"


def test_a_retry_after_the_callers_head_moved_reads_the_head_again():
    repo = _Repo("h1")
    seen: list[str] = []

    async def build(head: str) -> str:
        seen.append(head)
        return head

    async def main() -> tuple[str, str, bool]:
        degradations.begin()
        return await at_stable_head(repo, "acme", "repo", build, what="x", head="h0")  # type: ignore[arg-type]

    assert contextvars.copy_context().run(asyncio.run, main()) == ("h1", "h1", True)
    assert seen == ["h0", "h1"] and repo.reads == 3


def test_a_head_that_moves_once_rebuilds_and_drops_the_first_attempts_notes():
    repo = _Repo()
    seen: list[str] = []

    async def build(head: str) -> str:
        seen.append(head)
        if len(seen) == 1:
            degradations.partial("code", "first_attempt_only")
            repo.head = "h1"
        return f"built at {head}"

    (value, head, kept), notes = _run(repo, build)
    assert (value, head) == ("built at h1", "h1")
    assert seen == ["h0", "h1"]
    assert kept is True, "the served attempt did not degrade"
    assert notes == [], "the retried attempt's notes are dropped"


@pytest.mark.parametrize("attempts", [1, 3])
def test_a_head_that_moves_every_time_raises_overloaded_naming_what(monkeypatch, attempts: int):
    monkeypatch.setattr(settings, "code_map_render_attempts", attempts)
    repo = _Repo()
    builds = 0

    async def build(head: str) -> str:
        nonlocal builds
        builds += 1
        repo.head = f"h{builds}"
        return head

    with pytest.raises(OverloadedError) as caught:
        _run(repo, build)
    assert caught.value.message == (
        "Repository index changed while drawing the diagram; retry shortly."
    )
    assert caught.value.status_code == 503
    assert builds == attempts


def test_a_degraded_build_is_not_keepable_and_its_notes_reach_the_response():
    repo = _Repo()

    async def build(head: str) -> str:
        degradations.partial("code", "call_graph_skipped")
        return "smaller"

    (value, head, kept), notes = _run(repo, build)
    assert (value, head, kept) == ("smaller", "h0", False)
    assert any("call_graph_skipped" in n for n in notes), notes


def test_an_unkeepable_mark_without_a_note_is_not_keepable():
    repo = _Repo()

    async def build(head: str) -> str:
        degradations.unkeepable()
        return "partial"

    (_, _, kept), _notes = _run(repo, build)
    assert kept is False
