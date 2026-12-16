"""The code side of run.intent: what a run's change touches in the index, who calls it,
and which of its files changed on trunk since the run's base.

The tasks plane reads the index only through these two functions: a plane outside code
holds no `CodeRepo`. The caller has checked that the principal reads `code_ns`
(`readable_repo_namespace`), and bounds both reads with its own deadline.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from server.code.app.groups import org_groups
from server.code.app.index.commit_coverage import commit_coverage
from server.code.app.index.mirrors import history_dir
from server.code.app.repo_scope import namespace_repo_tag, readable_repo_namespace
from server.code.app.symbol.diff import _parse_unified_diff_full
from server.code.app.symbol.edges import callers_depth1
from server.code.app.symbol.impact import diff_touch
from server.code.app.symbol.resolve import walk_ids
from server.code.domain.index.repos import repo_for_namespace
from server.code.domain.time_window import iso_z
from server.code.store.index import CodeRepo
from server.core.ch_params import chunks
from server.core.datetimes import naive_utc_now_seconds, to_naive_utc
from server.settings import settings

# The trunk changes one call answers.
TRUNK_LIMIT = 20  # not a setting: the answer's bound


@dataclass(frozen=True, slots=True)
class Radius:
    # (qualified_name, definition path): what the change touches, at most `name_limit`;
    # path "" for a declared name the index does not hold
    touched: list[tuple[str, str]]
    # (repo_id, caller path, qualified_name it calls), at most `caller_limit`
    callers: list[tuple[str, str, str]]
    # True when a caller read reached its limit: the callers are a floor
    capped: bool


async def intent_radius(
    org: str,
    code_ns: str,
    paths: Sequence[str],
    symbols: Sequence[str],
    diff: str,
    *,
    caller_limit: int,
    name_limit: int,
    excluded: Callable[[str], bool],
) -> Radius:
    """The definitions `diff` touches in `paths` and the declared `symbols`, with their
    definition paths, the first `name_limit` names, and their direct callers in `code_ns`
    and in the members of each repository group holding it that the caller reads, at
    most `caller_limit` in all. A member's callers are of the same qualified names
    resolved in that member, keyed by its repository. A definition in a file `excluded`
    matches is left out before the caller read, so its callers never take part of the
    limit: such a file of `paths` or of the diff is read as if the diff did not name it,
    and a declared name defined only in such files is not returned."""
    repo = CodeRepo()
    # Each name's definition path, the first read, and the ids its callers are read by.
    touched: dict[str, str] = {}
    ids_of: dict[str, list[str]] = {}
    if diff:
        hunks = _parse_unified_diff_full(diff)[0]
        skip = frozenset(p for p in [*paths, *hunks] if excluded(p))
        touch = await diff_touch(repo, org, code_ns, list(paths), diff, None, exclude_paths=skip)
        for r in touch.touched_rows:
            if name := str(r["qualified_name"]):
                touched.setdefault(name, str(r["path"]))
                ids_of.setdefault(name, []).extend(walk_ids(r))
    if symbols:
        ids = await repo.symbol_ids_for_names(org, code_ns, list(symbols))
        found = await repo.symbols_by_ids(
            org, code_ns, [i for n in symbols for i in ids.get(n, [])]
        )
        where = {str(r["symbol_id"]): str(r["path"]) for r in found}
        for name in symbols:
            kept = [i for i in ids.get(name, []) if not (where.get(i) and excluded(where[i]))]
            if ids.get(name) and not kept:
                continue
            touched.setdefault(name, next((where[i] for i in kept if where.get(i)), ""))
            ids_of.setdefault(name, []).extend(kept)
    names = list(touched)[:name_limit]
    seed = list(dict.fromkeys(i for name in names for i in ids_of.get(name, ())))
    # The members' reads need none of the run's own: under the caller's deadline a late
    # read loses the whole radius, so neither waits for the other.
    (callers, capped), (theirs, cut) = await asyncio.gather(
        _callers(repo, org, code_ns, seed, caller_limit),
        _group_callers(repo, org, code_ns, names, caller_limit),
    )
    callers, capped = callers + theirs, capped or cut
    if len(callers) > caller_limit:
        callers, capped = callers[:caller_limit], True
    return Radius([(name, touched[name]) for name in names], callers, capped)


async def _callers(
    repo: CodeRepo, org: str, ns: str, seed: list[str], limit: int
) -> tuple[list[tuple[str, str, str]], bool]:
    """`seed`'s direct callers in `ns` as (repo_id, caller path, called name), one a
    (path, name)."""
    repo_id = namespace_repo_tag(org, ns).removeprefix("repo:")
    if not repo_id or not seed:
        return [], False
    rows, capped = await callers_depth1(repo, org, ns, seed, read_limit=limit)
    out = dict.fromkeys(
        (repo_id, str(r["path"]), str(r["to_qualified_name"]))
        for r in rows
        if r.get("path") and r.get("to_qualified_name")
    )
    return list(out), capped


async def _group_callers(
    repo: CodeRepo, org: str, code_ns: str, names: list[str], limit: int
) -> tuple[list[tuple[str, str, str]], bool]:
    """`names`' direct callers in the other members of the groups holding `code_ns` that
    the caller reads, each member's of its own definitions of the names, in member
    order."""
    if not names:
        return [], False
    members = await _member_namespaces(org, code_ns)
    done = await asyncio.gather(*(_member_callers(repo, org, m, names, limit) for m in members))
    return [c for rows, _ in done for c in rows], any(cut for _, cut in done)


async def _member_namespaces(org: str, code_ns: str) -> list[str]:
    """The trunk namespaces of the other repositories in the groups holding `code_ns`
    that the caller reads, in group then member order."""
    members = dict.fromkeys(
        m for g in await org_groups(org) if code_ns in g.members for m in g.members if m != code_ns
    )
    readable = await asyncio.gather(*(readable_repo_namespace(org, m) for m in members))
    return [ns for ns in dict.fromkeys(readable) if ns and ns != code_ns]


async def _member_callers(
    repo: CodeRepo, org: str, ns: str, names: list[str], limit: int
) -> tuple[list[tuple[str, str, str]], bool]:
    ids = await repo.symbol_ids_for_names(org, ns, names)
    return await _callers(repo, org, ns, [i for n in names for i in ids.get(n, [])], limit)


async def trunk_changes(
    org: str, code_ns: str, base_commit: str, paths: Sequence[str], *, limit: int = TRUNK_LIMIT
) -> list[dict[str, Any]]:
    """The files of `paths` that changed on trunk since `base_commit`, as
    `{path, pr_number, merged_at}`. With PR history on and the base a merge commit in the
    ledger, the PRs merged after it that touch them, the newest PR first; otherwise the
    files the mirror shows changed between the base and the indexed head, in the order
    of `paths` and with `pr_number` 0; with neither, none."""
    if not paths or not base_commit:
        return []
    repo = CodeRepo()
    if settings.code_pr_history_enabled:
        landed = await repo.newest_merge_among(org, code_ns, [base_commit])
        if landed:
            # Merge times are whole seconds: one past the base leaves out its own PR.
            after = to_naive_utc(datetime.fromtimestamp(landed + 1, UTC))
            before = naive_utc_now_seconds()
            # The paths can outgrow one bound field: each slice reads its newest `limit`
            # PRs, so the newest `limit` of all are among them.
            reads = await asyncio.gather(
                *(
                    repo.prs_touching_in_window(
                        org, code_ns, paths=part, dirs=[], before=before, after=after, limit=limit
                    )
                    for part in chunks(list(paths))
                )
            )
            return _ledger_changes([r for rows in reads for r in rows], paths, limit)
    git_dir, gap = await history_dir(repo_for_namespace(org, code_ns), clone=False)
    if not git_dir:
        return []
    git_head = await repo.get_state(org, code_ns, "git_head")
    coverage = await commit_coverage(git_dir, base_commit, git_head, [], list(paths), gap)
    return [
        {"path": p, "pr_number": 0, "merged_at": ""}
        for p in coverage["paths_changed_overlap"][:limit]
    ]


def _ledger_changes(
    rows: list[dict[str, Any]], paths: Sequence[str], limit: int
) -> list[dict[str, Any]]:
    """One entry per (PR, asked path it touched), the newest PR first. A PR read by two
    slices of the paths is listed once."""
    prs = {int(r["pr_number"]): r for r in rows}
    newest = sorted(prs.items(), key=lambda kv: (kv[1]["merged_at"], kv[0]), reverse=True)
    asked = set(paths)
    out: list[dict[str, Any]] = []
    for number, r in newest:
        when = iso_z(to_naive_utc(r["merged_at"]))
        out += [
            {"path": path, "pr_number": number, "merged_at": when}
            for path in dict.fromkeys(r.get("files") or ())
            if path in asked
        ]
    return out[:limit]
