"""SQL fragments and read helpers the code-plane readers share: batched
point reads, the search-scope and branch predicates, the test-path filter
and its Python twin, LIKE escaping, FixedString hash decoding.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

from server.code.domain.search_scope import SearchScope
from server.core.ch_params import chunks


def _batched(items: list[Any], size: int) -> list[list[Any]]:
    """An IN list split by item count and serialized UTF-8 size.

    Long compiler-qualified names can exceed the HTTP form-field limit even when
    the list stays within its item count. An oversized singleton stays whole;
    its reader must bind that value in parts.
    """
    return [part for i in range(0, len(items), size) for part in chunks(items[i : i + size])]


async def _gather_batched[T](
    items: list[Any],
    size: int,
    read: Callable[[list[Any]], Awaitable[list[T]]],
    *,
    limit: int = 4,
) -> list[list[T]]:
    """The batches of `_batched(items, size)` read together, at most `limit`
    in flight, results in batch order. For the keyed point reads a request
    makes — each batch a handful of granules — the wall is otherwise the
    number of batches times the round trip. Worker rounds keep their
    sequential loops; concurrency there is load."""
    batches = _batched(items, size)
    if len(batches) <= 1:
        return [await read(b) for b in batches]
    gate = asyncio.Semaphore(max(1, limit))

    async def one(b: list[Any]) -> list[T]:
        async with gate:
            return await read(b)

    return list(await asyncio.gather(*(one(b) for b in batches)))


def _scope_sql(scope: SearchScope | None) -> tuple[str, dict[str, Any]]:
    """`AND <pattern> AND <path filters>` for a leg's WHERE, or ("", {})."""
    if scope is None or not scope.constrained:
        return "", {}
    return scope.where_sql()


def _scope_path_sql(scope: SearchScope | None) -> tuple[str, dict[str, Any]]:
    """Path filters only (code.grep carries its own content predicate)."""
    if scope is None or not scope.has_path_filters:
        return "", {}
    conds, params = scope.path_conditions()
    return " ".join("AND " + c for c in conds), params


def _branch_predicate(branch: str) -> str:
    """The per-namespace branch predicate on `code_pr_history`: a row whose
    `target_branch` is filled must name the namespace's branch; a row with ''
    (not yet placed by the backfill) matches any branch. '' branch = no
    predicate. Rendered into the SQL text; `branch` binds as {branch:String}."""
    if not branch:
        return ""
    return "AND (target_branch = '' OR target_branch = {branch:String})"


# The state row that places a namespace's indexed head in the ledger's clock: value = the
# merge time (unix seconds) of the newest `code_pr_history` change the head contains,
# detail = the head it was resolved for (`server.code.app.index.history_bound`).
HISTORY_UNTIL_KEY = "history_until"


def _head_until() -> str:
    """The instant a namespace's ledger is read up to, as a scalar subquery: the
    `history_until` row while it names the current `git_head`, else the far future (no
    row, or a row resolved for another head, bounds nothing). It binds the statement's
    own {org:String} and {ns:String}."""
    until = f"state_key = '{HISTORY_UNTIL_KEY}'"
    return f"""(
                SELECT if(countIf({until}) = 1
                          AND anyIf(detail, {until}) = anyIf(state_value, state_key = 'git_head'),
                          toDateTime(toUInt32OrZero(anyIf(state_value, {until}))),
                          toDateTime('2100-01-01 00:00:00'))
                FROM loom.code_index_state FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}
                  AND state_key IN ('git_head', '{HISTORY_UNTIL_KEY}'))"""


def _head_bound(within_head: bool = True) -> str:
    """The predicate that keeps a `code_pr_history` read inside the namespace's indexed
    head: a change merged after the newest one the head contains does not contribute,
    whether the read ranks by history or names the change by its number, its merge
    commit or a window. It applies while the `history_until` row names the current
    `git_head`; with no row, or a row resolved for another head, the read is unbounded.
    `within_head=False` = no predicate, for a read whose purpose is the whole ledger.
    Rendered into the SQL text; it binds the statement's own {org:String} and
    {ns:String}."""
    if not within_head:
        return ""
    return f"AND merged_at <= {_head_until()}"


def _head_bound_having(within_head: bool = True) -> str:
    """`_head_bound` for a statement that groups by PR and names an aggregate
    `merged_at`: a WHERE would read the alias (the analyzer's code 184), so the bound
    is the HAVING on it."""
    return f"HAVING {_head_bound().removeprefix('AND ')}" if within_head else ""


def _pr_within_head(column: str = "pr_number", *, keyed: str = "") -> str:
    """`_head_bound` for a table that holds rows about a change and not its merge time
    (review comments, context packs, review briefs): a row whose PR the ledger records
    as merged after the indexed head is left out. A PR the ledger does not hold stays;
    a caller that has its merge commit asks the mirror
    (`server.code.app.index.history_bound.contains`). `column` is the table's PR-number
    column and `keyed` the statement's own parameter for one PR (`{pr:UInt32}`), which
    makes the ledger read a point read on its sort key; both are literals of the calling
    statement. Without `keyed` the ledger's `merged_at` index prunes the read to the
    changes after the head: none at the branch tip."""
    one = f" AND pr_number = {keyed}" if keyed else ""
    return f"""AND {column} NOT IN (
                SELECT pr_number FROM loom.code_pr_history FINAL
                WHERE org = {{org:String}} AND namespace = {{ns:String}}{one}
                  AND tombstoned_at IS NULL AND merged_at > {_head_until()})"""


def is_test_path(path: str) -> bool:
    """The Python twin of `skip_tests_sql` — the same files."""
    p = path or ""
    return (
        p.startswith("tests/")
        or "/tests/" in p
        or "/test/" in p
        or "_test." in p
        or ".test." in p
        or ".spec." in p
    )


def skip_tests_sql(col: str) -> str:
    """The SQL that keeps a read to source files — no `tests/` trees, no
    `*_test.*` / `*.test.*` /
    `*.spec.*` files. Prepend to a WHERE with a leading AND. The `_` of
    `_test.` is escaped: bare, LIKE reads it as any one character and drops
    `latest.cpp` or `src/test.py`, which `is_test_path` keeps."""
    return (
        f" AND NOT (startsWith({col}, 'tests/') OR {col} LIKE '%/tests/%'"
        f" OR {col} LIKE '%/test/%' OR {col} LIKE '%\\\\_test.%'"
        f" OR {col} LIKE '%.test.%' OR {col} LIKE '%.spec.%')"
    )


def like_contains(text: str) -> str:
    """The LIKE pattern that matches exactly the rows whose
    value contains `text` — `%`, `_` and the backslash in the text escaped so
    the gate is a substring test, not a wildcard one."""
    escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _hex(value: Any) -> str:
    """A FixedString(64) hash as hex text. The CH client hands FixedString
    back as bytes; str(bytes) is the repr "b'...'", which compares equal to
    itself and so hides the mistake until the value is shown. Decode, strip
    FixedString's NUL padding, never repr."""
    if isinstance(value, bytes | bytearray):
        return bytes(value).decode("ascii", errors="ignore").rstrip("\x00")
    return str(value or "").rstrip("\x00")
