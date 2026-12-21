"""The domain types of one code namespace, which `namespace.tune` drafts entity types
from: its live type definitions, each with how many definitions outside tests use it, and
those it chose read again by key
(docs/features/namespaces-and-sharing.md#drafts-from-code).

The candidates are read without FINAL, so a definition whose kind or path changed can be
listed from an older version; `confirmed` is the authoritative read, under FINAL by key,
of the few a draft names.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from itertools import batched
from typing import Any, Final

from server.code.store.index import CodeRepo
from server.code.store.index.edges import USE_COUNT_IDS_MAX

# not a setting: the candidates one repository contributes, which bounds the use-count
# statements a draft from code sends (25 a repository) and the memory it holds
CANDIDATES_MAX: Final = 20_000
# not a setting: the use-count statements of one repository in flight at once
_USE_READS: Final = 4


async def candidates(
    org: str,
    cns: str,
    *,
    kinds: Sequence[str],
    schema_kinds: Sequence[str],
    schema_paths: str,
    record_kinds: Sequence[str],
    excluded_paths: str,
) -> tuple[list[dict[str, Any]], bool]:
    """The live definitions of `kinds` in code namespace `cns` outside `excluded_paths`,
    each with `uses` (`CodeRepo.use_counts`), and whether `CANDIDATES_MAX` cut the list.
    Past the cut the schema types are kept first, then the records
    (`CodeRepo.type_candidates`)."""
    repo = CodeRepo()
    rows = await repo.type_candidates(
        org,
        cns,
        kinds=kinds,
        schema_kinds=schema_kinds,
        schema_paths=schema_paths,
        record_kinds=record_kinds,
        excluded_paths=excluded_paths,
        limit=CANDIDATES_MAX + 1,
    )
    cut = len(rows) > CANDIDATES_MAX
    rows = rows[:CANDIDATES_MAX]
    ids = [str(r["symbol_id"]) for r in rows]
    uses: dict[str, int] = {}
    for wave in batched(batched(ids, USE_COUNT_IDS_MAX), _USE_READS):
        counted = await asyncio.gather(
            *(repo.use_counts(org, cns, part, excluded_paths=excluded_paths) for part in wave)
        )
        for c in counted:
            uses.update(c)
    return [{**r, "uses": uses.get(str(r["symbol_id"]), 0)} for r in rows], cut


async def confirmed(
    org: str, cns: str, keys: Sequence[tuple[str, str]]
) -> dict[tuple[str, str], dict[str, Any]]:
    """(qualified name, symbol id) -> its live row now (`kind`, `path`, `doc`), for the
    keys of `keys` still live (`CodeRepo.type_rows_by_key`)."""
    if not keys:
        return {}
    rows = await CodeRepo().type_rows_by_key(org, cns, keys)
    return {(str(r["qualified_name"]), str(r["symbol_id"])): r for r in rows}
