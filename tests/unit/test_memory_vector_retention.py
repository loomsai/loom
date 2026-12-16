"""The retention window of `loom.memory_embeddings` reaches its vector copies in
`loom.memory_vectors`.

A defect these fail on: a search document that leaves at its window while its vector
copy stays in the index, a namespace override applied to one table and not the other,
an index graph moved to the warm volume, a TTL on the copy under the Postgres
authority (where the source table has none), and a retention target on the source
table with no twin on the index.
"""

from __future__ import annotations

from typing import Any

import pytest

from server.storage import retention_overrides


class _Settings:
    """Every retention and tiering setting 0 but those given."""

    def __init__(self, **values: Any) -> None:
        self.values = {"tiering_warm_volume_name": "warm", **values}

    def __getattr__(self, name: str) -> Any:
        return self.values.get(name, 0)


def _alters(settings_obj: Any, overrides: list[dict[str, Any]]) -> dict[str, str]:
    out = retention_overrides.compute_alters(settings_obj, namespace_overrides=overrides)
    return {target.table: sql for target, sql, _ in out}


def _clause(sql: str) -> str:
    return sql.split(" MODIFY TTL ", 1)[1]


@pytest.fixture(autouse=True)
def _clickhouse_authority(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)


def test_the_copies_take_the_documents_window_and_overrides() -> None:
    override = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}
    alters = _alters(_Settings(retention_memory_embeddings_days=30), [override])
    assert alters["loom.memory_vectors"] == (
        "ALTER TABLE loom.memory_vectors MODIFY TTL multiIf(org = 'o' AND namespace = 'n', "
        "created_at + INTERVAL 7 DAY, created_at + INTERVAL 30 DAY) DELETE"
    )
    # The same instants as the source rows.
    assert "created_at + INTERVAL 7 DAY" in _clause(alters["loom.memory_embeddings"])
    assert "created_at + INTERVAL 30 DAY" in _clause(alters["loom.memory_embeddings"])
    assert _alters(_Settings(), []).get("loom.memory_vectors") is None


def test_the_copies_are_never_tiered() -> None:
    warm = {"org": "o", "namespace": "n", "retention_days": 14, "warm_days": 7}
    alters = _alters(_Settings(tiering_memory_embeddings_warm_days=30), [warm])
    assert "TO VOLUME" not in alters["loom.memory_vectors"]
    assert "TO VOLUME" in alters["loom.memory_embeddings"]


def test_the_copies_get_no_ttl_under_postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    override = {"org": "o", "namespace": "n", "retention_days": 7, "warm_days": 0}
    alters = _alters(_Settings(retention_memory_embeddings_days=30), [override])
    assert "loom.memory_vectors" not in alters and "loom.memory_embeddings" not in alters


def test_every_search_document_target_has_its_index_twin() -> None:
    """The index copies `created_at` from its source row, so the two targets read the
    same column under the same setting."""
    by_table = {t.table: t for t in retention_overrides.TARGETS}
    source, twin = by_table["loom.memory_embeddings"], by_table["loom.memory_vectors"]
    assert source.ttl_column_expr == twin.ttl_column_expr == "created_at"
    settings_obj = _Settings(retention_memory_embeddings_days=11)
    assert source.retention_days(settings_obj) == twin.retention_days(settings_obj) == 11
    assert twin.warm_days(_Settings(tiering_memory_embeddings_warm_days=5)) == 0
