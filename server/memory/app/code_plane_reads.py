"""Memory reads the code plane serves from: the memories linked to a symbol card, the
decisions that govern a set of files or a drafted document's scope, the directories a
user's memories name and the undecided decisions read back from merged PRs. The
statements are `server.memory.store.code_plane_reads`, `server.memory.store.code_links`
and those of `memory.for_file`."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import Any, NamedTuple, cast

from server.code.domain.anchor import Definition, bare_name, local_name
from server.code.domain.declaration import fingerprint_version
from server.code.domain.draft_doc import Scope
from server.code.domain.extract import bounded_parse
from server.core.background import gather_or_cancel
from server.core.hashing import hash_text
from server.identity.app.request_scope import request_narrowed
from server.identity.domain.read_scope import ReadFilters
from server.llm import endpoint_posture
from server.memory.domain import memory_stage, pr_block_select, record_kinds
from server.memory.domain.code_change import LOCATED, relocation, worst
from server.memory.domain.decision_schema import CONSTRAINT_TAG
from server.memory.store import code_links as links_store
from server.memory.store import code_plane_reads as reads
from server.memory.store import records
from server.memory.store.code_links import LinkRow
from server.observability import degradations
from server.settings import settings


async def lesson_namespaces(org: str, code_namespace: str, extra: Sequence[str]) -> list[str]:
    """Whose linked memories a code read shows: the namespaces the call names (over MCP
    the caller's memory home by default) and the repository's trunk code namespace (its
    team rules), each only when the caller may read it; with no caller, the deployment's
    default namespace. Readable alone is not shown."""
    from server.auth.context import current_auth
    from server.code.app.memory_links import trunk_namespace
    from server.memory.app.code_link_reads import readable_namespaces
    from server.settings import settings

    own = [settings.default_namespace] if current_auth() is None else []
    candidates = [*own, *extra, trunk_namespace(org, code_namespace) or code_namespace]
    names = list(dict.fromkeys(n for n in candidates if n))
    seen = await readable_namespaces(org, set(names))
    shown = [ns for ns in names if ns in seen]
    for ns in shown:  # the read's answer may quote their memories
        endpoint_posture.note_quoted(org, ns, records=None)
    return shown


def _named(qualified_name: str, defs: list[Definition]) -> list[Definition]:
    """The definitions among `defs` (one file's) that `qualified_name`, in either tier's
    form, names: the same name, else the longest name inside its module it ends with
    (the tiers may name the module differently). Namespace and enclosing type count."""
    q = qualified_name.replace("::", ".")
    same = [d for d in defs if d.qualified_name.replace("::", ".") == q]
    if same:
        return same
    ends = [
        (len(local), d)
        for d in defs
        if q == (local := local_name(d.qualified_name, d.path)) or q.endswith("." + local)
    ]
    best = max((n for n, _ in ends), default=0)
    return [d for n, d in ends if n == best]


def _could_name_symbol(link: LinkRow, name: str) -> bool:
    # Keep anchors and former names for branches that still have them. The
    # source check below decides which qualified identity the link matches.
    return (
        bare_name(link["qualified_name"]) == name
        or bare_name(link["anchored_name"]) == name
        or any(bare_name(former["name"]) == name for former in link["former"])
    )


async def lessons_for_symbol(
    org: str,
    code_namespace: str,
    *,
    qualified_name: str,
    paths: Sequence[str],
    namespaces: Sequence[str],
    limit: int = 3,
    fresh_at_commit: str = "",
) -> list[dict[str, Any]]:
    """The served memories of `namespaces` linked to this symbol, current ones first,
    each with the state of the symbol's code on the branch read, `rev` (the first 12
    characters of the commit its link was anchored at), `first_written` (the day it was
    first written) and `code_moved` when the read found that code at another path or
    symbol than the memory was written against (`_moved_here`).
    `fresh_at_commit` restricts the answer to lessons confirmed fresh at that revision.
    Otherwise an unreadable branch uses trunk's state."""
    from server.code.app import memory_links as code
    from server.memory.app.code_link_reads import current_links, inputs_now, readable_namespaces
    from server.memory.app.for_file import current_file_rows, guided_file_rows

    if not namespaces:
        return []
    trunk = code.trunk_namespace(org, code_namespace) or code_namespace
    stored, head = await asyncio.gather(
        links_store.for_paths(
            org, [trunk], list(paths), include_former=True, namespaces=list(namespaces)
        ),
        code.indexed_head(org, code_namespace),
    )
    if fresh_at_commit and head != fresh_at_commit:
        return []
    name = bare_name(qualified_name)
    candidates = [
        a
        for a in stored
        if a["state"] != "pending" and a["qualified_name"] and _could_name_symbol(a, name)
    ]
    if not candidates:
        return []
    links = await current_links(org, candidates)
    if not links:
        return []
    trunk_only: frozenset[str] = frozenset()
    here = await _definitions_at(org, code_namespace, head, paths, qualified_name)
    if here is None:
        if fresh_at_commit:
            return []
        matched = _as_trunk_has_it(links, qualified_name)
        trunk_only = frozenset(a["memory_id"] for a, _, _ in matched)
    else:
        matched = _matched(
            links, here, on_trunk=code_namespace == trunk, require_fingerprint=bool(fresh_at_commit)
        )
    if fresh_at_commit:
        matched = [entry for entry in matched if entry[1] == "fresh"]
    # a memory's state is that of its first matched link, as the ranking below reads it
    states: dict[str, str] = {}
    for a, state, _ in matched:
        states.setdefault(a["memory_id"], state)
    served = await reads.served_excerpts(
        org,
        namespaces,
        [links_store.linked_memory(a) for a, _, _ in matched],
        limit=limit,
        changed=[mid for mid, state in states.items() if state == "changed"],
    )
    served, _dropped = await current_file_rows(org, served)
    rows = {str(r["mid"]): r for r in served}
    # a place in the trunk repository is named only to a caller who may read it
    names_trunk = any(relocation({**a, "state": state}) for a, state, _ in matched) and bool(
        await readable_namespaces(org, {trunk})
    )
    out: dict[str, tuple[tuple[Any, ...], dict[str, Any], dict[str, Any]]] = {}
    local_code_changes: set[str] = set()
    for a, state, suggestion in matched:
        row = rows.get(a["memory_id"])
        if row is None or row["mid"] in out:
            continue
        if inputs_now(org, row | {"sha": hash_text(row["content_sha256"])}) != a["inputs_hash"]:
            continue
        if state == "changed":
            local_code_changes.add(a["memory_id"])
        rank = (state == "changed", not row.get("pinned"), -float(row.get("confidence") or 0))
        lesson: dict[str, Any] = {
            "memory_key": str(row["memory_key"]),
            "namespace": str(row["namespace"]),
            # A pinned idea's lesson prints the option alone.
            "excerpt": memory_stage.decided_value(str(row["excerpt"])),
            "code_state": state,  # as recorded; `unchecked` below holds back the guidance
            "rev": str(a.get("anchored_commit") or "")[:12],
            "first_written": str(row.get("created_at") or "")[:10],
            "changed_since": a["changed_since"] if state == "changed" else "",
            "suggestion": suggestion,
        }
        if names_trunk and (moved := _moved_here(a, state, here)):
            lesson["code_moved"] = moved
        out[row["mid"]] = (rank, row, lesson)
    ranked = sorted(out.values(), key=lambda x: x[0])[:limit]
    await guided_file_rows(
        org,
        [row for _, row, _ in ranked],
        local_code_changes=local_code_changes,
        unchecked=trunk_only,  # the branch's files were not read: trunk's check is not theirs
    )
    return fit_symbol_lessons(
        [lesson | {"use_guidance": row["use_guidance"].model_dump()} for _, row, lesson in ranked]
    )


def _moved_here(
    a: LinkRow, state: str, here: dict[tuple[str, str], Definition] | None
) -> list[dict[str, Any]]:
    """Link `a`, in `state` on the branch read, as a lesson's `code_moved`: a code link's
    non-empty fields, when the code is where trunk has it now under another path or
    symbol than the memory was written against; the lines are the branch's own where its
    files were read (`here`). [] for a branch that still has the code under an earlier
    name: its text names what the branch has."""
    from server.memory.app.code_link_reads import relocated

    now = here.get((a["path"], a["qualified_name"])) if here is not None else None
    if here is not None and now is None:
        return []
    link: dict[str, Any] = {
        **a,
        "state": state,
        "changed_since": a["changed_since"] if state == "changed" else "",
    }
    if now is not None:
        link |= {"start_line": now.start_line, "end_line": now.end_line}
    return [moved.model_dump(exclude_defaults=True) for moved in relocated([link])]


def fit_symbol_lessons(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Keep whole lesson rows within the configured aggregate budget."""
    budget = settings.code_result_lessons_tokens
    if not budget:
        return rows
    kept: list[dict[str, Any]] = []
    spent = 0
    for lesson in rows:
        cost = len(json.dumps(lesson, ensure_ascii=False)) // 4 + 1
        if spent + cost <= budget:
            kept.append(lesson)
            spent += cost
    return kept


# Each path's read keeps this many rows.
# not a setting: memory.for_file's own `top_k` ceiling (`le` on its input; a test pins it)
PER_PATH_ROWS = 50


class DecisionRows(NamedTuple):
    """What `decisions_for_paths` read: the rows it serves, the rows the cap left out,
    how many paths' reads reached PER_PATH_ROWS (more rows may match there), how many
    paths' code-links reads failed (rows reached only by a link are missing there),
    whether the caller was refused the trunk namespace (nothing was read), and whether
    the request is narrowed to one user or session, whose rows the read cannot keep to
    (nothing was read)."""

    served: list[dict[str, Any]]
    left_out: list[dict[str, Any]]
    paths_full: int = 0
    links_skipped: int = 0
    refused: bool = False
    narrowed: bool = False


async def decisions_for_paths(
    org: str,
    trunk_ns: str,
    paths: Sequence[str],
    *,
    limit: int,
    first: Callable[[dict[str, Any]], bool] | None = None,
) -> DecisionRows:
    """The live (active or conflicted) decision and constraint rows of the trunk code
    namespace `trunk_ns` whose `files[]` or code links touch `paths`, at most `limit`
    served and the rest left out. The rows `first` admits rank ahead, then constraints,
    then pinned rows, then by confidence. Each is a `memory.for_file` hit with its
    `memory_id`, `code_state` the worst over its links on every path,
    `code_changed_since` the commit of that state, `code_rev` the commit the link in that
    state was anchored at, `code_moved` its relocated links and `links` its links on every
    path, `found_on` the paths whose read returned it, in the order given, `line` (the
    pre-edit block's line, the value cut) and `text` (the value as that read holds it:
    cut at its ceiling when `value_truncated`). Each path's read keeps its
    top PER_PATH_ROWS rows. `narrowed`, and nothing read (no grant, memory row or link),
    for a request narrowed to one user or session or whose scope does not resolve: the
    row statements bind no user or session. `refused`, and nothing read, when the caller
    may not read `trunk_ns`."""
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app.code_link_reads import readable_namespaces
    from server.memory.app.for_file import listing_line, listing_rows, value_text

    if not trunk_ns or not paths:
        return DecisionRows([], [])
    if request_narrowed():
        return DecisionRows([], [], narrowed=True)
    if trunk_ns not in await readable_namespaces(org, {trunk_ns}):
        return DecisionRows([], [], refused=True)
    unique = list(dict.fromkeys(paths))
    # One pre-edit read per path. The read follows code links only into the trunk an
    # extra namespace names, so the trunk is named there too (it is not read twice).
    per_path = await asyncio.gather(
        *(
            listing_rows(
                MemoryForFileInput(
                    org=org,
                    namespace=trunk_ns,
                    path=p,
                    top_k=PER_PATH_ROWS,
                    extra_namespaces=[trunk_ns],
                ),
                whole_only=True,
            )
            for p in unique
        )
    )
    rows: dict[str, dict[str, Any]] = {}  # by memory_id: one row found on several paths
    for path, (hits, _skipped) in zip(unique, per_path, strict=True):
        for hit in hits:
            row = rows.setdefault(hit["memory_id"], hit)
            row.setdefault("found_on", []).append(path)
            if worst([row["code_state"], hit["code_state"]]) != row["code_state"]:
                row["code_state"] = hit["code_state"]
                row["code_changed_since"] = hit.get("code_changed_since", "")
                row["code_rev"] = hit.get("code_rev", "")
            if row is not hit:
                row["code_moved"] = [*row.get("code_moved", []), *hit.get("code_moved", [])]
                row["links"] = [*row.get("links", []), *hit.get("links", [])]
    found = [r | {"line": listing_line(r), "text": value_text(r)} for r in rows.values()]
    found.sort(
        key=lambda r: (
            first is not None and not first(r),
            CONSTRAINT_TAG not in r["tags"],
            not r["pinned"],
            -r["confidence"],
        )
    )
    return DecisionRows(
        found[:limit],
        found[limit:],
        paths_full=sum(1 for hits, _ in per_path if len(hits) >= PER_PATH_ROWS),
        links_skipped=sum(1 for _, skipped in per_path if skipped),
    )


@dataclass(frozen=True, slots=True)
class ScopeDecision:
    key: str
    record: dict[str, Any]  # the key's active record, parsed


@dataclass(frozen=True, slots=True)
class ScopeDecisions:
    """The decisions a drafted document of a scope lists and counts."""

    # One a key, newest row first: decided, neither refuted nor set aside, and its active
    # record's writer holds a live, team-scoped, not sensitive row at the key.
    listed: tuple[ScopeDecision, ...]
    # Keys holding an undecided, team-scoped, not sensitive decision row neither refuted
    # nor set aside; never cut.
    undecided: int
    # The decided read reached its limit, so older decided decisions were not read.
    truncated: bool


async def decisions_in_scope(org: str, trunk: str, *, scope: Scope, limit: int) -> ScopeDecisions:
    """The decisions of the trunk code namespace `trunk` that name a file of `scope` and
    that the team still pursues, as a public document may show them: the decided ones with
    their active record's text, and a count of the undecided ones. The two are separate
    reads, so neither cuts the other."""
    from server.memory.app.decisions import parse_record_json
    from server.memory.app.for_file import current_file_rows

    path, exact, prefix = scope.path, scope.exact, scope.prefix
    decided, undecided = await gather_or_cancel(
        reads.scope_decided(org, trunk, path=path, exact=exact, prefix=prefix, limit=limit),
        reads.scope_undecided_count(org, trunk, path=path, exact=exact, prefix=prefix),
    )
    rows = cast(list[dict[str, Any]], decided)
    read = len(rows)
    # Under the Postgres authority, current_file_rows merges each head it keeps at the row's
    # version; the statement's rules run again on the merged row so the two never disagree.
    rows, _gone = await current_file_rows(org, rows)
    by_key: dict[str, list[pr_block_select.KeyRowFacts]] = {}
    for r in rows:
        facts = pr_block_select.KeyRowFacts(
            str(r["memory_key"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            tuple(r["tags"]),
            str(r["sensitivity"]),
            tuple(r["files"]),
            live=True,  # the statement read only live rows; current_file_rows kept it live
        )
        if (
            pr_block_select.private_reason(facts) is None
            and memory_stage.row_stage(r) == "decided"
            and not record_kinds.state_value(str(r["memory_type"]), r["tags"])
        ):
            by_key.setdefault(facts.memory_key, []).append(facts)
    found = await records.active_decision_records(org, trunk, list(by_key)) if by_key else []
    # Two active records at a key: the newest, as decision.get serves it.
    active = {
        rec.memory_key: rec for rec in sorted(found, key=lambda x: (x.created_at, x.record_id))
    }
    listed = tuple(
        ScopeDecision(key, parse_record_json(active[key].record_json))
        for key, facts in by_key.items()
        if key in active
        and pr_block_select.served_privacy(pr_block_select.writer_row(active[key].identity, facts))
        is None
    )
    return ScopeDecisions(listed, cast(int, undecided), truncated=read >= limit)


async def _definitions_at(
    org: str, code_namespace: str, head: str, paths: Sequence[str], qualified_name: str
) -> dict[tuple[str, str], Definition] | None:
    """The definitions `qualified_name` names in `paths` at `head`, by identity; None
    where the files cannot be read here: no git mirror holding `head` (LOOM_GIT_HISTORY=none,
    a host still cloning or fetching it, a PR head it lacks), one that fails, or a read and
    parse slower than `memory_code_plane_parse_timeout_s`."""
    from server.code.app import memory_links as code
    from server.code.app.index import gitrepo

    named = bare_name(qualified_name)
    unique = list(dict.fromkeys(paths))
    files: list[code.FileAt | None] | None
    try:
        if len(unique) == 1:
            files = await _parse_link_source(
                code.parsed_link_path(org, code_namespace, head, unique[0], named=named)
            )
        else:
            if not await code.mirror_here(org, code_namespace, head):
                return None
            files = await _parse_link_source(
                code.parsed_link_paths(org, code_namespace, head, unique, named=named)
            )
    except (gitrepo.GitError, code.ParseFailed, TimeoutError) as e:
        # served as trunk has it: a read or parse that failed, or ran past its fixed bound
        degradations.partial("code_lessons", "branch_code_state_unread", e)
        return None
    if files is None:
        return None
    here: dict[tuple[str, str], Definition] = {}
    for f in files:
        for d in _named(qualified_name, f.defs if f else []):
            here.setdefault((d.path, d.qualified_name), d)
    return here


async def _parse_link_source[T](read: Awaitable[T]) -> T:
    # A parse waiting behind another one gives up with this read (its threads copy this).
    seconds = settings.memory_code_plane_parse_timeout_s
    lock_wait = bounded_parse.LockWait(seconds)
    token = bounded_parse.LOCK_WAIT.set(lock_wait)
    try:
        result = await asyncio.wait_for(read, seconds)
    finally:
        bounded_parse.LOCK_WAIT.reset(token)
    if lock_wait.gave_up:
        raise TimeoutError
    return result


def _matched(
    links: list[LinkRow],
    here: dict[tuple[str, str], Definition],
    *,
    on_trunk: bool,
    require_fingerprint: bool,
) -> list[tuple[LinkRow, str, str]]:
    """(link, code state, suggestion) of each link whose definition the branch has."""
    out = []
    for a in links:
        # where trunk has it now, where it was before a move (latest first), or where the
        # memory was anchored: a branch may have any of trunk's renames, or none
        current = here.get((a["path"], a["qualified_name"]))
        anchored = here.get((a["anchored_path"], a["anchored_name"]))
        was = None if current else _former_here(a, here)
        now = current or (was[0] if was else None) or anchored
        if now is None:
            continue  # another symbol of the file, or code this branch does not have
        state = _lesson_state(
            a,
            now,
            at_current=now is current,
            at_anchor=now is anchored,
            on_trunk=on_trunk,
            baseline=was[1] if was else "",
            require_fingerprint=require_fingerprint,
        )
        # `current` serves a correction only for trunk's checked code: the branch must have it
        judged = state == "changed" and now.body_hash == a["checked_hash"]
        out.append((a, state, a["suggestion"] if judged else ""))
    return out


def _as_trunk_has_it(links: list[LinkRow], qualified_name: str) -> list[tuple[LinkRow, str, str]]:
    """(link, code state, suggestion) of each link to the symbol, as trunk's last check
    left it: what is served where the branch's own files cannot be read. A link trunk
    lost is left out, since nothing here shows the code exists."""
    live = [a for a in links if a["state"] in LOCATED]
    defs = [
        Definition(a["path"], a["qualified_name"], bare_name(a["qualified_name"])) for a in live
    ]
    named = {(d.path, d.qualified_name) for d in _named(qualified_name, defs)}
    out = []
    for a in live:
        if (a["path"], a["qualified_name"]) in named:
            out.append((a, a["state"], a["suggestion"] if a["state"] == "changed" else ""))
    return out


def _former_here(
    a: LinkRow, here: dict[tuple[str, str], Definition]
) -> tuple[Definition, str] | None:
    """The definition at the latest former identity of `a` the read found, with the
    baseline the link had there."""
    for f in reversed(a["former"]):
        if (d := here.get((f["path"], f["name"]))) is not None:
            return d, f["hash"]
    return None


def _lesson_state(
    a: LinkRow,
    now: Definition,
    *,
    at_current: bool,
    at_anchor: bool,
    on_trunk: bool,
    require_fingerprint: bool = False,
    baseline: str = "",
) -> str:
    """The code state of link `a` for the definition `now` a read found it at: where
    trunk has it now (`at_current`), where it was before a move (with the `baseline` it
    had there), or where the memory was written against (`at_anchor`).
    A verified read needs a comparison under the current fingerprint rules."""
    stored = a["state"] if a["state"] in ("changed", "moved") else "fresh"
    if a["carried"] and not at_anchor:
        return "changed"  # a renamed class carried it: what surrounds it is not the original
    if a["fingerprint_version"] != fingerprint_version():
        return "unresolved" if require_fingerprint else stored
    if require_fingerprint and not now.body_hash:
        return "unresolved"
    if (
        on_trunk
        and at_current
        and now.body_hash == a["checked_hash"]
        and (not require_fingerprint or a["state"] in LOCATED)
    ):
        return stored  # trunk's definition as the worker last checked it
    # compare with the baseline; a branch that still has the code under its anchored
    # name may also match the anchored text
    linked = {a["body_hash"], baseline}
    if at_anchor:
        linked.add(a["anchored_hash"])
    linked.discard("")
    if require_fingerprint and not linked:
        return "unresolved"
    if linked and now.body_hash and now.body_hash not in linked:
        return "changed"
    return "moved" if on_trunk and a["state"] == "moved" else "fresh"


async def user_file_dirs(
    org: str, user_id: str, namespaces: Sequence[str] | None, *, scope: ReadFilters
) -> list[str]:
    """The parent directories of the files the user's live memories in
    `namespaces` (None: every namespace) and inside `scope` name, in path order,
    each once."""
    dirs: dict[str, None] = {}
    for f in await reads.user_file_paths(org, user_id, namespaces, scope=scope):
        dirs.setdefault(f.rsplit("/", 1)[0] if "/" in f else f, None)
    return list(dirs)


async def undecided_pr_decisions(pairs: Sequence[tuple[str, str]]) -> dict[tuple[str, str], int]:
    """Per (org, trunk) with any, the live undecided decisions read back from merged PRs:
    the repository card's Review count."""
    return await reads.undecided_pr_decisions(pairs)
