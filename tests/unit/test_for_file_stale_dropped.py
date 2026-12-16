"""memory.for_file counts the rows its head filter dropped (`stale_dropped`): rows the
read selected in ClickHouse that the memory authority no longer serves at the revision
read. The listing for other readers and the code lessons read take the kept rows and
report no count."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import for_file as mff
from tests.unit.test_file_rules_shared import _ME, _allow, _fan_out, _OwnCH, _request, _row
from tests.unit.test_file_rules_shared import fixed_now as fixed_now  # the fixture

_IDENT = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1, "content_sha256": "h"}


def _authority(monkeypatch: pytest.MonkeyPatch, later: set[str], gone: set[str]) -> None:
    """The Postgres authority on, serving every asked key at version 1 but those in
    `later` (their head is one version on) and those in `gone` (they have no head)."""

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        return {
            k: {
                "version": 2 if k[-1] in later else 1,
                "content_sha256": "h",
                "status": "active",
                "memory_id": f"id-{k[-1]}",
            }
            for k in keys
            if k[-1] not in gone
        }

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)


@pytest.mark.asyncio
async def test_rows_behind_their_head_are_counted(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """Three rows selected, one head a version on and one head gone: one hit, and the
    two dropped rows are counted. A drop that is not counted leaves 0 here."""
    rows = [_row(key, f"text of {key}", **_IDENT) for key in ("kept", "rewritten", "deleted")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    _authority(monkeypatch, later={"rewritten"}, gone={"deleted"})
    out = await mff.handle_memory_for_file(_request())
    assert [h.memory_key for h in out.hits] == ["kept"]
    assert out.total == 1 and out.stale_dropped == 2
    assert "text of rewritten" not in out.rendered and "text of deleted" not in out.rendered
    assert [p.memory_key for p in out.printed] == ["kept"]


@pytest.mark.asyncio
async def test_every_selected_row_dropped_counts_them_all(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    rows = [_row(key, "v", **_IDENT) for key in ("a", "b")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    _authority(monkeypatch, later={"a", "b"}, gone=set())
    out = await mff.handle_memory_for_file(_request())
    assert out.hits == [] and out.total == 0 and out.rendered == ""
    assert out.stale_dropped == 2


@pytest.mark.asyncio
async def test_the_count_is_zero_without_the_postgres_authority(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """With ClickHouse as the only authority no head is read and nothing is dropped."""

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        raise AssertionError("no head is read with ClickHouse as the only authority")

    rows = [_row(key, "v", **_IDENT) for key in ("a", "b")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    monkeypatch.setattr(mff.pg, "enabled", lambda: False)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert sorted(h.memory_key for h in out.hits) == ["a", "b"] and out.stale_dropped == 0
    assert await mff.current_file_rows("o", rows) == (rows, 0)
    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    assert await mff.current_file_rows("o", []) == ([], 0)  # nothing selected


@pytest.mark.asyncio
async def test_own_namespace_drops_are_added_to_the_merged_reads(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """One row of the request's namespace and two of the caller's other namespace are
    behind their heads: the count is the sum of both reads' drops, the other
    namespace's included where `top_k` leaves its rows no place."""
    ch = _OwnCH(
        {
            "session": [_row("mine", "v", **_IDENT), _row("mine-behind", "old", **_IDENT)],
            "records": [
                _row("lesson", "v", actor=_ME, **_IDENT),
                _row("lesson-behind", "old", actor=_ME, **_IDENT),
                _row("lesson-gone", "old", actor=_ME, **_IDENT),
            ],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])
    _authority(monkeypatch, later={"mine-behind", "lesson-behind"}, gone={"lesson-gone"})
    out = await mff.handle_memory_for_file(_request())
    assert [(h.namespace, h.memory_key) for h in out.hits] == [
        ("session", "mine"),
        ("records", "lesson"),
    ]
    assert out.stale_dropped == 3
    # `top_k` 1 selects the request's first row alone and leaves the other namespace's
    # rows no place: its two drops are still counted
    cut = await mff.handle_memory_for_file(_request(top_k=1))
    assert [h.memory_key for h in cut.hits] == ["mine"] and cut.stale_dropped == 2
    # the wider read off: the request's own drop alone
    monkeypatch.setattr(mff.settings, "memory_search_default_namespace_scope", "this")
    assert (await mff.handle_memory_for_file(_request())).stale_dropped == 1


