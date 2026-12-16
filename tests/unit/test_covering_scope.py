"""What a coverage lookup reads: the trunk code namespace, the session namespace and the
namespaces the caller took up (the hook scope), and the readable namespaces the request
names (read, never the hook's). A failed take-up read reads fewer namespaces, never more."""

from __future__ import annotations

import pytest

from server.core.errors import AuthInsufficientError
from server.knowledge.app import covering
from server.knowledge.domain.covering_rank import COVERING_TAKE_UP_MAX
from server.observability import degradations
from tests.unit._covering_world import ORG, SESSION, TRUNK, World, anchor_row, page_document
from tests.unit._covering_world import world as world


async def _rows(world: World, **kw: object) -> covering.CoveringAnswer:
    return await covering.covering_rows(
        org=ORG, session_namespace=SESSION, repo="acme/widgets", path="src/a.py", **kw
    )


async def test_hook_scope_never_takes_namespaces(world: World) -> None:
    """Fails when a namespace the request names joins the hook scope, the hook scope
    reads one, or the scope repeats a namespace."""
    world.taken = ["col-docs", SESSION]
    answer = await _rows(world, extra_namespaces=["col-named"])
    assert answer.scope is not None
    assert answer.scope.hook == {TRUNK, SESSION, "col-docs"}
    assert answer.scope.read == (TRUNK, SESSION, "col-docs", "col-named")
    hook = await _rows(world, extra_namespaces=["col-named"], for_hook=True)
    assert hook.scope is not None and hook.scope.read == (TRUNK, SESSION, "col-docs")
    assert world.asked("readable")[-1] == []


async def test_take_up_failure_reads_trunk_and_session_only(world: World) -> None:
    """Fails when a failed take-up read fails the lookup, reads more than the trunk and
    session namespaces, or is not noted."""
    world.take_up_error = RuntimeError("grants unread")
    degradations.begin()
    answer = await _rows(world)
    assert answer.scope is not None and answer.scope.read == (TRUNK, SESSION)
    assert "knowledge.covering: take_up_unread (RuntimeError)" in (degradations.current())


async def test_take_up_past_the_cap_reads_the_first_in_fan_out_order(world: World) -> None:
    """Fails when more than COVERING_TAKE_UP_MAX taken-up namespaces are read, the first
    ones are not the ones kept, or the cut is not noted."""
    world.taken = [f"col-{i:04d}" for i in range(COVERING_TAKE_UP_MAX + 3)]
    degradations.begin()
    answer = await _rows(world)
    assert answer.scope is not None
    assert answer.scope.read == (TRUNK, SESSION, *world.taken[:COVERING_TAKE_UP_MAX])
    assert any("take_up_capped" in n for n in degradations.current())


async def test_an_unreadable_named_namespace_refuses(world: World) -> None:
    """Fails when a namespace the caller cannot read is read anyway, or the refusal is
    not the 403 `knowledge.search` answers."""
    world.unreadable = {"col-secret"}
    with pytest.raises(AuthInsufficientError):
        await _rows(world, extra_namespaces=["col-secret"])
    assert world.asked("candidates") == []


async def test_the_read_scope_bounds_the_anchor_read(world: World) -> None:
    """Fails when the anchor read is not bounded by the read scope (a namespace outside
    it would spend the read's limit on rows the caller cannot read)."""
    world.anchors = [anchor_row("doc://a.md"), anchor_row("doc://b.md", namespace="other")]
    world.documents = [page_document("doc://a.md"), page_document("doc://b.md", namespace="other")]
    answer = await _rows(world)
    (asked,) = world.asked("candidates")
    assert asked["scope"] == (TRUNK, SESSION)
    assert [v.out.source_uri for v in answer.rows] == ["doc://a.md"]
