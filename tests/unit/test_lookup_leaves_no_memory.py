"""A lookup leaves no memory of itself. Loom's own tools are
self-referential under the plugin-installed name too; the digest descent
never serves a raw observation; a fact that names an existing key is the
assistant recalling that memory and is dropped before the write."""

from __future__ import annotations

import asyncio
import inspect
import json

import pytest

import server.memory.app.pipeline as mp
from server.memory.app import pipeline_state as pipeline_state
from server.memory.app.extraction_queue import rebuild_input
from server.memory.domain import recall_echoes as echoes
from server.memory.domain.observation_tags import is_self_referential


def test_plugin_installed_loom_tools_are_self_referential() -> None:
    for t in (
        "mcp__plugin_clickhouse-loom_loom__loom_search",
        "mcp__plugin_clickhouse-loom_loom__loom_memory_set",
        "mcp__plugin_clickhouse-loom_loom__loom_code_symbol",
        "mcp__plugin_loom_loom__loom_search",
        "mcp__plugin_loom_loom__loom_memory_set",
        "mcp__plugin_loom_loom__loom_code_symbol",
        "mcp__loom__loom_search",
    ):
        assert is_self_referential(t), t
    assert not is_self_referential("mcp__plugin_github_github__create_issue")


def test_digest_descent_never_serves_a_raw_observation() -> None:
    from server.memory.app.search.sql import _digest_descent_where

    class _In:
        agent = ""
        run_id = ""
        tags = None

    where = _digest_descent_where(_In(), {})
    assert "NOT startsWith(memory_key, 'obs:')" in where


def test_key_tokens_find_key_shaped_words_only() -> None:
    text = "You live in Ujjain, saved in Loom as `where_i_live` on 2026-09-19 (#fav_place); see sre/case too"
    assert echoes.key_tokens(text) == ["where_i_live", "fav_place"]
    assert echoes.key_tokens("User lives in Indore.") == []
    assert echoes.key_tokens("a_b is short; snake_case_key counts") == ["snake_case_key"]


def test_recall_echoes_name_existing_keys_but_not_their_own_rewrite() -> None:
    facts = [
        {
            "key": "user_home_location",
            "value": "User lives in Ujjain, saved in Loom as `where_i_live`.",
        },
        {"key": "user_city", "value": "User lives in Indore."},
        {"key": "where_i_live", "value": "indore (was where_i_live: ujjain)"},
        {"key": "note", "value": "mentions unknown_key_here only"},
    ]
    assert echoes.recall_echoes(facts, {"where_i_live", "fav_place"}) == [0]


def test_step_drops_echoes_and_counts_them(monkeypatch: pytest.MonkeyPatch) -> None:
    state = pipeline_state.WorkflowState(
        org="clickhouse",
        namespace="jdoe",
        agent="claude-code",
        user_id="-",
        session_id="s",
        run_id="",
    )
    state.existing_memories = [{"memory_key": "where_i_live", "content_sha256": "x"}]
    state.extracted_facts = [
        {
            "key": "user_home_location",
            "value": "User lives in Ujjain, saved in Loom as `where_i_live`.",
        },
        {"key": "user_city", "value": "User lives in Indore."},
    ]

    async def _no_lookup(state_, tokens):  # the fetched neighbours already name the key
        return {t for t in tokens if t == "where_i_live"}

    monkeypatch.setattr(mp, "_existing_keys_named", _no_lookup)
    out = asyncio.run(mp._step_drop_recall_echoes(state, {}))
    assert [f["key"] for f in out.extracted_facts] == ["user_city"]
    assert out.skipped_recall_echo == 1


def test_step_is_in_the_default_pipeline_before_dedup_and_write() -> None:
    ids = [s.step_id for s in mp.DEFAULT_PIPELINE]
    assert (
        ids.index("loom.llm_extract")
        < ids.index("loom.drop_recall_echoes")
        < ids.index("loom.hash_dedup")
    )
    assert "loom.drop_recall_echoes" in mp.registered_step_ids()
    assert "skipped_recall_echo" in inspect.getsource(mp._step_drop_recall_echoes)


def test_a_fact_that_rewrites_the_key_its_value_names_passes_the_step() -> None:
    """The pipeline's facts carry their key under `key`: a fact that names its own key
    is the key's rewrite, and a fact that only shares that key's words is not an echo."""
    state = pipeline_state.WorkflowState(
        org="clickhouse", namespace="jdoe", agent="claude-code", user_id="-", session_id="s"
    )
    state.existing_memories = [{"memory_key": "where_i_live", "content_sha256": "x"}]
    state.extracted_facts = [
        {"key": "where_i_live", "value": "indore (was where_i_live: ujjain)"},
        {"key": "user_where_i_live", "value": "User lives in Indore."},
    ]
    out = asyncio.run(mp._step_drop_recall_echoes(state, {}))
    assert [f["key"] for f in out.extracted_facts] == ["where_i_live", "user_where_i_live"]
    assert out.skipped_recall_echo == 0


def test_a_capture_that_sends_recalled_keys_is_told_the_field_is_ignored() -> None:
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport.arg_check import ignored_block

    args = {"org": "o", "namespace": "n", "messages": [], "recalled_keys": ["coffee_type"]}
    block = ignored_block(OPERATIONS_BY_NAME["memory.set_from_messages"], args)
    # Served, not refused: no field of the op is near enough to be offered for it.
    assert block == {"ignored_args": ["recalled_keys"]}


def test_a_queued_capture_that_holds_recalled_keys_is_rebuilt_without_it() -> None:
    """A capture queued by a build that took the field is run by this one."""
    payload = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "messages": [{"role": "user", "content": "I drink espresso."}],
        "recalled_keys": ["coffee_type"],
    }
    rebuilt = rebuild_input({"payload": json.dumps(payload)})
    assert rebuilt.messages[0].content == "I drink espresso."
    assert not hasattr(rebuilt, "recalled_keys")
