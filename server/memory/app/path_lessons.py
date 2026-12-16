"""The memories a code answer carries for the files it returns: each file's pre-edit rows
(`memory.for_file`'s listing: the rows that name the file and the rows linked to code in
it), merged across the files and cut to a shared token cap. Query matches follow
constraints and pins across all selected files; ties retain path and listing order.
Read only; it
records no served row (a code-plane annotation is not a memory recall, `served_reads`).

A row reaches a file as it reaches the pre-edit block: through a link to code in it, or
by naming its path (`for_file._FILE_MATCH`), never by another directory's file of the same
name. Each file reads memory.for_file's 50-row ceiling, over the namespaces of one read
ranked as memory.for_file ranks them (constraint, pinned, confidence, newest)."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict
from collections.abc import Sequence
from datetime import datetime
from typing import Any, NamedTuple

from server.code.domain.anchor import local_name
from server.memory.api.models_for_file import MemoryForFileInput
from server.memory.app.code_link_reads import inputs_now, relocated
from server.memory.app.code_plane_reads import PER_PATH_ROWS
from server.memory.app.for_file import CHARS_PER_TOKEN, listing_rows, value_text
from server.memory.domain import code_change
from server.memory.domain.decision_schema import CONSTRAINT_TAG, is_whole_row
from server.memory.domain.files import names_file
from server.memory.domain.lemmatize import snowball_stem_tokens
from server.memory.domain.recall import query_tokens
from server.memory.domain.use_guidance import UseGuidance, at_code_state
from server.memory.store import code_links
from server.observability import degradations

logger = logging.getLogger(__name__)


def _excerpt(hit: dict[str, Any]) -> str | None:
    """Keep the whole fact; a cut condition or source reference cannot be trusted."""
    return None if hit.get("value_truncated") else " ".join(value_text(hit).split())


def _tokens(lesson: dict[str, Any]) -> int:
    """The row's wire cost: its serialized JSON at 4 characters a token."""
    return len(json.dumps(lesson, ensure_ascii=False)) // CHARS_PER_TOKEN + 1


def _held_back(hit: dict[str, Any]) -> dict[str, Any]:
    """`hit` as an answer from a branch its links were not checked against shows it. Trunk's
    check vouches for no code there: a row it found `fresh` or `moved` reads `unknown`,
    with no commit or place of that check, and guidance that rests on no clean link state.
    A problem trunk found (`code_change.DEMOTED`) still asks for a check, and a row with
    no link in the file has no verdict to hold back."""
    out = dict(hit)
    if _vouched(str(hit.get("code_state") or "")):
        out |= {
            "code_state": code_change.UNCHECKED,
            "code_rev": "",
            "code_changed_since": "",
            "code_moved": [],
        }
    if guidance := hit.get("use_guidance"):
        served = UseGuidance.model_validate(guidance)
        if _vouched(served.freshness.code):
            out["use_guidance"] = at_code_state(served, code_change.UNCHECKED).model_dump()
    return out


def _vouched(state: str) -> bool:
    """`state` says a check found the code as the memory describes it, there or moved."""
    return state in code_change.STATE_RANK and state not in code_change.DEMOTED


def _lesson(hit: dict[str, Any], path: str, *, unchecked: bool = False) -> dict[str, Any] | None:
    """The row as a lesson, or None when its source value is incomplete. `unchecked`: the
    answer is from a branch the row's links were not checked against (`_held_back`)."""
    excerpt = _excerpt(hit)
    if excerpt is None:
        return None
    if unchecked:
        hit = _held_back(hit)
    state = str(hit.get("code_state") or "")
    if not state and names_file(excerpt):
        state = code_change.UNLINKED  # it says where code is, with no comparison to show
    lesson: dict[str, Any] = {
        "path": path,
        "memory_key": str(hit["memory_key"]),
        "namespace": str(hit["namespace"]),
        "excerpt": excerpt,
        "code_state": state,
    }
    if hit.get("code_rev"):
        lesson["rev"] = str(hit["code_rev"])[:12]
    if state and isinstance(first := hit.get("created_at"), datetime):
        lesson["first_written"] = first.date().isoformat()
    if hit.get("code_changed_since"):
        lesson["changed_since"] = str(hit["code_changed_since"])
    if hit.get("code_moved"):
        # a code link's non-empty fields: the row is served within a token cap
        lesson["code_moved"] = [{k: v for k, v in m.items() if v} for m in hit["code_moved"]]
    if hit.get("supersedes_key"):
        lesson["supersedes_key"] = str(hit["supersedes_key"])
    guidance = hit.get("use_guidance")
    if guidance and _guidance_matches_code(guidance, lesson["code_state"]):
        lesson["use_guidance"] = guidance
    return lesson


