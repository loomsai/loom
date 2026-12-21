"""Memory.ask reads the knowledge plane as a labelled block."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from server.memory.api.models_ask import MemoryAskInput, MemoryAskOutput
from server.memory.app.ask.context_blocks import AskBlock, knowledge_block, knowledge_passages
from tests.unit.ask_knowledge_fake import checked_reply
from tests.unit.ask_knowledge_fake import ordinary_knowledge_scope as ordinary_knowledge_scope

pytestmark = pytest.mark.usefixtures("ordinary_knowledge_scope")


def _hit(
    src: str, idx: int, content: str, title: str = "", namespace: str = "n"
) -> SimpleNamespace:
    return SimpleNamespace(
        source_uri=src,
        chunk_idx=idx,
        content=content,
        title=title,
        section="",
        tags=[],
        namespace=namespace,
    )


def test_block_renders_labelled_bounded_passages() -> None:
    assert knowledge_block([]) == ("", [])
    assert knowledge_block([_hit("a.md", 0, "   ")]) == ("", [])
    shown = [
        _hit("docs/a.md", 3, "Frank Zappa died in Los Angeles.", title="Biography"),
        _hit("docs/b.md", 0, "x" * 2000),
    ]
    block, kept = knowledge_block(shown)
    assert kept == shown
    lines = block.split("\n")
    assert lines[0].startswith("KNOWLEDGE PASSAGES")
    assert lines[1] == "[knowledge:docs/a.md#3] (Biography) Frank Zappa died in Los Angeles."
    assert lines[2].startswith("[knowledge:docs/b.md#0] ") and lines[2].endswith("…[truncated]")
    assert len(lines[2]) < 900
    many, _kept = knowledge_block([_hit("d.md", i, "y" * 700) for i in range(40)])
    assert (
        len(many) <= 6000 + 80
        and "[knowledge:d.md#0]" in many
        and "[knowledge:d.md#39]" not in many
    )


@pytest.mark.asyncio
async def test_passages_follow_the_switch_and_fail_open(monkeypatch) -> None:

    si = SimpleNamespace(org="o", namespace="n", agent="*", query="q")
    assert await (await knowledge_passages(si, "q", enabled=False)).current() == AskBlock()

    async def boom(_request, _plan):
        raise RuntimeError("plane down")

    import server.knowledge.app.knowledge_search as kh

    monkeypatch.setattr(kh, "run_checked_search", boom)
    assert await (await knowledge_passages(si, "q", enabled=True)).current() == AskBlock()

    async def ok(request, _plan):
        inp = request.input
        assert inp.namespace == "n" and inp.query == "q" and inp.namespace_scope == "this"
        return checked_reply(SimpleNamespace(results=[_hit("a.md", 1, "A passage.")]))

    monkeypatch.setattr(kh, "run_checked_search", ok)
    block = await (await knowledge_passages(si, "q", enabled=True)).current()
    assert block.hits == 1 and "[knowledge:a.md#1] A passage." in block.text
    assert [(h.source_uri, h.chunk_idx) for h in block.passages] == [("a.md", 1)]


def test_passages_from_several_namespaces_name_theirs() -> None:
    # A collection's search reads the collections inside it, where two READMEs share a label.
    block, _kept = knowledge_block(
        [
            _hit("README.md", 0, "Database runbook.", namespace="col-eng-db"),
            _hit("README.md", 0, "Web runbook.", namespace="col-eng-web"),
        ]
    )
    assert block.split("\n")[1:] == [
        "[knowledge:col-eng-db/README.md#0] Database runbook.",
        "[knowledge:col-eng-web/README.md#0] Web runbook.",
    ]


def test_request_and_output_fields() -> None:
    assert MemoryAskInput(org="o", namespace="n", agent="*", query="q").knowledge is None
    assert (
        MemoryAskInput(org="o", namespace="n", agent="*", query="q", knowledge=True).knowledge
        is True
    )
    assert MemoryAskOutput().knowledge_hits == 0
