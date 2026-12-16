"""Knowledge reads say which sections may be stale, in process on a repository indexed
here and followed by the anchor pass: a section whose cited function's body changed
reads `changed` on its hit, with the commit, the change kind, the note and where to fix
it, and ranks below a fresh section that matches the query as well; a caller who
cannot read the repository gets the generic note and no code detail; a repository no
pass checks reads `unknown`; a section anchored by a glob alone reads `not_applicable`;
`knowledge.get` serves the owner, the write line and the stale sections, under the
Postgres authority too; and new text for a repository's own document is refused 423 and
stores nothing."""

from __future__ import annotations

import contextlib
import dataclasses
import shutil
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._in_process import stores  # noqa: E402
from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("kreads")
BILLING_PY = "def charge(card, amount):\n    return amount\n\n\ndef refund(card, amount):\n    return -amount\n"
STALE = (
    "# Billing\n\n<!-- loom:covers src/billing.py#charge -->\n\n"
    "To bill a card, call it with the amount in cents.\n"
)
FRESH = (
    "# Refunds\n\n<!-- loom:covers src/billing.py#refund -->\n\n"
    "To bill a card back, call it with the amount in cents.\n"
)
QUERY = "bill a card amount in cents"


@dataclasses.dataclass
class _Repo:
    repo: Repo
    trunk: str  # the repository's trunk code namespace
    rid: str
    ns: str  # the documents' namespace
    head: str = ""

    async def commit(self, files: dict[str, str], *, mv: tuple[str, str] | None = None) -> str:
        self.head = self.repo.commit(files, mv=mv)
        await index_commit(ORG, self.trunk, self.repo, self.head, [*files, *(mv or ())])
        return self.head

    async def write(self, uri: str, text: str, **fields: Any) -> None:
        from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
        from server.knowledge.app.writes import handle_knowledge_upsert

        fields.setdefault("tags", [f"repo:{self.rid}"])
        with as_writer(self.ns, self.trunk):
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG, namespace=self.ns, source_uri=uri, content=text, **fields
                )
            )

    async def follow(self) -> None:
        """The follow pass on the trunk, then the org's documents marked reconciled once,
        so the repository reads checked."""
        from server.core.datetimes import naive_utc_now
        from server.knowledge.app import anchor_reconcile
        from server.knowledge.app.anchor_pass import follow_repository
        from server.knowledge.domain.marks import iso

        result = await follow_repository(ORG, self.trunk)
        assert result is not None and not result.errors, result
        await anchor_reconcile.reconcile_cursor(ORG).write({"reconciled_at": iso(naive_utc_now())})


@contextlib.contextmanager
def as_writer(*namespaces: str) -> Iterator[None]:
    """In-process calls in this block act as a person's writer token on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="it@example.com",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.WRITER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


@pytest.fixture
async def repo(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Repo]:
    """acme/widgets-<tag> registered at its trunk with `src/billing.py` indexed and the
    anchor worker on."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    remote = f"https://github.com/acme/widgets-{tag}.git"
    git = Repo(tmp_path / "widgets")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-widgets-{tag}",
        repo=f"acme/widgets-{tag}",
        git_dir=str(git.root / ".git"),
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_self_service_enabled", True)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    env = _Repo(git, cfg.namespace, repo_tag(remote).removeprefix("repo:"), f"kr-{tag}")
    await env.commit({"src/billing.py": BILLING_PY})
    yield env
    set_registry_repos([], frozenset())


async def _search(env: _Repo, *namespaces: str) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app.knowledge_search import handle_knowledge_search

    with as_writer(*namespaces):
        return await handle_knowledge_search(
            KnowledgeSearchInput(
                org=ORG, namespace=env.ns, query=QUERY, top_k=10, namespace_scope="this"
            )
        )


async def _get(env: _Repo, uri: str, *namespaces: str) -> Any:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app.document_reads import handle_knowledge_get

    with as_writer(*namespaces):
        return await handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=env.ns, source_uri=uri)
        )


