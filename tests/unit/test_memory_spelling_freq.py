"""The spelling roll-up's refresh view and the statements Python runs over it agree:
the same rows (the default read set), the same words and the same identity, so a
late-row fold or a rebuild writes the counts the view would have written."""

from __future__ import annotations

import re

from server.memory.domain import spelling_rollup_sql
from server.memory.domain.memory_types import excluded_from_unfiltered_search
from server.memory.domain.query_spelling import (
    MIN_WORD_LEN,
    ROLLUP_WORD_PATTERN,
    WORD_PATTERN,
    spelling_candidates,
)
from server.memory.domain.temporal_sql import SERVED_STATUSES
from tests.unit.schema_ddl import ddl

_IDENTITY = "(toString(agent), user_id, session_id, toString(scope), memory_key)"


def _view_select() -> str:
    """The view's SELECT over the rows, without its sentinel arm."""
    return ddl("memory_spelling_freq_refresh").split("UNION ALL", 1)[0]


def _quoted(sql: str, prefix: str) -> list[str]:
    m = re.search(re.escape(prefix) + r" \(([^)]*)\)", sql)
    assert m, prefix
    return re.findall(r"'([^']*)'", m.group(1))


def test_the_view_counts_the_default_read_set() -> None:
    view = _view_select()
    assert _quoted(view, "status IN") == list(SERVED_STATUSES)
    assert _quoted(view, "memory_type NOT IN") == excluded_from_unfiltered_search()
    assert "(embedding_dim > 0) AND (tombstoned_at IS NULL)" in view


def test_the_python_fold_counts_the_same_rows_words_and_identity() -> None:
    fold = spelling_rollup_sql.fold_sql("org = {org:String}")
    assert _quoted(fold, "status IN") == list(SERVED_STATUSES)
    assert _quoted(fold, "memory_type NOT IN") == excluded_from_unfiltered_search()
    assert "embedding_dim > 0 AND tombstoned_at IS NULL" in fold
    view = _view_select()
    # Both write the pattern as an SQL literal, its backslashes doubled.
    literal = "'" + ROLLUP_WORD_PATTERN.replace("\\", "\\\\") + "'"
    for sql in (view, fold):
        assert f"extractAll(content_excerpt, {literal})" in sql
        assert "lower(spelling) AS word" in sql
        assert f"uniqCombinedState(14)({_IDENTITY})" in " ".join(sql.split())
    # A fold reads each key at its latest version; the view reads new rows as they land.
    assert "FROM loom.memory_embeddings FINAL" in fold
    assert fold.lstrip().startswith(
        "INSERT INTO loom.memory_spelling_freq (org, namespace, word, spelling, rows_state, ts_hwm)"
    )


def test_a_rebuild_folds_a_namespace_in_ranges_of_its_sort_key() -> None:
    # A range is cut at every SLICE_ROWS / SAMPLE_EVERY-th sampled key, so it holds about
    # SLICE_ROWS rows, and a statement reads only the granules of its range.
    step = spelling_rollup_sql.SLICE_ROWS // spelling_rollup_sql.SAMPLE_EVERY
    key = {"agent": "a", "user_id": "-", "session_id": "-"}
    sample = [{"namespace": "large", **key, "memory_key": f"k{i:04}"} for i in range(2 * step)]
    folds = spelling_rollup_sql.fold_slices("o", ["small", "large"], sample)
    upto = {"slice_upto_0": "a", "slice_upto_1": "-", "slice_upto_2": "-"}
    after = {"slice_after_0": "a", "slice_after_1": "-", "slice_after_2": "-"}
    first, last = f"k{step - 1:04}", f"k{2 * step - 1:04}"
    assert [p for _, p in folds] == [
        {"ns": "small", "slice_org": "o"},
        {"ns": "large", "slice_org": "o", **upto, "slice_upto_3": first},
        {
            "ns": "large",
            "slice_org": "o",
            **after,
            "slice_after_3": first,
            **upto,
            "slice_upto_3": last,
        },
        {"ns": "large", "slice_org": "o", **after, "slice_after_3": last},
    ]
    sql = " ".join(folds[2][0].split())
    assert "FROM loom.memory_embeddings FINAL" in sql
    assert (
        "WHERE namespace = {ns:String} AND org = {slice_org:String} AND (agent > "
        "{slice_after_0:String} OR (agent = {slice_after_0:String} AND (user_id >"
    ) in sql
    assert "memory_key <= {slice_upto_3:String}" in sql
    # Every version of a row shares the range's columns, which follow the org and the
    # namespace in the table's sort key, so FINAL in a range is exact.
    order = ddl("memory_embeddings").split("ORDER BY (", 1)[1].split(")", 1)[0].split(", ")
    assert order[:2] == ["org", "namespace"]
    assert [c for c in order if c in spelling_rollup_sql.SLICE_KEY] == [
        *spelling_rollup_sql.SLICE_KEY
    ]
    assert set(order) - set(spelling_rollup_sql.SLICE_KEY) == {
        "org",
        "namespace",
        "scope",
        "embedding_model",
    }


def test_the_sample_holds_every_row_a_fold_reads_in_key_order() -> None:
    sample = spelling_rollup_sql.SAMPLE_SQL
    # Every version and status: a fold reads them all under FINAL.
    assert "FINAL" not in sample and spelling_rollup_sql._ROWS not in sample
    # Picked by the key, so every version of a picked row, in the order the cuts follow.
    assert "cityHash64(agent, user_id, session_id, memory_key) % {every:UInt64} = 0" in sample
    assert sample.endswith(" ORDER BY namespace, agent, user_id, session_id, memory_key")


def test_the_table_is_read_by_key_in_small_granules() -> None:
    table = ddl("memory_spelling_freq")
    assert "ENGINE = AggregatingMergeTree\nORDER BY (org, namespace, word, spelling)\n" in table
    assert "PARTITION BY" not in table
    assert "index_granularity = 32" in table
    assert "AggregateFunction(uniqCombined(14), Tuple(" in table


def test_the_rollup_words_are_the_words_a_lookup_asks_about() -> None:
    text = "Run DataLakeCatalog, PREWHERE and What; not DATA_DIR, json2, x_json or a3b ab Json"
    words = re.findall(WORD_PATTERN, text)
    asked = {w for w in words if len(w) >= MIN_WORD_LEN and w.isalpha()}
    assert set(re.findall(ROLLUP_WORD_PATTERN, text, re.ASCII)) == asked
    assert asked == {"DataLakeCatalog", "PREWHERE", "What", "Json"}
    # Every word a lookup can ask about is a lowercase roll-up word.
    for w in words:
        for token in spelling_candidates(w, max_words=1):
            assert re.fullmatch(ROLLUP_WORD_PATTERN, token, re.ASCII)
