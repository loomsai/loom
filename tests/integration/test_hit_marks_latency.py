"""What serving marks adds to `knowledge.search` and `knowledge.get`, in process on the
real schema: twenty documents of a repository indexed here match the query, each tracking
a function of it, sixteen with an open code mark on the matching section. The marks read
(open marks and parse records, then tracking anchors, code reads and check states) adds
at most 20 ms to the search's p95, a get of a marked document stays within the get's p99
budget, both times the latency multiplier, and the tracking read (Q-A4) reads a few
granules of the anchors table, not the table. Fails when the read grows a round, a
statement per document or a scan."""

from __future__ import annotations

import contextlib
import itertools
import shutil
import statistics
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from tests.integration._indexed_repo import Repo, index_commit  # noqa: E402
from tests.integration._resources import unique_org  # noqa: E402

pytestmark = pytest.mark.asyncio

ORG = unique_org("kmarkslat")
DOCS, MARKED = 20, 16
WARM_UP, MEASURED = 4, 40  # MEASURED searches each way, interleaved
BOUND_MS = 20
QUERY = "how to bill a card in cents"
BILLING_PY = "def charge(card, amount):\n    return amount\n"
# Another org's anchors: a scan of the table reads every one, a read by the sort key a
# few granules (1,024 rows each) of the parts that hold them beside the page's own.
DECOYS = 32_768


@contextlib.contextmanager
def _as_writer(*namespaces: str) -> Iterator[None]:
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
) -> AsyncIterator[tuple[str, str]]:
    """acme/billing-<tag> registered at its trunk with `src/billing.py` indexed and the
    anchor worker on: (repository id, trunk code namespace)."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    if shutil.which("git") is None:
        pytest.skip("git is not installed")
    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    remote = f"https://github.com/acme/billing-{tag}.git"
    git = Repo(tmp_path / "billing")
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-billing-{tag}",
        repo=f"acme/billing-{tag}",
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
    head = git.commit({"src/billing.py": BILLING_PY})
    await index_commit(ORG, cfg.namespace, git, head, ["src/billing.py"])
    yield repo_tag(remote).removeprefix("repo:"), cfg.namespace
    set_registry_repos([], frozenset())


def _marked(ns: str, uri: str, section: Any, rid: str, trunk: str) -> Any:
    """An open code mark on `section` of `uri`: its anchor's body changed."""
    from server.core.datetimes import naive_utc_now_ms
    from server.knowledge.domain import marks

    change = marks.PartChange(
        key="p1",
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
        repo_id=rid,
        code_namespace=trunk,
    )
    out = marks.raise_parts(
        None,
        [change],
        namespace=ns,
        source_uri=uri,
        cause="code",
        section_key=section.key,
        section_path=tuple(section.path),
        section_sha256="h",
        at=naive_utc_now_ms(),
        mark_id=marks.episode_id(ORG, ns, uri, section.key, "code", marks.opened_by(change)),
    )
    assert out is not None
    return out


async def _documents(ns: str, rid: str, trunk: str) -> list[str]:
    """DOCS documents of the repository, one section each citing `charge` and matching
    QUERY; MARKED of them marked. Answers their addresses."""
    from server.knowledge.api.models_knowledge import KnowledgeUpsertInput
    from server.knowledge.app.writes import handle_knowledge_upsert
    from server.knowledge.domain.sections import DOCUMENT_KEY
    from server.knowledge.store import document_marks, document_parses
    from server.knowledge.store.document_marks import DocIdentity, DocRow

    uris = [f"doc://billing-{n:02d}.md" for n in range(DOCS)]
    for n, uri in enumerate(uris):
        text = (
            f"# Billing {n}\n\n<!-- loom:covers src/billing.py#charge -->\n\n"
            f"To bill a card, send the amount in cents to step {n}.\n"
        )
        await handle_knowledge_upsert(
            KnowledgeUpsertInput(
                org=ORG, namespace=ns, source_uri=uri, content=text, title=uri, tags=[f"repo:{rid}"]
            )
        )
    records = await document_parses.section_index(ORG, [(ns, u) for u in uris])
    identity = DocRow(ORG, DocIdentity("writer", "-", "-"), "human:it", {}, 1)
    rows = []
    for uri in uris[:MARKED]:
        (section,) = [s for s in records[(ns, uri)]["sections"] if s.key != DOCUMENT_KEY]
        rows.append(document_marks.open_row(_marked(ns, uri, section, rid, trunk), identity))
    await document_marks.insert(document_marks.OPEN, rows)
    return uris


def _decoys(ch_client: Any) -> None:
    """DECOYS tracking anchors of another org in the anchors table."""
    ch_client.command(
        "INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name,"
        " namespace, source_uri, anchor_key, section_key, channel, kind, declared, state,"
        " tracks, version)"
        " SELECT {org:String}, 'decoy', concat('src/f', toString(number), '.py'), 'f',"
        " 'docs', concat('doc://d', toString(number)), 'a', 's', 'inline', 'symbol', 'f',"
        " 'fresh', 1, 1 FROM numbers({n:UInt32})",
        parameters={"org": unique_org("kmarkslat-decoy"), "n": DECOYS},
    )


