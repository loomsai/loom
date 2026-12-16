"""`knowledge.covering` in process, on a repository indexed here: a glob covers the files
under its prefix only; symbol, file and glob anchors come back in that order; a name
defined in two files returns the sections of each; a namespace the caller cannot read is
neither returned nor counted, and naming it is refused; a caller who cannot read the
repository is answered as for an unknown one, by path and by symbol; a collection the
caller did not take up is out of the hook until a visit takes it up; a lookup calls no
model; a document deleted at the Postgres head covers nothing; and an agent's draft
covers nothing until a person publishes it."""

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

ORG = unique_org("kcover")
MEMBER = "it@example.com"
INVOICE = "src/billing/invoice.py"
LOGIN = "src/auth/login.py"
INVOICE_PY = (
    "class Invoice:\n    def total(self):\n        return 0\n\n\n"
    "def render(invoice):\n    return str(invoice)\n"
)
LOGIN_PY = "def login(user):\n    return user\n\n\ndef render(page):\n    return page\n"
SYMBOL_DOC = (
    f"# Totals\n\n<!-- loom:covers {INVOICE}#Invoice.total -->\n\n"
    "The invoice total sums its lines.\n"
)
FILE_DOC = f"---\npaths: [{INVOICE}]\n---\n# Invoices\n\nAn invoice holds its lines.\n"
GLOB_DOC = "---\npaths: ['src/billing/**']\n---\n# Billing\n\nWhat the billing code does.\n"


