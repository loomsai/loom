"""A calibration written after a search is applied by the same search asked again.

`code.search` memoises its served answer (`server/code/app/search_memo.py`). The memo replays
the explanation, the abstain verdict and the retrieval confidence of the call that stored it,
all computed with the thresholds `resolve_code_thresholds` returned then. A calibration row
written afterwards moves those thresholds, so the key has to name them: the same query asked
again, without `fresh`, must report the thresholds in force now and not the earlier ones.
"""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from typing import Any

import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ROW_ABSTAIN = 0.52
QUERY = "retry transient transport connection"


@pytest.fixture
async def code_repo(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Any]:
    from server.code.store.index import CodeRepo
    from server.core.ch import get_client
    from server.memory.app import embedder_calibration as ec
    from server.settings import settings

    monkeypatch.setattr(settings, "code_search_memo_enabled", True)
    ec.clear_ns_overrides()
    client = get_client()
    await client.connect()
    try:
        yield CodeRepo()
    finally:
        ec.clear_ns_overrides()
        await client.disconnect()


def _row() -> Any:
    from server.memory.app import embedder_calibration as ec

    return ec.CalibrationResult(
        similar_pairs_n=30,
        distractor_pairs_n=20,
        similar_p10=0.8,
        similar_p25=0.85,
        similar_p50=0.9,
        similar_p75=0.95,
        distractor_p50=0.3,
        distractor_p90=0.4,
        noise_floor=ROW_ABSTAIN - 0.05,
        rerank_skip_above=0.9,
        hyde_fallback_threshold=0.6,
        query_rewrite_threshold=0.55,
        abstain_threshold=ROW_ABSTAIN,
        conflict_threshold=0.9,
        duplicate_threshold=0.95,
        embedder_model=ec._served_model(),
        is_fake=False,
    )


async def test_a_repeated_search_reports_the_calibration_written_after_the_first(
    code_repo: Any,
) -> None:
    from server.code.api.models_search import CodeSearchInput
    from server.code.app import search_memo
    from server.code.app.common import resolve_code_thresholds
    from server.code.app.index.ingest import ingest_file
    from server.code.app.search.handler import handle_code_search
    from server.core.ch import get_client
    from server.embedding.fake import FakeNGramEmbedder
    from server.memory.app import embedder_calibration as ec
    from server.settings import settings

    org, ns = unique_org("code-memo-calib"), "code-memo-calib"
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    await ingest_file(
        code_repo,
        org,
        ns,
        path="src/retry.cpp",
        source=(
            b"void retry_transport() {\n"
            b"// retry operation after transient transport failure in connection pool\n}\n"
        ),
        commit_sha="a" * 40,
        embedding_model=embedder.model_name,
        embedder=embedder,
    )
    request = CodeSearchInput(
        org=org,
        namespace=ns,
        query=QUERY,
        top_k=5,
        legs="hybrid",
        fresh=False,
        annotate=False,
        include_lessons=False,
        deadline_ms=0,
        rerank="none",
        embedding_model=embedder.model_name,
    )

    routes: list[str] = []

    async def applied(inp: Any) -> float:
        out = await handle_code_search(inp)
        await asyncio.gather(*search_memo._TASKS)
        await get_client().execute("SYSTEM FLUSH ASYNC INSERT QUEUE loom.code_search_memo")
        routes.append(out.route)
        found = re.search(r"abstain_threshold=([0-9.]+)", out.calibration_explanation)
        assert found, out.calibration_explanation
        return float(found.group(1))

    before = (await resolve_code_thresholds(org, ns))[0]
    assert before != pytest.approx(ROW_ABSTAIN, abs=0.005)
    assert await applied(request) == pytest.approx(before, abs=0.005)
    # the memo is live for this query: the repeat is answered from it
    assert await applied(request) == pytest.approx(before, abs=0.005)
    assert routes[-1].endswith("+memo"), routes

    await ec.persist_namespace_calibration(org, ns, _row())
    assert (await resolve_code_thresholds(org, ns))[0] == pytest.approx(ROW_ABSTAIN)

    # the same query, no `fresh`: a memo hit would replay the threshold of the first call
    assert await applied(request) == pytest.approx(ROW_ABSTAIN, abs=0.005)
    # a computed search reports the row, so the difference above is the memo's
    fresh = request.model_copy(update={"fresh": True})
    assert await applied(fresh) == pytest.approx(ROW_ABSTAIN, abs=0.005)
