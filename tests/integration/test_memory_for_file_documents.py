"""memory.for_file with `include_documents`, in process on a repository indexed here and
followed by the anchor pass: the covering sections ride the memory block within the
budget, the marked one with its note and the next one's text in its place; a rules file
the client loads and a glob with no literal directory stay out of the hook; the anchored
symbols reach a reader of the repository only; a read of a marked repository document
answers its marks; and a section of a namespace the caller cannot read is neither shown
nor counted."""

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

from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("kfile")
MEMBER = "member@example.com"
PATH = "src/auth/token.py"
TOKEN_PY = (
    "def validate_token(token):\n    return token\n\n\ndef refresh(token):\n    return token\n"
)
# validate_token's body changed
CHANGED_PY = TOKEN_PY.replace("return token\n\n\n", "return token.strip()\n\n\n")
SECTION = (
    f"# Token validation\n\n<!-- loom:covers {PATH}#validate_token -->\n\n"
    "A token is checked before any call.\n"
)
FILE_SECTION = f"# Auth\n\n<!-- loom:covers {PATH} -->\n\nThe auth code checks every token.\n"
DOCUMENT_KEYS = {
    "documents",
    "documents_header",
    "documents_rendered",
    "documents_more",
    "documents_tokens_estimate",
    "document_marks",
    "document_marks_header",
    "document_marks_more",
    "anchored_symbols",
    "anchored_more",
    "repository_documents",
}


@contextlib.contextmanager
def acting(*namespaces: str, subject: str = MEMBER) -> Iterator[None]:
    """In-process calls in this block act as `subject`'s writer token on `namespaces`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject=subject,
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


@dataclasses.dataclass
class _Repo:
    git: Repo
    trunk: str
    rid: str
    ns: str  # the session's documents and memory namespace
    tag: str
    head: str = ""

    async def commit(self, files: dict[str, str]) -> str:
        self.head = self.git.commit(files)
        await index_commit(ORG, self.trunk, self.git, self.head, list(files))
        return self.head

    async def write(self, namespace: str, uri: str, text: str, **fields: Any) -> None:
        """A document of `namespace` by a writer who reads it and the repository; a
        repository's own document when `namespace` is the trunk."""
        from server.code.domain.index.repo_documents import KIND_TAG
        from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
        from server.knowledge.app.writes import handle_knowledge_upsert

        own = namespace == self.trunk
        tags = [KIND_TAG, f"repo:{self.rid}"] if own else [f"repo:{self.rid}"]
        route = {"review_route": "internal:repo-documents"} if own else {}
        with acting(namespace, self.trunk, subject="author@example.com"):
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG, namespace=namespace, source_uri=uri, content=text, tags=tags, **fields
                ),
                **route,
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

    async def for_file(self, *readable: str, path: str = PATH, **body: Any) -> Any:
        """The member's memory.for_file with documents, reading `readable` (the session
        namespace and the trunk unless given)."""
        from server.memory.api.models_for_file import MemoryForFileInput
        from server.memory.app.for_file import handle_memory_for_file

        body.setdefault("tags", [f"repo:{self.rid}"])
        with acting(*(readable or (self.ns, self.trunk))):
            return await handle_memory_for_file(
                MemoryForFileInput(
                    org=ORG, namespace=self.ns, path=path, include_documents=True, **body
                )
            )