@pytest.mark.asyncio
async def test_drops_of_an_extra_namespace_are_counted(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    """The merged read of the request's namespace and a team namespace counts the rows
    of both that are behind their heads."""
    from server.auth import authz

    ch = _OwnCH(
        {
            "session": [_row("mine", "v", **_IDENT), _row("mine-behind", "old", **_IDENT)],
            "team": [_row("rule", "v", **_IDENT), _row("rule-gone", "old", **_IDENT)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    monkeypatch.setattr(authz, "row_in_scope", _allow({"team"}))
    _authority(monkeypatch, later={"mine-behind"}, gone={"rule-gone"})
    out = await mff.handle_memory_for_file(_request(tags=[], extra_namespaces=["team"]))
    assert sorted((h.namespace, h.memory_key) for h in out.hits) == [
        ("session", "mine"),
        ("team", "rule"),
    ]
    assert out.stale_dropped == 2


@pytest.mark.asyncio
async def test_a_failed_read_of_the_other_namespaces_adds_no_drop(
    monkeypatch: pytest.MonkeyPatch, fixed_now: None
) -> None:
    ch = _OwnCH(
        {
            "session": [_row("mine-behind", "old", **_IDENT)],
            "records": [_row("lesson", "v", actor=_ME, **_IDENT)],
        }
    )
    monkeypatch.setattr(mff, "get_client", lambda: ch)
    _fan_out(monkeypatch, "all_mine", ["records"])

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        if any(k[1] == "records" for k in keys):
            raise RuntimeError("postgres is down")
        return {k: {"version": 2, "content_sha256": "h", "status": "active"} for k in keys}

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await mff.handle_memory_for_file(_request())
    assert out.hits == [] and out.stale_dropped == 1


@pytest.mark.asyncio
async def test_the_listing_for_other_readers_keeps_its_two_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`listing_rows` answers (rows, links skipped): its readers report no count, so a
    third value would break each of them."""
    rows = [_row(key, "v", **_IDENT) for key in ("kept", "rewritten")]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    _authority(monkeypatch, later={"rewritten"}, gone=set())
    listed = await mff.listing_rows(_request())
    assert len(listed) == 2
    hits, skipped = listed
    assert [h["memory_key"] for h in hits] == ["kept"] and skipped is False
    assert "stale_dropped" not in hits[0]


@pytest.mark.asyncio
async def test_the_lessons_read_serves_the_kept_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """The code lessons answer holds the rows the authority still serves and no count."""
    from tests.unit.test_memory_code_plane_reads import _excerpt, _lessons, _link

    ident = {"agent": "a", "session_id": "-", "version": 1}
    excerpts = [_excerpt("m1", "kept") | ident, _excerpt("m2", "rewritten") | ident]

    async def heads(keys: Any) -> dict[Any, dict[str, Any]]:
        return {
            k: {
                "version": 2 if k[-1] == "rewritten" else 1,
                "content_sha256": b"a" * 64,
                "status": "active",
                "memory_id": "m2" if k[-1] == "rewritten" else "m1",
            }
            for k in keys
        }

    monkeypatch.setattr(mff.pg, "enabled", lambda: True)
    monkeypatch.setattr(mff.memory_reads, "guidance_heads", heads)
    out = await _lessons(
        monkeypatch,
        [_link("m1"), _link("m2")],
        excerpts,
        [("src/a.py", "src.a::Reader::read", "h1")],
    )
    assert [lesson["memory_key"] for lesson in out] == ["kept"]
    assert all("stale_dropped" not in lesson for lesson in out)
