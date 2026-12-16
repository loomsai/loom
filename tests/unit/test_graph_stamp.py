"""The digest of the index state a graph-derived payload answers to
(`server/code/domain/index/graph_stamp.py`)."""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.code.domain.index import state
from server.code.domain.index.compiler_tiers import WATERMARK_KEYS
from server.code.domain.index.graph_stamp import STAMP_KEYS, graph_stamp


def _entry(value: str, detail: str = "", updated_at: str = "2026-01-01 00:00:00") -> Any:
    return {"value": value, "detail": detail, "updated_at": updated_at}


def _state() -> dict[str, Any]:
    rows = {key: _entry(f"{key}-v") for key in STAMP_KEYS}
    rows["clone_head"] = _entry("c0")
    rows["pr_cursor"] = _entry("p0")
    rows["state_generation"] = _entry("17")
    return rows


def test_the_stamp_keys_are_the_head_the_tier_watermarks_and_the_name_table():
    assert STAMP_KEYS[0] == "git_head"
    assert set(WATERMARK_KEYS) <= set(STAMP_KEYS)
    assert STAMP_KEYS[-1] == "name_table"
    assert len(set(STAMP_KEYS)) == len(STAMP_KEYS)


def test_the_name_table_state_key_is_name_table():
    # the key existing `code_index_state` rows carry
    assert state.NAME_TABLE_KEY == "name_table"


def test_the_stamp_is_a_short_hex_digest():
    assert re.fullmatch(r"[0-9a-f]{32}", graph_stamp(_state()))


@pytest.mark.parametrize("key", STAMP_KEYS)
@pytest.mark.parametrize("field", ["value", "detail", "updated_at"])
def test_every_field_of_every_stamp_key_moves_the_stamp(key: str, field: str):
    before = _state()
    after = _state()
    after[key] = {**after[key], field: "changed"}
    assert graph_stamp(after) != graph_stamp(before)


@pytest.mark.parametrize("key", STAMP_KEYS)
def test_a_stamp_row_appearing_moves_the_stamp(key: str):
    without = _state()
    del without[key]
    assert graph_stamp(without) != graph_stamp(_state())


@pytest.mark.parametrize("key", ["clone_head", "pr_cursor", "state_generation", "stage"])
def test_an_unrelated_key_leaves_the_stamp(key: str):
    changed = _state()
    changed[key] = _entry("moved", "moved", "2030-01-01 00:00:00")
    assert graph_stamp(changed) == graph_stamp(_state())


def test_the_order_of_the_state_rows_leaves_the_stamp():
    rows = _state()
    reordered = dict(reversed(list(rows.items())))
    assert list(reordered) != list(rows)
    assert graph_stamp(reordered) == graph_stamp(rows)


def test_an_empty_state_has_a_stamp():
    assert graph_stamp({}) == graph_stamp({"clone_head": _entry("c0")})
    assert graph_stamp({}) != graph_stamp({"git_head": _entry("h")})