def _guidance_matches_code(guidance: Any, code_state: str) -> bool:
    if code_state not in code_change.DEMOTED:
        return True
    freshness = guidance.get("freshness", {}) if isinstance(guidance, dict) else guidance.freshness
    state = freshness.get("code") if isinstance(freshness, dict) else freshness.code
    return state == code_state


class Lessons(NamedTuple):
    """The rows served and how many file lessons were left out (memory.for_file lists them)."""

    rows: list[dict[str, Any]]
    left_out: int = 0


class SourceSpans(NamedTuple):
    """Retained revisions and unscoped lines or windows in a source answer."""

    unscoped: dict[str, set[int]]
    revisions: dict[str, set[str]]
    windows: dict[str, list[tuple[int, int]]] | None = None

    def excludes(self, path: str, checked_commit: str, start: int, end: int) -> bool:
        revisions = self.revisions.get(path)
        if revisions is None:
            return True
        if not checked_commit or revisions != {checked_commit}:
            return False
        lines = self.unscoped.get(path, set())
        if not lines:
            return True
        return 0 < start <= end and all(line > 0 and not start <= line <= end for line in lines)

    def overlaps_window(self, path: str, checked_commit: str, start: int, end: int) -> bool:
        return (
            self.windows is not None
            and bool(checked_commit)
            and self.revisions.get(path) == {checked_commit}
            and 0 < start <= end
            and any(first <= end and start <= last for first, last in self.windows.get(path, ()))
        )


async def paths_with_matched_links(
    org: str,
    namespaces: Sequence[str],
    trunk_ns: str,
    paths: Sequence[str],
    symbols: dict[str, set[str]],
    source: SourceSpans,
    *,
    timeout_s: float,
) -> set[str]:
    """Files with a visible, current lesson for the returned source."""
    until = time.monotonic() + timeout_s
    revisions = [
        (path, next(iter(commits)))
        for path in paths
        if path in symbols
        and len(commits := source.revisions.get(path, set())) == 1
        and "" not in commits
    ]
    links = await code_links.path_hint_links(org, namespaces, trunk_ns, revisions, until=until)
    matches = [
        link
        for link in links
        if local_name(link["qualified_name"], path := link["path"]) in symbols[path]
        or source.overlaps_window(
            path, link["checked_commit"], link["start_line"], link["end_line"]
        )
    ]
    if not matches:
        return set()
    candidates = sorted({(link["namespace"], link["mid"]) for link in matches})
    heads = await code_links.path_hint_heads(org, candidates, until=until)
    hashes = {(head["namespace"], head["mid"]): inputs_now(org, head) for head in heads}
    return {
        link["path"]
        for link in matches
        if hashes.get((link["namespace"], link["mid"])) == link["inputs_hash"]
    }


def _ordered_candidates(
    candidates: list[tuple[str, dict[str, Any]]], query: str
) -> list[tuple[str, dict[str, Any]]]:
    """Rank the shared budget's candidates; ties retain path and listing order."""
    terms = set(snowball_stem_tokens(query_tokens(query)))
    if not terms:
        return candidates

    def rank(candidate: tuple[str, dict[str, Any]]) -> tuple[bool, bool, int]:
        hit = candidate[1]
        words = snowball_stem_tokens(query_tokens(value_text(hit)))
        return (
            CONSTRAINT_TAG not in (hit.get("tags") or []),
            not hit.get("pinned"),
            -len(terms.intersection(words)),
        )

    return sorted(candidates, key=rank)


def _excludes_other_symbol(hit: dict[str, Any], path: str, symbols: set[str]) -> bool:
    if hit.get("pinned") or is_whole_row(hit.get("memory_type", ""), hit.get("tags") or []):
        return False
    return _outside_scope(hit.get("code_symbols", []), path, symbols)


def _outside_scope(names: Sequence[str], path: str, symbols: set[str]) -> bool:
    anchors = [local_name(name, path) for name in names]
    # A chunk can hold a nested declaration without naming it as its own scope.
    return bool(anchors) and all(
        name
        and not any(
            name == scope or name.startswith(scope + ".") or scope.startswith(name + ".")
            for scope in symbols
        )
        for name in anchors
    )


