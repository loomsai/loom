"""memory.for_file with `include_documents`: the documents part rides the memory block,
read beside the memory reads under its own deadline, and a request without it gets the
answer it got before."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from server.code.domain.index.repo_documents import KIND_TAG
from server.knowledge.app import covering
from server.knowledge.app.covering import HookDocuments
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app import for_file as mff
from server.memory.domain.request_repo import set_request_client
from server.observability import degradations
from server.observability.budget_shape import current_budget_shape, note_budget_shape
from tests.unit._covering_world import RID, TRUNK, anchor_row, page_document
from tests.unit._hook_world import AUTH_LINE, BILLING_LINE, NOTE, PATH, hook_world

_DOCUMENT_KEYS = {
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
_ROW = {
    "memory_id": "id-a",
    "memory_key": "lesson",
    "memory_type": "semantic",
    "value": json.dumps("The loader reads rows in batches."),
    "tags": [],
    "confidence": 1.0,
    "pinned": 0,
    "status": "active",
    "agent": "claude-code",
    "namespace": "ns",
    "matched_files": [PATH],
}


@pytest.fixture
def memory(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The memory rows the request's reads find; the request names the repository by its
    trunk code namespace."""
    rows: list[dict[str, Any]] = []

    async def merged(*_: Any, **__: Any) -> tuple[list[dict[str, Any]], bool, int]:
        return [dict(r) for r in rows], False, 0

    async def others(*_: Any) -> None:
        return None

    monkeypatch.setattr(mff, "_merged_rows", merged)
    monkeypatch.setattr(mff, "_own_rows", others)
    monkeypatch.setattr(
        "server.code.app.memory_links.trunk_namespace", lambda org, ns: ns if ns == TRUNK else ""
    )
    return rows


def _input(**over: Any) -> MemoryForFileInput:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "path": PATH,
        "extra_namespaces": [TRUNK],
        "include_documents": True,
    }
    return MemoryForFileInput(**(base | over))


