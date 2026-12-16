"""The anchor pool reads the codes first: its inner read ranks by a bare distance, the
one sort ClickHouse serves from the codes, and its outer read settles the row order of
rows that tie on distance. Exact, it is one read with one sort and one LIMIT."""

from __future__ import annotations

import pytest

from server.core.vectors import codes_state, patch_parts, quantized_setting
from server.memory.app.search.sql import anchor_pool_sql
from server.settings import settings

_CODES = "vector_search_use_quantized_codes = 1"


def _text(statement: str) -> str:
    """A statement without its comment lines, on one line."""
    lines = [ln for ln in statement.splitlines() if not ln.lstrip().startswith("--")]
    return " ".join(" ".join(lines).split())


_FROM = "FROM loom.memory_embeddings AS e FINAL WHERE e.org = {org:String} "
_ROW_ORDER = " ) ORDER BY distance ASC, agent, user_id, session_id, memory_key"


def test_codes_first_the_inner_read_has_one_bare_sort_key_and_the_pools_limit(
    codes_first_reads: None,
) -> None:
    text = _text(anchor_pool_sql("e.org = {org:String}", 30))
    assert "cosineDistance(e.embedding, {qv:Array(Float32)}) AS distance," in text
    # nothing between the sort and the LIMIT, and no WITH TIES: the shape the codes serve
    assert _FROM + "ORDER BY distance ASC LIMIT {limit:UInt32}" + _ROW_ORDER + " SETTINGS " in text
    assert text.endswith(_CODES) and text.count("LIMIT") == 1
    # the pool's rows have the columns of the exact read: the distance stays inside
    assert text.startswith("SELECT * EXCEPT (distance) FROM ( SELECT ")


def _exact_form(text: str) -> None:
    """One read: the distance, then the row order, then the pool's LIMIT, so the sort
    keeps no more rows than the pool has however many tie."""
    assert text.endswith(
        _FROM + "ORDER BY cosineDistance(e.embedding, {qv:Array(Float32)}) ASC,"
        " e.agent, e.user_id, e.session_id, e.memory_key LIMIT {limit:UInt32}"
    )
    assert text.count("SELECT") == 1 and "WITH TIES" not in text and "SETTINGS" not in text


def test_a_server_without_the_codes_setting_reads_the_pool_exact() -> None:
    quantized_setting.set_quantized_codes_supported(False)
    try:
        _exact_form(_text(anchor_pool_sql("e.org = {org:String}", 30)))
    finally:
        quantized_setting.set_quantized_codes_supported(None)


def test_the_deployment_switch_off_reads_the_pool_exact(
    codes_first_reads: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "vector_search_quantized_codes", False)
    _exact_form(_text(anchor_pool_sql("e.org = {org:String}", 30)))


def test_the_pools_codes_follow_the_table_it_reads(codes_first_reads: None) -> None:
    """A patch part on `loom.memory_embeddings`, or a plain column there, turns the codes
    off for the pool as for every other read of the table (`codes_state.codes_apply`)."""
    patch_parts.set_reading(1, "loom.memory_embeddings")
    _exact_form(_text(anchor_pool_sql("e.org = {org:String}", 30)))
    patch_parts.reset()
    codes_state.set_coded(set())  # a reading that found no coded column
    _exact_form(_text(anchor_pool_sql("e.org = {org:String}", 30)))
