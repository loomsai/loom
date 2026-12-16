"""The facts a profile is built from (`profile_sources.CURRENT_FACTS`), run on
clickhouse-local against the production table definition."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.store.profile_sources import CURRENT_FACTS, STRUCTURED_TYPES, user_facts
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run


def _decision(key: str, value: str, tags: str) -> str:
    """One active decision row of user u1; `tags` is an SQL array literal."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, tags) VALUES ('o', 'n', 'a', 'u1', '-', "
        f"'{key}', 'decision', '{value}', 1, {tags})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_current_facts_excludes_proposed() -> None:
    """A decision recorded as proposed was put forward, not chosen, so no profile reads
    it; a decided one is a standing fact."""
    rows = run(
        [
            ddl("memory"),
            _decision("build_tool", "Decided Bazel.", "['decision']"),
            _decision("docs_tool", "Proposed Sphinx.", "['decision', 'decision:proposed']"),
        ],
        f"SELECT memory_key FROM loom.memory FINAL WHERE {CURRENT_FACTS}",
        {"types": STRUCTURED_TYPES},
    )
    assert [r["memory_key"] for r in rows] == ["build_tool"]


def _captured(key: str, value: str, tags: str, *, pinned: int = 0) -> str:
    """One active preference of user u1 a coding session captured."""
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, tags, pinned) VALUES ('o', 'n', 'a', 'u1', '-', "
        f"'{key}', 'preference', '{value}', 1, {tags}, {pinned})"
    )


_ASSISTANT = "['source:claude-code', 'source_role:assistant']"
_HEDGED = json.dumps("Pin exact versions — floated by the assistant")


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_current_facts_excludes_undecided() -> None:
    """An assistant-only coding preference nobody decided is no standing fact; a pinned
    one is."""
    rows = run(
        [
            ddl("memory"),
            _captured("idea", _HEDGED, _ASSISTANT),
            _captured("pinned_idea", _HEDGED, _ASSISTANT, pinned=1),
        ],
        f"SELECT memory_key FROM loom.memory FINAL WHERE {CURRENT_FACTS}",
        {"types": STRUCTURED_TYPES},
    )
    assert [r["memory_key"] for r in rows] == ["pinned_idea"]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_user_facts_value_has_no_hedge(tmp_path: Path) -> None:
    ch = KeptCH(tmp_path, ddl("memory"))
    await ch.execute(_captured("pinned_idea", _HEDGED, _ASSISTANT, pinned=1))
    rows = await user_facts(
        org="o",
        namespace="n",
        user_id="u1",
        types=STRUCTURED_TYPES,
        limit=5,
        scope=WHOLE_NAMESPACE,
        ch=ch,
    )
    assert [r["value"] for r in rows] == [json.dumps("Pin exact versions")]