async def _stale_and_fresh(env: _Repo) -> tuple[str, str, str]:
    """Two documents matching QUERY alike, each citing one function; then a commit that
    changes `charge`'s body, followed: (stale uri, fresh uri, the commit)."""
    stale, fresh = f"doc://stale-{env.rid}.md", f"doc://fresh-{env.rid}.md"
    await env.write(stale, STALE, title="Billing")
    await env.write(fresh, FRESH, title="Refunds")
    changed = await env.commit(
        {"src/billing.py": BILLING_PY.replace("return amount", "return amount * 100")}
    )
    await env.follow()
    return stale, fresh, changed


def _by_uri(out: Any) -> dict[str, Any]:
    return {h.source_uri: h for h in out.results}


async def test_a_stale_section_says_where_to_fix_it_and_ranks_below_an_equal_fresh_one(
    repo: _Repo,
) -> None:
    """AC 2 and AC 8: the stale hit reads `changed` from the commit, with the part's
    change kind, the note naming the commit and the place to fix; the fresh hit ranks
    first and both are served."""
    stale, fresh, changed = await _stale_and_fresh(repo)
    out = await _search(repo, repo.ns, repo.trunk)
    uris = [h.source_uri for h in out.results]
    assert uris.index(fresh) < uris.index(stale), uris
    hits = _by_uri(out)
    hit = hits[stale]
    assert (hit.code_state, hit.code_changed_since) == ("changed", changed)
    (part,) = hit.stale_anchors
    assert (part.state, part.change_kind, part.declared) == (
        "changed",
        "body",
        "src/billing.py#charge",
    )
    assert part.change_readable and part.place is not None and part.place.path == "src/billing.py"
    assert changed[:12] in hit.stale_note and "`src.billing::charge` (body)" in hit.stale_note
    assert hit.stale_note.endswith("fix it with knowledge.upsert)")
    assert hit.text_owner is not None and hit.text_owner.kind == "loom"
    assert (hits[fresh].code_state, hits[fresh].stale_anchors, hits[fresh].stale_note) == (
        "fresh",
        [],
        "",
    )


async def test_a_caller_who_cannot_read_the_repository_gets_the_generic_note(
    repo: _Repo,
) -> None:
    """AC 10: the reader of the document who cannot read the repository is told its
    section may be stale, with no path, name, commit or author, on a hit and on get."""
    anchored = repo.head
    stale, _, changed = await _stale_and_fresh(repo)
    hit = _by_uri(await _search(repo, repo.ns))[stale]
    assert hit.code_state == "changed" and hit.code_changed_since == ""
    (part,) = hit.stale_anchors
    assert not part.change_readable
    assert (part.place, part.was, part.latest_commit, part.latest_author) == (None, None, "", "")
    for secret in (changed[:7], anchored[:7], "src/billing.py", "charge", repo.trunk, repo.rid):
        assert secret not in hit.stale_note, (secret, hit.stale_note)
    (mark,) = (await _get(repo, stale, repo.ns)).stale_sections or []
    assert not mark.change_readable and mark.cannot_check_note
    # a part keeps what the document's own text declares and the stored repository id
    for served in (part.model_dump_json(), mark.model_dump_json()):
        for secret in (changed[:7], anchored[:7], repo.trunk, "src.billing::charge"):
            assert secret not in served, secret