def _focused_paths(
    candidates: list[tuple[str, dict[str, Any]]],
    matched_symbols: dict[str, set[str]],
    superseded: set[str],
) -> set[str]:
    """Focus a file only where the read found a whole lesson for a matched symbol."""
    return {
        path
        for path, hit in candidates
        if (symbols := matched_symbols.get(path))
        and str(hit.get("memory_id")) not in superseded
        and not hit.get("value_truncated")
        and any(name and local_name(name, path) in symbols for name in hit.get("code_symbols", []))
    }


async def _confirmed_omissions(
    org: str,
    trunk_ns: str,
    candidates: list[tuple[str, dict[str, Any]]],
    symbols: dict[str, set[str]],
    focused: set[str],
    timeout_s: float | None,
    source: SourceSpans | None,
) -> set[tuple[str, str]]:
    """Path reads miss pending links. Check only the rows being considered for omission."""
    omitted = {
        (path, mid)
        for path, hit in candidates
        if path in focused
        and (mid := str(hit.get("memory_id") or ""))
        and _excludes_other_symbol(hit, path, symbols[path])
    }
    if not omitted or not trunk_ns or (timeout_s is not None and timeout_s <= 0):
        return set()
    try:
        async with asyncio.timeout(timeout_s):
            links = await code_links.for_memories(org, sorted({mid for _, mid in omitted}))
    except Exception as error:  # noqa: BLE001 — without confirmation, keep the lessons
        logger.debug("Scope check unavailable for code lessons: %s", type(error).__name__)
        return set()
    resolved: dict[tuple[str, str], list[str]] = defaultdict(list)
    uncertain: set[str] = set()
    for link in links:
        if link["code_namespace"] != trunk_ns:
            continue
        if not link["complete"] or link["state"] not in code_change.LOCATED:
            uncertain.add(link["memory_id"])
        elif source is not None and not source.excludes(
            link["path"], link["checked_commit"], link["start_line"], link["end_line"]
        ):
            uncertain.add(link["memory_id"])
        else:
            resolved[(link["path"], link["memory_id"])].append(link["qualified_name"])
    return {
        (path, mid)
        for path, mid in omitted
        if mid not in uncertain
        and _outside_scope(resolved.get((path, mid), []), path, symbols[path])
    }


async def lessons_for_paths(
    org: str,
    namespaces: Sequence[str],
    trunk_ns: str,
    paths: Sequence[str],
    *,
    token_budget: int,
    timeout_s: float | None = None,
    cut_noted: bool = False,
    query: str = "",
    matched_symbols: dict[str, set[str]] | None = None,
    source: SourceSpans | None = None,
    unchecked: bool = False,
) -> Lessons:
    """The live memories of `namespaces` (each already checked readable) that name or are
    linked to code in `paths`, in path order, then each file's memory.for_file order (past
    two caller namespaces, each pair's rows after the pair before), each once, within
    `token_budget` estimated tokens of serialized rows. A row that another row read here
    supersedes is never served: the newer row names the first one it replaces in
    `supersedes_key`, and `memory.for_file` shows them. Each row: `path`, `memory_key`,
    `namespace`, `excerpt`, `code_state`: the worst state of its links to code in the file
    (`fresh`, `moved`, or `changed`, `unresolved` or `missing` when that code differs from
    what the memory was written against), `unlinked` for a row with no link whose text
    names a file by its path, '' for one that names the file only in `files`; `rev`, the
    first 12 characters of the commit that link was anchored at, for a linked row;
    `first_written`, the day a row with a code state was first written;
    `changed_since`, the commit that put its code in a `changed`, `unresolved` or `missing`
    state, when one is known; `code_moved`, its links to code in the file that is now at
    another path or symbol than the row was written against, when there are any; and
    `supersedes_key`, the key of the older row it replaces, when the conflict check linked
    one. `timeout_s` bounds the file reads together;
    failed or unfinished reads leave the completed files' rows intact. A failed read is
    named in `degraded`, and so is one `timeout_s` cut when `cut_noted`. A nonempty `query`
    ranks matching excerpts after constraints and pins across the selected paths,
    preserving path and listing order on ties. Uncapped grep and read answers focus
    lessons on the returned source. Search focuses a file when a matched definition has a
    complete lesson. File-wide or uncertain links, decisions, constraints and pins
    remain eligible. `unchecked`: the answer is from a branch the links were not checked
    against, so a row trunk's check found `fresh` or `moved` reads `unknown`, carries no
    `rev`, `changed_since` or `code_moved`, and gets no positive guidance (`_held_back`)."""
    if not namespaces or not paths:
        return Lessons([])
    started = asyncio.get_running_loop().time()
    # memory.for_file takes two extra namespaces and follows code links only into the
    # trunk an extra one names: each read names the trunk and two caller namespaces.
    own = [ns for ns in namespaces if ns != trunk_ns] or [trunk_ns]
    groups = [own[i : i + 2] for i in range(0, len(own), 2)]
    reads = [
        MemoryForFileInput(
            org=org,
            namespace=group[0],
            path=p,
            top_k=PER_PATH_ROWS,
            extra_namespaces=([trunk_ns] if trunk_ns else []) + group[1:],
        )
        for p in paths
        for group in groups
    ]
    windows = source if source is not None and source.windows is not None else None
    per_read = await _read_paths(
        reads, timeout_s, cut_noted=cut_noted, include_source_links=windows is not None
    )
    # every row a row read here replaces, whichever file or read it came from
    superseded = {i for hits, _ in per_read for h in hits for i in h.get("supersedes_ids") or []}
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    left: set[tuple[str, str]] = set()
    spent = 0
    candidates = [
        (inp.path, hit)
        for inp, (hits, _skipped) in zip(reads, per_read, strict=True)
        for hit in hits
    ]
    symbols = (matched_symbols or {}) if not token_budget else {}
    focused = (
        set(symbols) if source is not None else _focused_paths(candidates, symbols, superseded)
    )
    remaining = (
        None if timeout_s is None else timeout_s - (asyncio.get_running_loop().time() - started)
    )
    omitted = (
        await _confirmed_omissions(org, trunk_ns, candidates, symbols, focused, remaining, source)
        if windows is None
        else set()
    )
    for path, hit in _ordered_candidates(candidates, query):
        key = (str(hit["namespace"]), str(hit["memory_key"]))
        if key in seen:
            continue
        if (path, str(hit.get("memory_id") or "")) in omitted:
            left.add(key)
            continue
        stale = str(hit.get("memory_id")) in superseded
        lesson = None if stale else _source_lesson(hit, path, windows, unchecked=unchecked)
        cost = _tokens(lesson) if lesson else 0
        if lesson is None or (
            token_budget and spent + cost > token_budget
        ):  # a shorter row may still fit
            left.add(key)
            continue
        seen.add(key)
        out.append(lesson)
        spent += cost
    return Lessons(out, len(left - seen))


