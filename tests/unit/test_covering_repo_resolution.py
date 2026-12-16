"""A coverage lookup reaches a repository's trunk by every spelling its `repo` field
takes, and answers an unknown repository, one the caller cannot read, an entry with no
repository id and one an unread registry hides alike: no row, the reference echoed,
`not_checked` for the reason `unknown`, and nothing else read."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from server.code.domain.index import repos
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RegistryUnread
from server.knowledge.api.models_covering import KnowledgeCoveringInput
from server.knowledge.app import code_readers, covering
from server.observability import degradations
from server.settings import settings
from tests.unit._covering_world import ORG, SESSION, World, anchor_row, page_document
from tests.unit._covering_world import world as world

READABLE_REPO = code_readers.readable_repo  # the world fixture fakes it
REMOTE = "https://github.com/acme/widgets.git"
WIDGETS_ID = repo_tag(REMOTE).removeprefix("repo:")


async def _answer(ref: str) -> dict[str, object]:
    out = await covering.handle_knowledge_covering(
        KnowledgeCoveringInput(org=ORG, namespace=SESSION, repo=ref, path="src/a.py")
    )
    return out.model_dump()


@pytest.mark.parametrize("ref", ["acme/unknown", "repo:fedcba9876", "code-secret"])
async def test_unknown_unreadable_and_idless_answer_alike(world: World, ref: str) -> None:
    """Fails when a repository that resolves to nothing for the caller answers anything
    but the unknown shape, or reads anything past the repository: the two cases would
    then differ in cost or in what they say."""
    world.repo = None
    world.anchors = [anchor_row("doc://a.md")]
    world.documents = [page_document("doc://a.md")]
    out = await _answer(ref)
    checked = out.pop("checked")
    assert out == {"repo": ref, "code_namespace": "", "rows": [], "total": 0}
    assert isinstance(checked, dict)
    assert (checked["repo"], checked["state"], checked["reason"]) == (
        ref,
        "not_checked",
        "unknown",
    )
    assert checked["reason_text"] == "unknown to this server, or you cannot read it"
    assert checked["note"] == f"{ref}: not checked: unknown to this server, or you cannot read it"
    assert [c for c, _ in world.calls if c not in ("repo", "take_up")] == []


async def test_an_unread_registry_answers_as_unknown_and_is_noted(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an unread registry fails the lookup, or answers unknown with no note
    saying why."""

    async def unread(org: str, ref: str) -> None:
        raise RegistryUnread("registry unread")

    monkeypatch.setattr(covering.code_readers, "readable_repo", unread)
    degradations.begin()
    out = await _answer("acme/widgets")
    assert (out["code_namespace"], out["total"]) == ("", 0)
    assert any("repo_registry_unread" in n for n in degradations.current())


async def test_a_readable_repository_answers_its_id_trunk_and_check(world: World) -> None:
    """Fails when a known repository answers the reference as sent instead of its id, or
    its check carries no name, trunk or line."""
    out = await _answer("acme/widgets")
    assert (out["repo"], out["code_namespace"]) == ("0123456789", "code-widgets")
    checked = out["checked"]
    assert isinstance(checked, dict)
    assert (checked["state"], checked["name"], checked["code_namespace"]) == (
        "checked",
        "acme/widgets",
        "code-widgets",
    )
    assert checked["note"].startswith("Loom has checked code-widgets up to ffffffffffff")


def _entry(namespace: str, branch: str, remote: str, repo: str) -> repos.RepoConfig:
    return repos.RepoConfig(
        org=ORG,
        namespace=namespace,
        repo=repo,
        git_dir=f"/tmp/{namespace}.git",
        git_remote=remote,
        git_branch=branch,
        path_prefixes=("",),
        github_token="",
        source="registry",
    )


@pytest.fixture
def registry(world: World, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """acme/widgets at its trunk `code-widgets` and a branch, and `code-local`, an entry
    with no remote and no owner/name, all readable: the real resolution and gate."""
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    repos.set_registry_repos(
        [
            _entry("code-widgets", "main", REMOTE, "acme/widgets"),
            _entry("code-widgets-fix", "fix/totals", REMOTE, "acme/widgets"),
            _entry("code-local", "main", "", "local-checkout"),
        ],
        frozenset(),
    )

    async def reach(org: str, namespace: str, role: object) -> bool:
        return True

    monkeypatch.setattr(covering.code_readers, "readable_repo", READABLE_REPO)
    monkeypatch.setattr(code_readers, "row_reach", reach)
    yield
    repos.set_registry_repos([], frozenset())


@pytest.mark.parametrize(
    "ref",
    [
        f"repo:{WIDGETS_ID}",
        WIDGETS_ID,
        "code-widgets",
        "code-widgets-fix",
        "acme/widgets",
        REMOTE,
        "github.com/acme/widgets",
    ],
)
async def test_each_spelling_resolves_to_the_trunk(registry: None, ref: str) -> None:
    """Fails when a spelling the `repo` field documents (an id form, a branch's code
    namespace, owner/name, a remote URL) does not reach the repository's id and trunk."""
    out = await _answer(ref)
    assert (out["repo"], out["code_namespace"]) == (WIDGETS_ID, "code-widgets")


@pytest.mark.parametrize("ref", ["code-local", "local-checkout"])
async def test_an_entry_with_no_repository_id_answers_as_unknown(
    world: World, registry: None, ref: str
) -> None:
    """Fails when an entry with no repository id (it can hold no repository document and
    no `repo:` tag) resolves, or reads anything past the repository."""
    out = await _answer(ref)
    assert (out["repo"], out["code_namespace"], out["total"]) == (ref, "", 0)
    assert [c for c, _ in world.calls if c != "take_up"] == []
