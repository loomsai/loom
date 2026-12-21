"""Migration files run in numeric-prefix order, not lexicographic order (`1030_x.sql`
follows `950_y.sql`), and no journal leaves a free number below its last except the
old ones pinned here."""

from __future__ import annotations

import re
from collections import Counter
from pathlib import Path

import pytest

from server.core.paths import MIGRATIONS_DIR, PG_MIGRATIONS_DIR, ROUTER_MIGRATIONS_DIR
from server.core.schema.journal import migration_order, sorted_migrations, through_target

# The free numbers in the ClickHouse journal's older files. Nothing takes them; a baseline
# squash that removes files adds their numbers here.
CLICKHOUSE_OLD_GAPS = {
    1,
    *range(3, 16),
    *range(46, 54),
    74,
    75,
    116,
    *range(125, 128),
    129,
    131,
    136,
    143,
    *range(145, 148),
}

# Numbers two merged Postgres files share. A merged file is never renamed: a deployed
# ledger that applied it refuses a build without its name (`pg_migrate.plan`). Both files
# apply, in the order of their names; nothing else may take a pinned number.
POSTGRES_MERGED_REPEATS = {117, 133}


def test_four_digit_prefix_sorts_after_three_digit() -> None:
    files = [
        Path("1030_namespace_retrieval_defaults.sql"),
        Path("220_a.sql"),
        Path("950_b.sql"),
        Path("1000_c.sql"),
    ]
    assert [p.name for p in sorted_migrations(files)] == [
        "220_a.sql",
        "950_b.sql",
        "1000_c.sql",
        "1030_namespace_retrieval_defaults.sql",
    ]


def test_same_prefix_falls_back_to_name() -> None:
    files = [Path("300_b.sql"), Path("300_a.sql")]
    assert [p.name for p in sorted_migrations(files)] == ["300_a.sql", "300_b.sql"]


def test_unprefixed_file_sorts_last() -> None:
    assert migration_order(Path("zzz.sql"))[0] > migration_order(Path("999_x.sql"))[0]


def test_tree_order_is_monotonic() -> None:
    tree = sorted_migrations(MIGRATIONS_DIR.glob("*.sql"))
    nums = [migration_order(p)[0] for p in tree]
    assert nums == sorted(nums)


def test_target_compares_numbers_not_names() -> None:
    files = sorted_migrations(
        [Path("990_a.sql"), Path("1000_b.sql"), Path("1030_c.sql"), Path("014_d.sql")]
    )
    assert [p.name for p in through_target(files, 1000)] == ["014_d.sql", "990_a.sql", "1000_b.sql"]
    assert [p.name for p in through_target(files, 14)] == ["014_d.sql"]
    assert through_target([Path("zzz.sql")], 10**6) == []


@pytest.mark.parametrize(
    "directory, old_gaps, merged_repeats",
    [
        (PG_MIGRATIONS_DIR, {0}, POSTGRES_MERGED_REPEATS),
        (ROUTER_MIGRATIONS_DIR, {0}, set()),
        (MIGRATIONS_DIR, CLICKHOUSE_OLD_GAPS, set()),
    ],
    ids=["postgres", "router", "clickhouse"],
)
def test_journals_leave_no_new_gap(
    directory: Path, old_gaps: set[int], merged_repeats: set[int]
) -> None:
    """No number repeats except a pinned pair of merged files, and no number below a
    journal's last is free except the pinned old ones
    (docs/development/migrations.md#numbering)."""
    numbers = []
    for p in directory.glob("*.sql"):
        # 3 digits, or 4 from 1000 up: 0163_x.sql is refused.
        m = re.fullmatch(r"(\d{3}|[1-9]\d{3})_\w+\.sql", p.name)
        assert m, f"misnamed: {p.name}"
        numbers.append(int(m.group(1)))
    renumber = (
        "take the number one above the highest on current origin/main; of two open pull "
        "requests with one number, the one that merges second renumbers; a backport to "
        "release/X.Y carries no migration (docs/development/migrations.md#numbering)"
    )
    counts = Counter(numbers)
    repeated = sorted(n for n, count in counts.items() if count > 1 and n not in merged_repeats)
    assert not repeated, f"{directory.name} repeats {repeated}: {renumber}"
    assert all(counts[n] == 2 for n in merged_repeats), (
        f"{directory.name}: a pinned repeat is two merged files, no more and no fewer"
    )
    new_gaps = sorted(set(range(max(numbers))) - set(numbers) - old_gaps)
    taken = sorted(old_gaps & set(numbers))
    assert not new_gaps, (
        f"{directory.name} leaves free {new_gaps}: {renumber}; a baseline squash adds the "
        "numbers it frees to the pinned set"
    )
    assert not taken, f"{directory.name} takes the old free numbers {taken}: {renumber}"