@contextlib.contextmanager
def acting(
    *namespaces: str, subject: str = MEMBER, admin: bool = False, agent: bool = False
) -> Iterator[None]:
    """In-process calls in this block act as `subject`'s writer token on `namespaces`, a
    service account's with `agent`."""
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    roles = (Role.WRITER, Role.ADMIN) if admin else (Role.WRITER,)
    set_current_auth(
        AuthInfo(
            subject=subject,
            org=ORG,
            namespaces=namespaces,
            roles=roles,
            is_service_account=agent,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


@dataclasses.dataclass
class _Repo:
    trunk: str  # the repository's code namespace
    rid: str  # its 10-hex id
    ns: str  # the session's documents namespace
    tag: str

    async def write(self, namespace: str, uri: str, text: str) -> None:
        """A document of `namespace`, tagged with the repository, by a writer who reads it."""
        from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
        from server.knowledge.app.writes import handle_knowledge_upsert

        with acting(namespace, self.trunk, subject="author@example.com"):
            await handle_knowledge_upsert(
                KnowledgeUpsertInput(
                    org=ORG,
                    namespace=namespace,
                    source_uri=uri,
                    content=text,
                    tags=[f"repo:{self.rid}"],
                )
            )

    async def covering(self, *readable: str, **body: Any) -> Any:
        """The member's `knowledge.covering` of the session namespace, reading `readable`
        beside it (the trunk unless `readable` is given)."""
        from server.knowledge.api.models_covering import KnowledgeCoveringInput
        from server.knowledge.app.covering import handle_knowledge_covering

        body.setdefault("repo", self.rid)
        with acting(*(readable or (self.ns, self.trunk))):
            return await handle_knowledge_covering(
                KnowledgeCoveringInput(org=ORG, namespace=self.ns, **body)
            )


@pytest.fixture
async def repo(
    ch_client: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[_Repo]:
    """acme/ledger-<tag> registered at its trunk, with `src/billing/invoice.py` and
    `src/auth/login.py` indexed and the anchor worker on."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    tag = uuid.uuid4().hex[:6]
    remote = f"https://github.com/acme/ledger-{tag}.git"
    git = Repo(tmp_path / "ledger")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-ledger-{tag}",
        repo=f"acme/ledger-{tag}",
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
    files = {INVOICE: INVOICE_PY, LOGIN: LOGIN_PY}
    head = git.commit(files)
    # `stores` also closes the Postgres pool an in-process write opens on this loop
    async with stores():
        await index_commit(ORG, cfg.namespace, git, head, list(files))
        yield _Repo(cfg.namespace, repo_tag(remote).removeprefix("repo:"), f"kc-{tag}", tag)
    set_registry_repos([], frozenset())


def _uris(out: Any) -> list[str]:
    return [r.source_uri for r in out.rows]


async def test_a_glob_covers_files_under_its_prefix_only(repo: _Repo) -> None:
    """AC 21: `paths: src/billing/**` covers `src/billing/invoice.py`, not
    `src/auth/login.py`."""
    uri = f"doc://billing-{repo.tag}.md"
    await repo.write(repo.ns, uri, GLOB_DOC)
    out = await repo.covering(path=INVOICE)
    (row,) = out.rows
    assert (row.source_uri, row.rank_class, row.anchor.kind) == (uri, "glob", "glob")
    assert (row.anchor.declared, row.anchor.path, row.anchor.tracks) == (
        "src/billing/**",
        "src/billing/",
        False,
    )
    assert (row.in_hook, row.not_in_hook) == (True, "")
    assert (out.repo, out.code_namespace, out.total) == (repo.rid, repo.trunk, 1)
    missed = await repo.covering(path=LOGIN)
    assert (missed.rows, missed.total) == ([], 0)


async def test_symbol_file_and_glob_anchors_come_back_in_that_order(repo: _Repo) -> None:
    """AC 22: for the file, the section citing its symbol, then the one naming the file,
    then the glob's; the symbol lookup returns the symbol's section first."""
    symbol, file, glob = (f"doc://{n}-{repo.tag}.md" for n in ("totals", "invoices", "billing"))
    await repo.write(repo.ns, glob, GLOB_DOC)
    await repo.write(repo.ns, file, FILE_DOC)
    await repo.write(repo.ns, symbol, SYMBOL_DOC)
    out = await repo.covering(path=INVOICE)
    assert _uris(out) == [symbol, file, glob]
    assert [r.rank_class for r in out.rows] == ["symbol", "file", "glob"]
    first = out.rows[0]
    assert (first.anchor.declared, first.anchor.name, first.anchor.tracks) == (
        f"{INVOICE}#Invoice.total",
        "Invoice.total",
        True,
    )
    assert (first.anchor.start_line, first.anchor.end_line) == (2, 3)
    assert (first.section, first.section_path) == ("Totals", ["Totals"])
    assert first.location == f"[{symbol}] › Totals"  # the document has no title
    by_symbol = await repo.covering(symbol="Invoice.total")
    assert _uris(by_symbol)[0] == symbol and set(_uris(by_symbol)) == {symbol, file, glob}
    assert by_symbol.total == 3
    limited = await repo.covering(path=INVOICE, limit=1)
    assert (_uris(limited), limited.total) == ([symbol], 3)


async def test_several_definitions_return_the_rows_of_each(repo: _Repo) -> None:
    """FR-19: a bare name defined in two files returns the sections citing each, and
    `path#Name` keeps those of that file."""
    billing, auth = f"doc://render-billing-{repo.tag}.md", f"doc://render-auth-{repo.tag}.md"
    await repo.write(
        repo.ns, billing, f"# Render\n\n<!-- loom:covers {INVOICE}#render -->\n\nPrints it.\n"
    )
    await repo.write(
        repo.ns, auth, f"# Render\n\n<!-- loom:covers {LOGIN}#render -->\n\nShows the page.\n"
    )
    out = await repo.covering(symbol="render")
    assert sorted(_uris(out)) == sorted([billing, auth]) and out.total == 2
    assert {r.anchor.path for r in out.rows} == {INVOICE, LOGIN}
    one = await repo.covering(symbol=f"{LOGIN}#render")
    assert (_uris(one), one.total) == ([auth], 1)


async def test_an_unreadable_namespace_is_neither_returned_nor_counted(repo: _Repo) -> None:
    """AC 23, FR-20: a section of a namespace the caller cannot read reaches neither the
    rows nor `total`, by path or by symbol, and naming that namespace is refused."""
    from server.core.errors import AuthInsufficientError

    hidden_ns = f"kc-hidden-{repo.tag}"
    mine, hidden = f"doc://mine-{repo.tag}.md", f"doc://hidden-{repo.tag}.md"
    await repo.write(repo.ns, mine, SYMBOL_DOC)
    await repo.write(hidden_ns, hidden, SYMBOL_DOC)
    for body in ({"path": INVOICE}, {"symbol": "Invoice.total"}):
        out = await repo.covering(**body)
        assert (_uris(out), out.total) == ([mine], 1), body
        assert hidden_ns not in out.model_dump_json()
        # A reader of both sees both: the hidden row exists and is anchored.
        both = await repo.covering(repo.ns, hidden_ns, repo.trunk, namespaces=[hidden_ns], **body)
        assert sorted(_uris(both)) == sorted([mine, hidden]) and both.total == 2
        with pytest.raises(AuthInsufficientError):
            await repo.covering(namespaces=[hidden_ns], **body)


async def test_a_caller_who_cannot_read_the_repository_is_answered_as_for_an_unknown_one(
    repo: _Repo,
) -> None:
    """FR-20: without a grant on the repository's code namespace, the answer by path and
    by symbol is the one an unknown repository gets: no rows, no count, no code
    namespace, `unknown`; the section the session's namespace holds is not named."""
    uri = f"doc://totals-{repo.tag}.md"
    await repo.write(repo.ns, uri, SYMBOL_DOC)
    unknown_ref = f"acme/none-{repo.tag}"
    for body in ({"path": INVOICE}, {"symbol": "Invoice.total"}):
        out = await repo.covering(repo.ns, **body)
        unknown = await repo.covering(repo.ns, repo.trunk, **{**body, "repo": unknown_ref})
        assert (out.rows, out.total, out.code_namespace) == ([], 0, "")
        assert (out.checked.state, out.checked.reason) == ("not_checked", "unknown")
        # Each echoes the reference as sent, and nothing else tells them apart.
        echo = {"repo": True, "checked": {"repo", "note"}}
        assert out.model_dump(exclude=echo) == unknown.model_dump(exclude=echo)
        assert out.checked.note.replace(repo.rid, unknown_ref) == unknown.checked.note
        assert (out.repo, out.checked.repo) == (repo.rid, repo.rid)
        assert (unknown.repo, unknown.checked.repo) == (unknown_ref, unknown_ref)
        for secret in (uri, repo.trunk, "Totals"):
            assert secret not in out.model_dump_json()


async def test_a_collection_not_taken_up_is_out_of_the_hook_until_taken_up(
    repo: _Repo,
) -> None:
    """AC 23: a collection shared with the caller and named in `namespaces` answers its
    section with `in_hook: false, not_taken_up`, and the default scope leaves it out;
    after the caller's `namespace.mark_seen` the default scope reads it, in the hook."""
    from server.identity.api.models import NamespaceMarkSeenInput
    from server.identity.api.models_collections import CollectionCreateInput
    from server.identity.api.models_grants import GrantsCreateInput
    from server.identity.app.collections import handle_collection_create
    from server.identity.app.grants import handle_grants_create
    from server.identity.app.namespace_membership import handle_namespace_mark_seen

    col = f"col-cover-{repo.tag}"
    uri = f"doc://team-totals-{repo.tag}.md"
    with acting(col, repo.trunk, subject="author@example.com", admin=True):
        await handle_collection_create(CollectionCreateInput(org=ORG, namespace=col))
        await handle_grants_create(
            GrantsCreateInput(org=ORG, namespace=col, subject=MEMBER, role="viewer")
        )
    await repo.write(col, uri, SYMBOL_DOC)

    named = await repo.covering(path=INVOICE, namespaces=[col])
    (row,) = named.rows
    assert (row.namespace, row.source_uri) == (col, uri)
    assert (row.in_hook, row.not_in_hook) == (False, "not_taken_up")
    assert (await repo.covering(path=INVOICE)).rows == []

    with acting(repo.ns, repo.trunk):
        await handle_namespace_mark_seen(
            NamespaceMarkSeenInput(org=ORG, namespace=col, subject=MEMBER)
        )
    (taken,) = (await repo.covering(path=INVOICE)).rows
    assert (taken.namespace, taken.in_hook, taken.not_in_hook) == (col, True, "")


async def test_a_lookup_calls_no_model(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    """FR-78: a lookup by path and by symbol of a section anchored on the file reads it
    with no model and no embedder: the check every model call passes first refuses."""
    from server.llm import customer

    uri = f"doc://no-model-{repo.tag}.md"
    await repo.write(repo.ns, uri, SYMBOL_DOC)

    async def refuse() -> None:
        raise AssertionError("knowledge.covering asked for a model call")

    monkeypatch.setattr(customer, "require", refuse)
    for body in ({"path": INVOICE}, {"symbol": "Invoice.total"}):
        assert _uris(await repo.covering(**body)) == [uri], body


async def test_postgres_deleted_head_is_not_covered(repo: _Repo) -> None:
    """FR-20: under the Postgres authority, a document whose head is deleted covers
    nothing while its ClickHouse row still reads live."""
    from server.core import pg

    if not pg.enabled():
        pytest.skip("the storage authority is not Postgres")
    uri = f"doc://deleted-{repo.tag}.md"
    await repo.write(repo.ns, uri, SYMBOL_DOC)
    assert _uris(await repo.covering(path=INVOICE)) == [uri]
    await pg.execute(
        "UPDATE loom.knowledge_heads SET deleted = true"
        " WHERE org = $1 AND namespace = $2 AND source_uri = $3",
        ORG,
        repo.ns,
        uri,
    )
    out = await repo.covering(path=INVOICE)
    assert (out.rows, out.total) == ([], 0)


async def test_an_agents_draft_covers_nothing_until_a_person_publishes_it(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    """FR-54: under Agent drafts an agent's edit that names another file and adds text is
    held as a draft; the covering read serves the live revision's sections, never the
    draft's anchors or text, until a person publishes the draft."""
    from server.knowledge.api.models_drafts import KnowledgeDraftDecideInput
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app import document_rules
    from server.knowledge.app.drafts import handle_knowledge_draft_decide
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.observability import invocation
    from server.settings import settings

    async def fleet_at(_ch: Any, _migration: int) -> bool:
        return True

    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: True)
    monkeypatch.setattr(document_rules, "fleet_at", fleet_at)
    uri, canary = f"doc://held-{repo.tag}.md", f"zq{uuid.uuid4().hex[:12]}"
    await repo.write(repo.ns, uri, FILE_DOC)
    with acting(repo.ns, repo.trunk), invocation.http_call({}, "namespace.register"):
        change = await document_rules.rules_change(
            ORG,
            document_repo=None,
            document_auto_anchors=None,
            protected_prefixes=None,
            document_review="agent_drafts",
        )
        assert change is not None
        await document_rules.set_namespace_rules(
            ORG, repo.ns, change, actor=f"human:{MEMBER}", channel="http"
        )
    edit = FILE_DOC.replace(f"paths: [{INVOICE}]", f"paths: [{INVOICE}, {LOGIN}]")
    with acting(repo.ns, repo.trunk, subject="ci-bot", agent=True):
        held = await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG,
                namespace=repo.ns,
                source_uri=uri,
                content=f"{edit}\nThe {canary} total rounds down.\n",
                tags=[f"repo:{repo.rid}"],
            )
        )
    assert held.outcome == "draft", held.note
    assert (await repo.covering(path=LOGIN)).rows == []
    out = await repo.covering(path=INVOICE)
    assert _uris(out) == [uri] and canary not in out.model_dump_json()
    with acting(repo.ns, repo.trunk), invocation.http_call({}, "knowledge.draft_decide"):
        published = await handle_knowledge_draft_decide(
            KnowledgeDraftDecideInput(
                org=ORG,
                namespace=repo.ns,
                source_uri=uri,
                draft_id=held.draft_id,
                decision="publish",
                approved_sha256=held.content_sha256,
            )
        )
    assert published.outcome == "published"
    assert _uris(await repo.covering(path=LOGIN)) == [uri]