async def test_a_repository_no_pass_checks_reads_unknown(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """AC 12 (`unknown`): with the anchor worker off, an anchored section's hit reads
    `unknown`, never fresh."""
    from server.settings import settings

    uri = f"doc://unchecked-{repo.rid}.md"
    await repo.write(uri, FRESH)
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    assert _by_uri(await _search(repo, repo.ns, repo.trunk))[uri].code_state == "unknown"


async def test_a_section_anchored_by_a_glob_alone_reads_not_applicable(repo: _Repo) -> None:
    """AC 11: a glob follows no code, so its section's hit carries no code state after its
    files change, and no stale note."""
    uri = f"doc://globbed-{repo.rid}.md"
    await repo.write(
        uri,
        "---\npaths: ['src/**']\n---\n"
        + FRESH.replace("<!-- loom:covers src/billing.py#refund -->\n\n", ""),
    )
    await repo.commit({"src/billing.py": BILLING_PY + "\n\ndef void(card):\n    return 0\n"})
    await repo.follow()
    hit = _by_uri(await _search(repo, repo.ns, repo.trunk))[uri]
    assert (hit.code_state, hit.stale_anchors, hit.stale_note) == ("", [], "")


async def test_get_serves_the_owner_the_write_line_and_the_stale_sections(repo: _Repo) -> None:
    stale, fresh, changed = await _stale_and_fresh(repo)
    got = await _get(repo, stale, repo.ns, repo.trunk)
    assert got.text_owner is not None and got.text_owner.kind == "loom"
    assert got.write_note == "send expected_revision: 1 when you write this document"
    (mark,) = got.stale_sections or []
    assert mark.section_path == ["Billing"] and mark.latest_commit == changed
    assert [p.change_kind for p in mark.parts] == ["body"]
    assert changed[:12] in mark.note and mark.line == 1  # the heading's line
    assert (await _get(repo, fresh, repo.ns, repo.trunk)).stale_sections == []


async def test_marks_are_served_under_the_postgres_authority(repo: _Repo) -> None:
    """Under the Postgres authority, whose heads decide which documents a read serves, a
    stale section's hit reads `changed` from the marks at its stored address and ranks
    below the equal fresh one, and `knowledge.get` serves the mark. Runs in the
    `integration-postgres` job; skipped where this process is of another authority."""
    from server.core import pg

    if not pg.enabled():
        pytest.skip("this process is not of the Postgres authority")
    async with stores():
        stale, fresh, changed = await _stale_and_fresh(repo)
        out = await _search(repo, repo.ns, repo.trunk)
        got = await _get(repo, stale, repo.ns, repo.trunk)
    uris = [h.source_uri for h in out.results]
    assert uris.index(fresh) < uris.index(stale), uris
    hit = _by_uri(out)[stale]
    assert (hit.code_state, hit.code_changed_since) == ("changed", changed)
    (mark,) = got.stale_sections or []
    assert (mark.section_path, mark.latest_commit) == (["Billing"], changed)


async def test_new_text_for_a_repositorys_document_is_refused_and_stores_nothing(
    repo: _Repo, ch_client: Any
) -> None:
    """AC 13: the repository's mirror writes the document; a writer's upsert of new text
    to it raises 423 `mirrored_from_repository` naming the file, and the stored row is
    the mirror's."""
    from server.code.domain.index.repo_documents import KIND_TAG
    from server.core.errors import DocumentLockedError
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert

    uri = f"repo-doc:{repo.rid}:docs/billing.md"
    tags = [KIND_TAG, f"repo:{repo.rid}"]
    with as_writer(repo.trunk):
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG, namespace=repo.trunk, source_uri=uri, content=STALE, tags=tags
            ),
            review_route="internal:repo-documents",
        )
        with pytest.raises(DocumentLockedError) as e:
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG, namespace=repo.trunk, source_uri=uri, content=FRESH, tags=tags
                )
            )
    assert (e.value.status_code, e.value.code) == (423, "LOCKED")
    assert e.value.extra["reason"] == "mirrored_from_repository"
    assert e.value.extra["repo_path"] == "docs/billing.md"
    stored = ch_client.query(
        "SELECT content FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String} AND superseded_at IS NULL",
        parameters={"org": ORG, "ns": repo.trunk, "uri": uri},
    ).result_rows
    assert stored == [(STALE,)]
