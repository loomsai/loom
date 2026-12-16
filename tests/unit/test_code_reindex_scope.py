"""code.reindex moves the ingest watermark of a namespace a repository entry indexes, and
of no other: no ingest walks a namespace without an entry, so it answers as not
configured (404), as code.refresh does."""

from __future__ import annotations

import asyncio

import pytest

from server.code.api.models_ingest import CodeReindexInput
from server.code.app import admin
from server.core.errors import NotFoundError
from server.settings import settings
from tests.unit.code_fixtures import repo_config

HEAD, BEFORE = "a" * 40, "b" * 40


class _Repo:
    def __init__(self) -> None:
        self.written: list[tuple[str, str, str, str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return BEFORE

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.written.append((org, ns, key, value))


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    """o/code-a, the scalar entry (`LOOM_CODE_*`), is the one configured entry."""
    from server.code.domain.index import repos

    out = _Repo()
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "code-a")
    monkeypatch.setattr(repos, "configured_repos", lambda: [repo_config(namespace="code-a")])
    monkeypatch.setattr(admin, "CodeRepo", lambda: out)
    return out


@pytest.mark.parametrize(
    ("org", "ns"), [("other-org", "code-a"), ("o", "code-b")], ids=["other_org", "same_org"]
)
def test_a_namespace_no_entry_indexes_is_refused_and_nothing_is_written(
    store: _Repo, org: str, ns: str
) -> None:
    with pytest.raises(NotFoundError, match=f"{org}/{ns} has no repository entry, so no ingest"):
        asyncio.run(
            admin.handle_code_reindex(CodeReindexInput(org=org, namespace=ns, git_head=HEAD))
        )
    assert store.written == []


def test_the_entrys_namespace_moves_its_watermark(store: _Repo) -> None:
    out = asyncio.run(
        admin.handle_code_reindex(CodeReindexInput(org="o", namespace="code-a", git_head=HEAD))
    )
    assert (out.previous_head, out.new_head) == (BEFORE, HEAD)
    assert store.written == [("o", "code-a", "git_head", HEAD)]