def _part(rendered: str) -> HookDocuments:
    return HookDocuments(rendered=rendered, tokens=-(-len(rendered) // 4), header="h")


@pytest.mark.asyncio
async def test_off_by_default_answer_unchanged(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when a request without `include_documents` reads documents or its answer
    carries any documents field."""
    memory.append(_ROW)
    called: list[str] = []

    async def never(**_: Any) -> HookDocuments:
        called.append("hook")
        return _part("x")

    monkeypatch.setattr(covering, "hook_documents", never)
    out = await mff.handle_memory_for_file(_input(include_documents=False))
    assert called == [] and not _DOCUMENT_KEYS & set(out.model_dump(mode="json"))
    assert not out.rendered.endswith("x")


@pytest.mark.asyncio
async def test_documents_past_the_deadline_drop_with_a_note(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when a slow documents read holds the answer past its deadline, drops the
    memory rows, or leaves no note of what it dropped."""
    memory.append(_ROW)

    async def slow(**_: Any) -> HookDocuments:
        await asyncio.sleep(5)
        return _part("late")

    monkeypatch.setattr(covering, "hook_documents", slow)
    with degradations.scoped():
        out = await asyncio.wait_for(mff.handle_memory_for_file(_input()), timeout=2)
        notes = degradations.current()
    assert out.total == 1 and "late" not in out.rendered
    assert not _DOCUMENT_KEYS & set(out.model_dump(mode="json"))
    # the note the no-model suite reads as the deadline's, apart from a failed read's
    assert "memory.for_file: documents_dropped (TimeoutError)" in notes


@pytest.mark.asyncio
async def test_rendered_ends_with_documents_rendered(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when `rendered` does not end with the documents part after a blank line, or
    its token estimate is not recomputed over the whole."""
    part = "Docs covering src/auth/token.ts (Loom):\n  - docs/a.md › A (covers this file)"

    async def documents(**_: Any) -> HookDocuments:
        return _part(part)

    monkeypatch.setattr(covering, "hook_documents", documents)
    alone = await mff.handle_memory_for_file(_input())
    assert alone.rendered == part and alone.documents_rendered == part
    memory.append(_ROW)
    both = await mff.handle_memory_for_file(_input())
    assert both.rendered.endswith(f"\n\n{part}") and both.rendered.startswith("Loom: 1 memory")
    assert both.tokens_estimate == -(-len(both.rendered) // 4)
    assert both.documents_tokens_estimate == -(-len(part) // 4)


@pytest.mark.asyncio
async def test_rendered_shapes_of_l4_7_7(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when a code file's read and a marked repository document's read do not end
    `rendered` with their own shape: the covering rows (the marked nearest one with its
    pointer and note, the next one's text labelled as shown in its place), or the marks
    of the document read (L4 §7.7, D-140, D-147)."""
    hook_world(monkeypatch)
    code = await mff.handle_memory_for_file(_input())
    lines = code.documents_rendered.splitlines()
    assert lines[:4] == [
        "Docs covering src/auth/token.ts (Loom):",
        AUTH_LINE,
        "    Read it in your checkout: docs/specs/auth.md › Token validation",
        NOTE,
    ]
    assert lines[4] == BILLING_LINE and lines[5].startswith("    (nearer sections are possibly")
    assert code.rendered == code.documents_rendered and not code.document_marks
    hook_world(monkeypatch, anchors=[])
    doc = await mff.handle_memory_for_file(_input(path="docs/specs/auth.md"))
    assert doc.documents_rendered.splitlines()[:2] == [
        "Marked sections in docs/specs/auth.md (Loom):",
        "  - docs/specs/auth.md › Token validation: " + NOTE.removeprefix("    "),
    ]
    assert doc.documents == [] and doc.document_marks_header.startswith("Marked sections")


@pytest.mark.asyncio
async def test_unreadable_repository_answers_no_documents_fields(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when a repository the caller cannot read answers any documents field."""
    hook_world(monkeypatch, repo=None)
    out = await mff.handle_memory_for_file(_input())
    assert not _DOCUMENT_KEYS & set(out.model_dump(mode="json"))


@pytest.mark.asyncio
async def test_repository_documents_off_can_enable_and_one_notice(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when the notice differs between the two clients, carries the agent's
    sentence, or the agent's sentence is not served apart (D-146)."""
    hook_world(monkeypatch, documents_off=True, admin=True)
    notices = []
    for client in ("claude-code", "codex"):
        set_request_client(client)
        out = await mff.handle_memory_for_file(_input())
        assert out.repository_documents is not None
        notices.append(out.repository_documents)
    assert notices[0] == notices[1] and notices[0].can_enable
    assert "Don't run" not in notices[0].notice and notices[0].agent_note.startswith("Don't run")
    assert notices[0].repo_id == RID


@pytest.mark.asyncio
async def test_host_loaded_follows_x_loom_client(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when a repository document its client loads by itself is offered again:
    `CLAUDE.md` to Claude Code, `AGENTS.md` to Codex, both to a client that does not say
    which it is (D-26)."""
    world = hook_world(monkeypatch, marked=False)
    for name in ("CLAUDE.md", "AGENTS.md"):
        uri = f"repo-doc:{RID}:{name}"
        world.anchors.append(
            anchor_row(
                uri,
                namespace=TRUNK,
                section_key="",
                section_path=[],
                kind="file",
                declared=PATH,
                path=PATH,
                qualified_name="",
                anchor_key=name,
            )
        )
        world.documents.append(page_document(uri, namespace=TRUNK, tags=[KIND_TAG]))

    async def offered(client: str) -> set[str]:
        set_request_client(client)
        out = await mff.handle_memory_for_file(_input(document_token_budget=2000))
        return {r.source_uri.rsplit(":", 1)[-1] for r in out.documents}

    monkeypatch.setattr(covering, "HOOK_ROWS_MAX", 10)
    assert {"AGENTS.md"} <= await offered("claude-code") and "CLAUDE.md" not in await offered(
        "claude-code"
    )
    assert {"CLAUDE.md"} <= await offered("codex") and "AGENTS.md" not in await offered("codex")
    assert not {"CLAUDE.md", "AGENTS.md"} & await offered("")


@pytest.mark.asyncio
async def test_shape_budget_documents_then_own_namespaces(
    monkeypatch: pytest.MonkeyPatch, memory: list[dict[str, Any]]
) -> None:
    """Fails when a request with documents is not priced at the documents shape, or when
    one that also read the caller's other namespaces is not priced at theirs, which
    covers the concurrent documents read."""

    async def documents(**_: Any) -> HookDocuments:
        return HookDocuments()

    monkeypatch.setattr(covering, "hook_documents", documents)
    note_budget_shape("")
    await mff.handle_memory_for_file(_input())
    assert current_budget_shape() == "documents"

    async def others(*_: Any) -> tuple[list[dict[str, Any]], int]:
        return [], 0

    monkeypatch.setattr(mff, "_own_rows", others)
    await mff.handle_memory_for_file(_input())
    assert current_budget_shape() == "own_namespaces"
    note_budget_shape("")