def _source_lesson(
    hit: dict[str, Any], path: str, windows: SourceSpans | None, *, unchecked: bool = False
) -> dict[str, Any] | None:
    links = hit.get("source_links", [])
    if windows is None or not (links or hit.get("code_state")):
        return _lesson(hit, path, unchecked=unchecked)
    matching = [
        link
        for link in links
        if link["complete"]
        and link["state"] in code_change.LOCATED
        and link["path"] == path
        and windows.overlaps_window(
            path, link["checked_commit"], link["start_line"], link["end_line"]
        )
    ]
    if matching:
        return _lesson(
            hit
            | {
                "code_state": code_change.worst([link["state"] for link in matching]),
                "code_changed_since": code_change.worst_commit(matching),
                "code_rev": code_change.anchored_commit(matching),
                "code_moved": [link.model_dump() for link in relocated(matching)],
            },
            path,
            unchecked=unchecked,
        )
    if hit.get("pinned") or is_whole_row(hit.get("memory_type", ""), hit.get("tags") or []):
        return _lesson(
            hit
            | {
                "code_state": "unresolved",
                "code_changed_since": "",
                "code_rev": "",
                "code_moved": [],
            },
            path,
            unchecked=unchecked,
        )
    return None


async def _read_paths(
    reads: Sequence[MemoryForFileInput],
    timeout_s: float | None,
    *,
    cut_noted: bool = False,
    include_source_links: bool = False,
) -> list[tuple[list[dict[str, Any]], bool]]:
    """Keep completed file reads when another fails or runs past the shared bound. A
    failed read is noted, and so are unfinished ones when `cut_noted`."""
    tasks = [
        asyncio.create_task(
            listing_rows(inp, include_source_links=True)
            if include_source_links
            else listing_rows(inp)
        )
        for inp in reads
    ]
    try:
        done, _ = await asyncio.wait(tasks, timeout=timeout_s)
        for task in done:
            if not task.cancelled() and (e := task.exception()) is not None:
                degradations.partial("code_lessons", "file_lessons_dropped", e)
        if cut_noted and len(done) < len(tasks):
            degradations.partial("code_lessons", "file_lessons_dropped", "TimeoutError")
        return [
            task.result()
            if task in done and not task.cancelled() and task.exception() is None
            else ([], True)
            for task in tasks
        ]
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
