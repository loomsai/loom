"""A code registry of made-up entries for a unit test: the real resolver and
`repo_scope.shown_reference` read it, and it counts how often a test derives it."""

from __future__ import annotations

from dataclasses import dataclass, field
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.domain.index import repos
from server.code.domain.index.remote import entry_tag
from server.code.domain.index.repos import RegistryUnread


def entry(
    namespace: str, repo: str, git_remote: str, *, org: str = "acme", branch: str = "main"
) -> Any:
    """One configured entry: the code namespace of `branch` of `repo`, fetched from
    `git_remote`. The entry on `main` is the repository's trunk."""
    return SimpleNamespace(
        org=org, namespace=namespace, repo=repo, git_remote=git_remote, git_branch=branch
    )


def repo_id(configured: Any) -> str:
    """The id the registry derives for `configured`."""
    return entry_tag(configured.git_remote, configured.repo).removeprefix("repo:")


@dataclass
class Derivations:
    """How often the reads of a test derived the registry, counted as the registry
    derives its entries: once for each read of them outside a `derived_once` block, and
    once for each block that holds a read, however many reads run inside it."""

    outside: int = 0
    blocks: list[object] = field(default_factory=list)

    @property
    def count(self) -> int:
        return self.outside + len(self.blocks)

    def clear(self) -> None:
        self.outside = 0
        self.blocks.clear()


def configure(monkeypatch: pytest.MonkeyPatch, *entries: Any) -> Derivations:
    """The registry holds `entries`, and nothing else. Answers the count of its
    derivations."""
    derived = Derivations()

    def configured() -> list[Any]:
        block = repos._block()
        if block is None:
            derived.outside += 1
        elif not any(block is held for held in derived.blocks):
            derived.blocks.append(block)
        return list(entries)

    for module in ("server.code.domain.index.repos", "server.code.app.repo_scope"):
        monkeypatch.setattr(f"{module}.configured_repos", configured)
    return derived


def unread(monkeypatch: pytest.MonkeyPatch) -> None:
    """The registry has not been read: every reader of the entries refuses."""

    def refuse() -> list[Any]:
        raise RegistryUnread("the self-service repository registry is not read yet; retry")

    for module in ("server.code.domain.index.repos", "server.code.app.repo_scope"):
        monkeypatch.setattr(f"{module}.configured_repos", refuse)
