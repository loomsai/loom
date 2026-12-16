"""code.review_brief in call order against a live ClickHouse: three Python files where
`a` calls `b` and `b` calls `c`, and a test file, are ingested; a stored brief lists their
functions out of call order; a decision in the trunk code namespace names `src/b.py`.
The brief read with `order: "reading"` serves `a`, `b`, `c`, then the test file, with the
decision on `b`'s step: the definitions, their ids and the calls among them come from real
SQL. Handlers run in-process; skips without LOOM_CH_HOST (house rule)."""

from __future__ import annotations

import os
from typing import Any

import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

ORG = unique_org("brief-reading")
SHA = "c" * 40
FILES = {
    "src/c.py": "def c():\n    return 1\n",
    "src/b.py": "from src.c import c\n\n\ndef b():\n    return c()\n",
    "src/a.py": "from src.b import b\n\n\ndef a():\n    return b()\n",
    "tests/test_a.py": "from src.a import a\n\n\ndef test_a():\n    assert a() == 1\n",
}


@pytest.fixture
async def code_ns(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    from server.code.app import memory_links
    from server.code.domain.index import repos
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    ns = f"code-reading-{os.urandom(4).hex()}"
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    cfg = repos.RepoConfig(
        org=ORG,
        namespace=ns,
        repo="acme/widgets",
        git_dir="",
        git_remote="",
        git_branch="main",
        path_prefixes=(),
        github_token="",
    )
    configured = repos.repo_for_namespace
    monkeypatch.setattr(
        repos, "repo_for_namespace", lambda o, n: cfg if (o, n) == (ORG, ns) else configured(o, n)
    )
    # the namespace is its own trunk: the decision below is written there
    monkeypatch.setattr(memory_links, "trunk_namespace", lambda o, n: n)
    return ns


async def _ingest(ns: str) -> None:
    from server.code.app.index.ingest import ingest_file
    from server.code.store.index import CodeRepo
    from server.embedding.fake import FakeNGramEmbedder
    from server.settings import settings

    repo = CodeRepo()
    embedder = FakeNGramEmbedder(dim=settings.embedding_dim)
    for path, text in FILES.items():  # a callee before its caller
        await ingest_file(
            repo,
            ORG,
            ns,
            path=path,
            source=text.encode(),
            commit_sha=SHA,
            embedding_model=embedder.model_name,
            embedder=embedder,
        )
    await repo.set_state(ORG, ns, "git_head", SHA)


async def _store_brief(ns: str) -> None:
    from server.code.app.index import review_brief as rb
    from server.code.app.index.review_brief_build import brief_row
    from server.code.store.index import CodeRepo

    def row(name: str) -> dict[str, Any]:
        # the parser's names and first lines; no extent, which the read finds
        line = 1 if name == "c" else 4
        return {
            "qualified_name": f"src.{name}::{name}",
            "path": f"src/{name}.py",
            "start_line": line,
        }

    # stored out of call order
    symbols = [row("c"), row("b"), row("a")]
    paths = [{"path": p, "class": "test" if p.startswith("tests/") else "src"} for p in FILES]
    payload = {
        "v": rb.PAYLOAD_VERSION,
        "pr_number": 41,
        "merge_sha": SHA,
        "built_at": "2026-01-01T00:00:00Z",
        "indexed_commit": SHA,
        "sections": {
            "paths": rb.section(rb.SERVED, verdict="src", rows=paths),
            "symbols": rb.section(rb.SERVED, verdict="touched", rows=symbols),
        },
    }
    await CodeRepo().insert_rows("code_review_briefs", [brief_row(ORG, ns, payload)])


async def _decide(ns: str) -> None:
    from server.memory.api.models_crud import MemorySetInput
    from server.memory.app.write import handle_memory_set

    await handle_memory_set(
        MemorySetInput(
            org=ORG,
            namespace=ns,
            agent="claude-code",
            memory_key="design/b-delegates",
            value="Decided b delegates to c because c owns the value.",
            memory_type="decision",
            files=["src/b.py"],
        )
    )


async def test_a_brief_reads_in_call_order_with_the_decision_on_its_file(code_ns: str) -> None:
    from server.code.api.models_review import CodeReviewBriefInput
    from server.code.app.review_brief import handle_code_review_brief
    from server.code.domain.index.conventions_rules import BREAK_RULES

    await _ingest(code_ns)
    await _store_brief(code_ns)
    await _decide(code_ns)

    async def decided() -> Any:
        out = await handle_code_review_brief(
            CodeReviewBriefInput(org=ORG, namespace=code_ns, pr_number=41, order="reading")
        )
        sym = out.sections["symbols"]
        # a cold conventions call past its cut leaves this read without its answer; the
        # next read serves the answer the call kept
        if "conventions_timed_out" in sym.get("reading_causes", ()):
            return None
        return out if any(s["decisions"] for s in sym.get("steps") or ()) else None

    out = await eventually(decided, description="the decision on a step")
    assert out.source == "precomputed" and out.order == "reading"
    sym = out.sections["symbols"]
    walk = [(s["qualified_name"] or s["path"], s["depth"], s["role"]) for s in sym["steps"]]
    assert walk == [
        ("src.a::a", 0, "entry"),
        ("src.b::b", 1, "callee"),
        ("src.c::c", 2, "callee"),
        ("tests/test_a.py", 0, "test"),
    ], sym
    steps = {s["path"]: s for s in sym["steps"]}
    assert [d["memory_key"] for d in steps["src/b.py"]["decisions"]] == ["design/b-delegates"]
    assert steps["src/b.py"]["decisions"][0] | {"line": ""} == {
        "memory_key": "design/b-delegates",
        "namespace": code_ns,
        "kind": "decision",
        "line": "",
        "via": "path",
        "run_id": "",
    }
    assert all(not steps[p]["decisions"] for p in ("src/a.py", "src/c.py", "tests/test_a.py"))
    assert steps["src/b.py"]["called_by"] == ["src.a::a"]
    assert steps["src/c.py"]["called_by"] == ["src.b::b"]
    assert [steps[f"src/{n}.py"]["end_line"] for n in "abc"] == [5, 5, 2]
    # no ledger row and no mirror here: every conventions rule the call runs answers
    # unknown, and the order says so rather than read as a PR that breaks none
    assert sym["reading_causes"] == [f"conventions_unknown:{len(BREAK_RULES)}"], sym
    assert not any(s["conventions"] for s in sym["steps"])
