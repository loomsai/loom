"""`knowledge.covering` at the size its budget names: 50,000 live documents and 200,000
anchors in one namespace of one repository, written straight into ClickHouse. Over 200
lookups of random files, the handler's p95 is at most 100 ms (times the deployment's
latency multiplier), and the anchor read (Q-A1, `covering_candidates`) reads fewer than
200,000 rows each: its point ranges, never the repository's rows.

Run it alone for figures: it measures latencies, so a neighbour on the same machine moves
them. It prints what it measured.

  pytest tests/integration/test_covering_scale.py -s
"""

from __future__ import annotations

import asyncio
import contextlib
import random
import statistics
import time
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest

from server.core.ch import query_tag
from tests.integration._resources import unique_org

pytestmark = [pytest.mark.usefixtures("ch_target_required"), pytest.mark.slow]

ORG = unique_org("cover-scale")
DOCUMENTS = 50_000
ANCHORS = 4 * DOCUMENTS
MODULES = 10_000  # files src/pkg<m % 100>/mod<m>.py
LOOKUPS = 200
P95_MS = 100.0
READ_ROWS_MAX = 200_000


def _module(m: str) -> str:
    """The file of module number `m` (an SQL expression)."""
    return f"concat('src/pkg', toString(({m}) % 100), '/mod', toString({m}), '.py')"


# Each document d holds four anchors: a symbol in module d, a file anchor on another
# module, a `src/pkg<n>/**` glob for one document in ten (a file anchor for the others),
# and a second symbol. A file then has about 20 symbol and file anchors, and each
# package 50 globs.
_ANCHORS = f"""
INSERT INTO loom.document_anchors (org, code_namespace, path, qualified_name, namespace,
    source_uri, anchor_key, section_key, section_path, channel, kind, declared, repo_id,
    tracks, state, glob_class, glob_rank, version)
SELECT {{org:String}}, {{cns:String}},
    multiIf(a = 0, {_module("d % 10000")},
            a = 1, {_module("(d * 7 + 3) % 10000")},
            a = 2 AND d % 10 = 0, concat('src/pkg', toString(intDiv(d, 10) % 100), '/'),
            a = 2, {_module("(d * 3 + 1) % 10000")},
            {_module("(d * 11 + 5) % 10000")}) AS path,
    multiIf(a IN (0, 3), concat('src.pkg.mod::f', toString(d), '_', toString(a)),
            a = 2 AND d % 10 = 0, '#subtree:', '') AS qualified_name,
    {{ns:String}}, concat('doc://scale/', toString(d), '.md'), concat('a', toString(a)),
    'Usage', ['Usage'], 'inline',
    multiIf(a IN (0, 3), 'symbol', a = 2 AND d % 10 = 0, 'glob', 'file'),
    if(a = 2 AND d % 10 = 0, concat(path, '**'), concat(path, '#', qualified_name)),
    {{rid:String}}, a IN (0, 3), 'fresh',
    if(a = 2 AND d % 10 = 0, 'subtree', ''), if(a = 2 AND d % 10 = 0, 2, 0), 1
FROM (SELECT number % {DOCUMENTS} AS d, intDiv(number, {DOCUMENTS}) AS a
      FROM numbers({ANCHORS}))
"""
_DOCUMENTS = f"""
INSERT INTO loom.documents (org, namespace, source_uri, title, content, tags, version)
SELECT {{org:String}}, {{ns:String}}, concat('doc://scale/', toString(number), '.md'),
    concat('Module guide ', toString(number)), '', [concat('repo:', {{rid:String}})], 1
FROM numbers({DOCUMENTS})
"""


@contextlib.contextmanager
def _reader(*namespaces: str) -> Iterator[None]:
    from server.auth.context import current_auth, set_current_auth
    from server.auth.jwt import AuthInfo
    from server.operations.base import Role

    before = current_auth()
    set_current_auth(
        AuthInfo(
            subject="scale@example.com",
            org=ORG,
            namespaces=namespaces,
            roles=(Role.VIEWER,),
            is_service_account=False,
        )
    )
    try:
        yield
    finally:
        set_current_auth(before)