@pytest.fixture
async def repo(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Repo]:
    """acme/gate-<tag> registered at its trunk with `src/auth/token.py` indexed and the
    anchor worker on."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.memory.app import for_file
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    remote = f"https://github.com/acme/gate-{tag}.git"
    git = Repo(tmp_path / "gate")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-gate-{tag}",
        repo=f"acme/gate-{tag}",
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
    # the documents read is not cut by its wall-clock bound: these tests assert what it
    # serves, and tests/unit/test_memory_for_file_documents.py covers the bound
    monkeypatch.setattr(for_file, "_DOCUMENTS_SECONDS", 30.0)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    env = _Repo(git, cfg.namespace, repo_tag(remote).removeprefix("repo:"), f"kf-{tag}", tag)
    await env.commit({PATH: TOKEN_PY})
    yield env
    set_registry_repos([], frozenset())


async def _remember(env: _Repo) -> None:
    """A memory of the session namespace about the file, tagged with the repository."""
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    with acting(env.ns):
        await handle_memory_set(
            MemorySetInput(
                org=ORG,
                namespace=env.ns,
                agent="claude-code",
                memory_key="token-expiry",
                value="Tokens expire after an hour.",
                tags=[f"repo:{env.rid}"],
                files=[PATH],
            )
        )


async def test_the_covering_section_rides_the_memory_block_within_300_tokens(
    repo: _Repo,
) -> None:
    """AC 24: `rendered` holds the memory part, then the documents part within the
    300-token default; the nearest section, marked, prints its note and where to read it
    and no text, and the next section prints its text, labelled as shown in its place."""
    marked, file = f"doc://token-{repo.tag}.md", f"doc://auth-{repo.tag}.md"
    await repo.write(repo.ns, marked, SECTION, title="Token spec")
    await repo.write(repo.ns, file, FILE_SECTION, title="Auth spec")
    await _remember(repo)
    await repo.commit({PATH: CHANGED_PY})
    await repo.follow()
    out = await repo.for_file()
    assert out.total == 1 and out.rendered.startswith("Loom: 1 memory")
    assert out.rendered.endswith(f"\n\n{out.documents_rendered}")
    assert 0 < out.documents_tokens_estimate <= 300
    first, second = out.documents
    assert (first.source_uri, first.text, first.rank_class) == (marked, "", "symbol")
    assert first.mark is not None and first.note.startswith("    (code_state=changed)")
    assert first.pointer.startswith("    Read it: loom_op knowledge.outline {")
    assert (second.source_uri, second.rank_class, second.note) == (file, "file", "")
    assert "The auth code checks every token." in second.text
    assert second.substituted == (
        f"    (nearer sections are possibly stale; showing {second.location})"
    )
    lines = out.documents_rendered.splitlines()
    assert lines[:3] == [f"Docs covering {PATH} (Loom):", first.line, first.pointer]


async def test_rules_file_and_star_star_glob_are_left_out_of_the_hook(repo: _Repo) -> None:
    """AC 26: a rules file of the repository that its client loads by itself and a glob
    with no literal directory are absent from `documents`, and present in
    `knowledge.covering` with their reasons."""
    from server.knowledge.api.models_covering import KnowledgeCoveringInput
    from server.knowledge.app.covering import handle_knowledge_covering

    rules = f"repo-doc:{repo.rid}:.claude/rules/auth.md"
    star, near = f"doc://everything-{repo.tag}.md", f"doc://token-{repo.tag}.md"
    await repo.write(repo.trunk, rules, f"---\npaths: [{PATH}]\n---\n# Auth rules\n\nCheck it.\n")
    await repo.write(repo.ns, star, "---\npaths: ['**']\n---\n# Everything\n\nAll code.\n")
    await repo.write(repo.ns, near, SECTION)
    with acting(repo.ns, repo.trunk):
        covering = await handle_knowledge_covering(
            KnowledgeCoveringInput(org=ORG, namespace=repo.ns, repo=repo.rid, path=PATH)
        )
    reasons = {r.source_uri: r.not_in_hook for r in covering.rows}
    assert reasons == {rules: "host_loaded", star: "glob_without_prefix", near: ""}
    out = await repo.for_file()
    assert [r.source_uri for r in out.documents] == [near]
    assert out.documents_more == ""


async def test_anchored_symbols_reach_repository_readers_only(repo: _Repo) -> None:
    """AC 58: a reader of the repository gets the symbol a section describes, with its
    indexed lines and its edit line; a reader of the namespace alone gets no documents
    field, as for a repository nobody registered."""
    uri = f"doc://token-{repo.tag}.md"
    await repo.write(repo.ns, uri, SECTION, title="Token spec")
    out = await repo.for_file()
    (symbol,) = out.anchored_symbols
    assert (symbol.symbol, symbol.start_line, symbol.end_line) == ("validate_token", 1, 2)
    assert (len(symbol.blob_sha), symbol.indexed_commit) == (40, repo.head)
    (section,) = symbol.sections
    assert section.edit_line == (
        f"[{uri}] Token spec › Token validation describes validate_token in this file; when "
        "your change reaches trunk the section will be marked possibly stale: update it then "
        "with knowledge.upsert."
    )
    unread = await repo.for_file(repo.ns)
    unknown = await repo.for_file(repo.ns, tags=["repo:ffffffffff"])
    assert not DOCUMENT_KEYS & set(unread.model_dump(mode="json"))
    assert not DOCUMENT_KEYS & set(unknown.model_dump(mode="json"))
    assert uri not in unread.model_dump_json() and "validate_token" not in unread.rendered


async def test_marks_of_the_markdown_file_read(repo: _Repo) -> None:
    """FR-23: a read of a repository's marked Markdown file answers its open marks, with
    the commit that marked each and the branch sentence."""
    from server.knowledge.domain.mark_notes import BRANCH_FIX_ONCE

    doc = f"repo-doc:{repo.rid}:docs/specs/auth.md"
    await repo.write(repo.trunk, doc, SECTION)
    changed = await repo.commit({PATH: CHANGED_PY})
    await repo.follow()
    out = await repo.for_file(path="docs/specs/auth.md")
    (row,) = out.document_marks
    assert (row.section_path, row.mark.latest_commit) == (["Token validation"], changed)
    assert row.checkout.marking_commit == changed and row.checkout.gone_names == []
    assert out.document_marks_header == "Marked sections in docs/specs/auth.md (Loom):"
    assert out.documents_rendered.splitlines() == [
        out.document_marks_header,
        row.line,
        BRANCH_FIX_ONCE,
    ]
    assert row.line.startswith("  - docs/specs/auth.md › Token validation: (code_state=changed)")
    assert out.documents == []


async def test_a_section_the_caller_cannot_read_is_neither_shown_nor_counted(
    repo: _Repo,
) -> None:
    """AC 58: a section of a namespace the member cannot read reaches neither the rows,
    nor the line that counts the others, nor any field."""
    hidden_ns = f"kf-hidden-{repo.tag}"
    mine, hidden = f"doc://mine-{repo.tag}.md", f"doc://hidden-{repo.tag}.md"
    await repo.write(repo.ns, mine, SECTION)
    await repo.write(hidden_ns, hidden, SECTION)
    out = await repo.for_file()
    assert [r.source_uri for r in out.documents] == [mine] and out.documents_more == ""
    dumped = out.model_dump_json()
    assert hidden_ns not in dumped and hidden not in dumped
