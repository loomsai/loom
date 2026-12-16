"""A run's repository reference: the id and owner/name it names without the registry, and
what the registry adds for an owner/name or a code namespace, only for a repository the
caller may read."""

from __future__ import annotations

import pytest

from server.code.app import repo_scope
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RegistryUnread
from server.observability import degradations
from server.tasks.app import repo_ref as repo_ref_app
from server.tasks.domain.repo_ref import RepoRef, parse

ACME_ID = repo_tag("github.com/acme/api").removeprefix("repo:")


@pytest.mark.parametrize(
    "ref",
    [
        "github.com/acme/api",
        "https://github.com/Acme/API.git",
        "git@github.com:acme/api.git",
        "ssh://git@github.com:22/acme/api",
    ],
)
def test_a_remote_or_host_owner_name_names_its_id_and_owner_name(ref: str) -> None:
    assert parse(ref) == RepoRef(ACME_ID, "acme/api")


def test_a_repo_tag_or_bare_id_names_the_id_and_no_name() -> None:
    assert parse(f"repo:{ACME_ID}") == RepoRef(ACME_ID, "")
    assert parse(ACME_ID) == RepoRef(ACME_ID, "")


def test_an_owner_name_alone_names_no_id() -> None:
    assert parse("acme/api") == RepoRef("", "acme/api")
    assert parse("") == RepoRef("", "")


def test_a_long_reference_is_bounded() -> None:
    ref = "github.com/acme/" + "x" * 400
    assert len(parse(ref).name) <= 200


def test_the_name_loses_its_control_characters() -> None:
    assert parse("github.com/acme/ap\x1b[31mi").name == "acme/ap[31mi"


def _registry(
    monkeypatch: pytest.MonkeyPatch,
    known: dict[str, repo_scope.Repository],
    readable: frozenset[str] = frozenset({"code-acme"}),
) -> list[str]:
    """The registry knows `known`; the caller reads the trunk namespaces in `readable`.
    Returns the namespaces the gate was asked about."""
    gated: list[str] = []

    def resolve_repository(org: str, ref: str) -> repo_scope.Repository | None:
        return next((r for r in known.values() if ref in (r.name, r.code_namespace)), None)

    async def readable_repo_namespace(org: str, code_namespace: str) -> str:
        gated.append(code_namespace)
        return code_namespace if code_namespace in readable else ""

    monkeypatch.setattr(repo_ref_app, "resolve_repository", resolve_repository)
    monkeypatch.setattr(repo_ref_app, "repositories_by_id", lambda org: known)
    monkeypatch.setattr(repo_ref_app, "readable_repo_namespace", readable_repo_namespace)
    return gated


@pytest.mark.asyncio
async def test_the_registry_resolves_an_owner_name_and_names_a_known_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = repo_scope.Repository(ACME_ID, "Acme/API", "code-acme")
    _registry(monkeypatch, {ACME_ID: repo})
    assert await repo_ref_app.resolve("o", "Acme/API") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", "code-acme") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", f"repo:{ACME_ID}") == RepoRef(ACME_ID, "Acme/API")
    assert await repo_ref_app.resolve("o", "other/repo") == RepoRef("", "other/repo")


@pytest.mark.asyncio
async def test_a_repository_the_caller_cannot_read_answers_as_an_unknown_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A restricted repository's owner/name, code namespace or id confirms nothing: no id
    for a name or a namespace, and no registry name for an id."""
    secret_id = repo_tag("github.com/acme/secret").removeprefix("repo:")
    secret = repo_scope.Repository(secret_id, "acme/secret", "code-acme-secret")
    gated = _registry(monkeypatch, {secret_id: secret})
    for ref in ("acme/secret", "code-acme-secret", f"repo:{secret_id}", secret_id):
        assert await repo_ref_app.resolve("o", ref) == parse(ref), ref
    assert await repo_ref_app.resolve("o", "unknown/repo") == parse("unknown/repo")
    assert gated == ["code-acme-secret"] * 4, "the gate is asked only about a known repository"


@pytest.mark.asyncio
async def test_an_unread_registry_keeps_what_the_reference_says_and_notes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unread(*a: object) -> None:
        raise RegistryUnread("not read yet")

    monkeypatch.setattr(repo_ref_app, "resolve_repository", unread)
    monkeypatch.setattr(repo_ref_app, "repositories_by_id", unread)
    with degradations.scoped():
        assert await repo_ref_app.resolve("o", "acme/api") == RepoRef("", "acme/api")
        assert await repo_ref_app.resolve("o", "github.com/acme/api") == RepoRef(
            ACME_ID, "acme/api"
        )
        notes = degradations.current()
    assert any("run_state: registry_unread" in n for n in notes), notes