@pytest.fixture
async def seeded(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[dict]:
    """A registered repository whose trunk holds `ANCHORS` anchors of `DOCUMENTS` live
    documents in one namespace."""
    from server.code.app.index import repo_registry
    from server.code.domain.index.remote import repo_tag
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    tag = uuid.uuid4().hex[:6]
    remote = f"https://github.com/acme/scale-{tag}.git"
    cfg = RepoConfig(
        org=ORG,
        namespace=f"code-scale-{tag}",
        repo=f"acme/scale-{tag}",
        git_dir="",
        git_remote=remote,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([cfg], frozenset())
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", True)

    async def no_refresh(**kw: Any) -> list[Any]:
        return []

    monkeypatch.setattr(repo_registry, "refresh_db_repos", no_refresh)
    monkeypatch.setattr(repo_registry, "registry_read", lambda: True)
    rid = repo_tag(remote).removeprefix("repo:")
    params = {"org": ORG, "cns": cfg.namespace, "ns": f"ks-{tag}", "rid": rid}
    ch_client.command(_ANCHORS, parameters=params)
    ch_client.command(_DOCUMENTS, parameters=params)
    yield params
    set_registry_repos([], frozenset())


async def _lookup(env: dict, path: str) -> Any:
    from server.knowledge.api.models_covering import KnowledgeCoveringInput
    from server.knowledge.app.covering import handle_knowledge_covering

    with _reader(env["ns"], env["cns"]):
        return await handle_knowledge_covering(
            KnowledgeCoveringInput(org=ORG, namespace=env["ns"], repo=env["rid"], path=path)
        )


async def _anchor_read_rows(tags: list[str]) -> dict[str, int]:
    """The rows Q-A1 read in each tagged lookup, from `system.query_log`."""
    from server.core.ch import get_client

    ch = get_client()
    for _ in range(50):
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        rows = await ch.query_all(
            "SELECT log_comment, read_rows FROM system.query_log"
            " WHERE type = 'QueryFinish' AND event_date >= yesterday()"
            " AND arrayExists(t -> log_comment = t OR startsWith(log_comment, concat(t, ' ')),"
            " {tags:Array(String)})"
            " AND query LIKE '%FROM loom.document_anchors FINAL%'"
            " AND query LIKE '%(path, qualified_name) IN%'",
            params={"tags": tags},
        )
        if len(rows) == len(tags):
            return {str(r["log_comment"]).split(" ")[0]: int(r["read_rows"]) for r in rows}
        await asyncio.sleep(0.2)
    raise AssertionError(f"{len(tags)} anchor reads expected in system.query_log")


async def test_covering_p95_at_50k_documents_and_200k_anchors(seeded: dict) -> None:
    from server.settings import settings

    rng = random.Random(7)
    paths = [f"src/pkg{m % 100}/mod{m}.py" for m in rng.sample(range(MODULES), LOOKUPS)]
    for path in paths[:10]:  # connections and caches
        await _lookup(seeded, path)
    took: list[float] = []
    tags: list[str] = []
    for n, path in enumerate(paths):
        tag = f"cover-scale-{uuid.uuid4().hex[:8]}-{n}"
        with query_tag(tag):
            start = time.perf_counter()
            out = await _lookup(seeded, path)
            took.append((time.perf_counter() - start) * 1000)
        tags.append(tag)
        assert out.total > 10 and len(out.rows) == 10, (path, out.total)
    p95 = statistics.quantiles(took, n=20)[18]
    reads = await _anchor_read_rows(tags)
    print(
        f"knowledge.covering over {LOOKUPS} lookups: p50 {statistics.median(took):.1f} ms,"
        f" p95 {p95:.1f} ms; Q-A1 read_rows max {max(reads.values())}"
    )
    assert p95 <= P95_MS * settings.latency_budget_multiplier, p95
    assert max(reads.values()) < READ_ROWS_MAX, reads