async def _tracking_read_rows(ch_client: Any, ns: str, uris: list[str], trunk: str) -> int:
    """The rows the tracking read (Q-A4) of the page reads, from the query log, after
    checking it finds every document's tracking section."""
    from server.core.ch import query_tag
    from server.knowledge.store import document_anchors

    tag = f"it.kmarkslat.{uuid.uuid4().hex[:8]}"
    with query_tag(tag):
        found = await document_anchors.tracking_of(ORG, [trunk], [(ns, u) for u in uris])
    assert sorted(found) == sorted((ns, u) for u in uris)
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    (rows,) = ch_client.query(
        "SELECT sum(read_rows) FROM system.query_log WHERE type = 'QueryFinish'"
        " AND startsWith(log_comment, {tag:String})",
        parameters={"tag": tag},
    ).result_rows[0]
    return int(rows)


async def _interleaved(
    monkeypatch: pytest.MonkeyPatch,
    read: tuple[object, str, object],
    call: Callable[[], Awaitable[Any]],
    check: Callable[[Any], None],
) -> dict[bool, list[float]]:
    """Milliseconds of MEASURED calls with the marks read (True) and of as many with its
    replacement, which reads nothing (False), interleaved after WARM_UP of each. `read` is
    the read's module, attribute and replacement; `check` judges each answer the real
    read served."""
    module, name, unread = read
    wired = getattr(module, name)
    timed: dict[bool, list[float]] = {True: [], False: []}
    try:
        for n in range(2 * (WARM_UP + MEASURED)):
            real = n % 2 == 0
            monkeypatch.setattr(module, name, wired if real else unread)
            started = time.perf_counter()
            out = await call()
            took = (time.perf_counter() - started) * 1000
            if real:
                check(out)
            if n >= 2 * WARM_UP:
                timed[real].append(took)
    finally:
        monkeypatch.setattr(module, name, wired)
    return timed


async def test_marks_add_at_most_20_ms_to_the_search_p95(
    repo: tuple[str, str], ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import hit_marks
    from server.knowledge.app.knowledge_search import handle_knowledge_search
    from server.settings import settings

    rid, trunk = repo
    ns = f"kml-{uuid.uuid4().hex[:8]}"
    _decoys(ch_client)
    with _as_writer(ns, trunk):
        uris = await _documents(ns, rid, trunk)
        read_rows = await _tracking_read_rows(ch_client, ns, uris, trunk)
    print(f"tracking read: {read_rows} rows")
    assert read_rows < DECOYS, read_rows

    async def unread(org: str, hits: Any, *, op: str) -> hit_marks.ServedPage:
        return hit_marks.ServedPage({}, {})

    def all_marked(out: Any) -> None:
        assert sum(bool(h.stale_anchors) for h in out.results) == MARKED

    asked = KnowledgeSearchInput(
        org=ORG, namespace=ns, query=QUERY, top_k=DOCS, namespace_scope="this"
    )
    with _as_writer(ns, trunk):
        timed = await _interleaved(
            monkeypatch,
            (hit_marks, "read", unread),
            lambda: handle_knowledge_search(asked),
            all_marked,
        )
    with_marks, without = (statistics.quantiles(timed[k], n=20)[18] for k in (True, False))
    print(f"knowledge.search p95 with marks {with_marks:.1f} ms, without {without:.1f} ms")
    assert with_marks - without <= BOUND_MS * settings.latency_budget_multiplier, timed


async def test_a_get_of_a_marked_document_holds_the_get_p99_budget(
    repo: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.knowledge.api.models_knowledge import KnowledgeGetInput
    from server.knowledge.app import marks_read
    from server.knowledge.app.document_reads import handle_knowledge_get
    from server.settings import settings
    from server.settings.catalog import OP_BUDGETS_P99_MS

    rid, trunk = repo
    ns = f"kml-{uuid.uuid4().hex[:8]}"
    with _as_writer(ns, trunk):
        marked = itertools.cycle((await _documents(ns, rid, trunk))[:MARKED])

    async def unread(org: str, docs: Any, *, tracking: bool) -> marks_read.PageMarks:
        nothing = {k: marks_read.DocumentMarks(k, None, (), ()) for k in docs}
        return marks_read.PageMarks(org, nothing, {}, {}, {})

    def has_marks(out: Any) -> None:
        assert out.stale_sections, out

    def get() -> Awaitable[Any]:
        return handle_knowledge_get(
            KnowledgeGetInput(org=ORG, namespace=ns, source_uri=next(marked))
        )

    with _as_writer(ns, trunk):
        timed = await _interleaved(monkeypatch, (marks_read, "marks_for", unread), get, has_marks)
    with_marks, without = (
        statistics.quantiles(timed[k], n=100, method="inclusive")[98] for k in (True, False)
    )
    print(f"knowledge.get p99 with marks {with_marks:.1f} ms, without {without:.1f} ms")
    budget = OP_BUDGETS_P99_MS["knowledge.get"] * settings.latency_budget_multiplier
    assert with_marks <= budget, timed
