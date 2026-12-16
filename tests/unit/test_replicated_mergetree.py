"""Bootstrap and upgrade use the same MergeTree layout for deployment-owned DDL."""

import pytest

from server.core.schema.replicated_mergetree import (
    replicated_mergetree_rewrite,
    resolve_replicated_mergetree,
)


@pytest.mark.parametrize(
    ("engine", "configured", "expected"),
    [
        (None, None, False),
        (None, False, False),
        (None, True, True),
        ("ReplacingMergeTree", None, False),
        ("SharedReplacingMergeTree", None, False),
        ("ReplicatedReplacingMergeTree", None, True),
        ("ReplicatedReplacingMergeTree", True, True),
    ],
)
def test_layout_selection(engine, configured, expected):
    assert resolve_replicated_mergetree(engine, configured) is expected


@pytest.mark.parametrize(
    ("engine", "configured"),
    [("ReplicatedReplacingMergeTree", False), ("ReplacingMergeTree", True), ("Memory", None)],
)
def test_invalid_layout_fails(engine, configured):
    with pytest.raises(ValueError):
        resolve_replicated_mergetree(engine, configured)


@pytest.mark.parametrize(
    "engine",
    ["MergeTree", "ReplacingMergeTree(version)", "AggregatingMergeTree", "SummingMergeTree(n)"],
)
def test_only_the_engine_name_changes(engine):
    head = "CREATE TABLE loom.t (n UInt64 COMMENT 'ENGINE = MergeTree')\nENGINE = "
    stmt = head + engine + " ORDER BY n"
    expected = head + "Replicated" + engine + " ORDER BY n"
    assert replicated_mergetree_rewrite(stmt) == expected
    assert replicated_mergetree_rewrite(expected) == expected
    keeper = head + "KeeperMap('/t') PRIMARY KEY n"
    assert replicated_mergetree_rewrite(keeper) == keeper
