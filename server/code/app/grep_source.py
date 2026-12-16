"""Replace unmappable summaries with verified retained source for exact grep."""

from __future__ import annotations

import asyncio
import logging
from io import StringIO
from typing import Any

from server.code.api.models_read import CodeReadRange
from server.code.app.read import fill_verified_ranges
from server.code.app.spans import code_span, span_attrs
from server.code.domain.deadline import Budget
from server.code.domain.definition_header import (
    DEFINITION_HEADER_SCAN_LINES,
    DOCSTRING_MAX_LINES,
    PYTHON_SUFFIXES,
    DefinitionHeader,
    python_definition_header,
    shown_header_lines,
)
from server.code.domain.symbol_body import complete_source_span, retained_source_lines
from server.code.store.index import CodeRepo
from server.observability import degradations

logger = logging.getLogger(__name__)


ContextSource = dict[str, dict[str, str | None]]
CompleteContexts = frozenset[tuple[str, int]]
GREP_MATCH_TEXT_CHARS = 300
# A page budgets four docstrings at the excerpt cap for its added header lines.
GREP_HEADER_PAGE_LINES = 4 * DOCSTRING_MAX_LINES
# A shorter run of docstring lines is shown: its mark and the window it splits cost more.
_DOCSTRING_CUT_MIN_LINES = 3


def match_revisions(
    matches: list[dict[str, Any]], commits: dict[tuple[str, int], str]
) -> dict[str, str]:
    """Use a path's revision only when every returned hit agrees."""
    revisions: dict[str, str] = {}
    for hit in matches:
        path = str(hit["path"])
        commit = commits.get((path, int(hit["line"])), "")
        if revisions.setdefault(path, commit) != commit:
            revisions[path] = ""
    return {path: commit for path, commit in revisions.items() if commit}


def _complete_excerpt(hit: dict[str, Any], line: int, window: range) -> range:
    end = hit.get("scope_end_line")
    if (
        not hit.get("scope")
        or hit.get("scope_start_line") != line
        or not isinstance(end, int)
        or not window.stop <= end < line + len(window)
    ):
        return window
    return range(end + 1 - len(window), end + 1)


def _retains_window(source: dict[str, str | None], window: range) -> bool:
    last = window.stop - 1
    return source.get(str(last)) is not None and all(
        (source.get(str(line)) or "").endswith("\n") for line in range(window.start, last)
    )


def _centered_window(line: int, radius: int) -> range:
    return range(max(1, line - radius), line + radius + 1)


async def verify_complete_contexts(
    repo: CodeRepo,
    org: str,
    ns: str,
    chunks: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    commits: dict[tuple[str, int], str],
    radius: int,
    budget: Budget | None,
) -> CompleteContexts:
    """Only the parser's current extent can confirm the end of a split declaration."""
    candidates = {}
    for hit in matches:
        path, line = str(hit["path"]), int(hit["line"])
        window = _centered_window(line, radius)
        if (commit := commits.get((path, line))) and _complete_excerpt(hit, line, window) != window:
            candidates[path, str(hit["scope"]), line, commit] = hit["scope_end_line"]
    if not candidates:
        return frozenset()
    scopes = {(path, scope) for path, scope, _, _ in candidates}
    ids = sorted(
        {
            str(sid)
            for chunk in chunks
            if (str(chunk["path"]), str(chunk.get("scope") or "")) in scopes
            for sid in (chunk.get("symbol_ids") or [])
            if sid
        }
    )
    if not ids or len(ids) > 500 or (budget is not None and budget.left_ms() <= 0):
        return frozenset()
    try:
        async with asyncio.timeout(None if budget is None else budget.left_ms() / 1000):
            rows = await repo.symbol_spans_by_ids(org, ns, ids, source_only=True)
    except Exception as exc:  # noqa: BLE001 — keep centered excerpts if the optional lookup fails
        degradations.partial("code_index", "declaration_extents_unread", exc)
        logger.debug("grep declaration extent lookup failed: %s", type(exc).__name__)
        return frozenset()
    ends: dict[tuple[str, str, int, str], set[int]] = {}
    for row in rows:
        key = (
            str(row["path"]),
            str(row["qualified_name"]),
            int(row["start_line"]),
            str(row["extent_commit"]).rstrip("\0"),
        )
        ends.setdefault(key, set()).add(int(row["end_line"]))
    return frozenset((key[0], key[2]) for key, end in candidates.items() if ends.get(key) == {end})


def _wanted_lines(
    matches: list[dict[str, Any]],
    radius: int,
    *,
    complete_contexts: CompleteContexts,
    source: ContextSource | None = None,
    include_incomplete_preferred: bool = False,
) -> dict[str, set[int]]:
    wanted: dict[str, set[int]] = {}
    for hit in matches:
        line = int(hit["line"])
        path = str(hit["path"])
        window = _centered_window(line, radius)
        if (path, line) in complete_contexts and (
            complete := _complete_excerpt(hit, line, window)
        ) != window:
            if source is not None and _retains_window(source.get(path, {}), complete):
                window = complete
            elif source is None or include_incomplete_preferred:
                window = range(window.start, complete.stop)
        wanted.setdefault(path, set()).update(window)
    return wanted


def _python_definitions(matches: list[dict[str, Any]]) -> dict[tuple[str, int], tuple[int, int]]:
    """Each Python definition holding a hit, in match order, keyed by (path, first line).

    The value is the last line read for its header and its first hit's offset from the
    first line.
    """
    spans: dict[tuple[str, int], tuple[int, int]] = {}
    for hit in matches:
        path, start, end = str(hit["path"]), hit.get("scope_start_line"), hit.get("scope_end_line")
        if (
            hit.get("scope")
            and path.endswith(PYTHON_SUFFIXES)
            and isinstance(start, int)
            and isinstance(end, int)
            and 0 < start <= int(hit["line"]) <= end
        ):
            key, offset = (path, start), int(hit["line"]) - start
            last = min(end, start + DEFINITION_HEADER_SCAN_LINES - 1)
            spans[key] = last, min(offset, spans.get(key, (last, offset))[1])
    return spans


def _header_lines(source: ContextSource, path: str, start: int, last: int) -> list[str]:
    """A definition's verified lines from its first, up to one that is not held."""
    retained = source.get(path, {})
    lines: list[str] = []
    for line in range(start, last + 1):
        text = retained.get(str(line))
        if text is None:
            break
        lines.append(text)
    return lines


def _indent(text: str) -> int:
    return len(text) - len(text.lstrip())


def _hit_header(lines: list[str], hit: int, scan: int) -> DefinitionHeader | None:
    """The header a hit sits under, when a definition's first lines show that it does.

    `hit` is the hit's offset in the definition and `scan` the lines a whole read holds.
    Definitions that share a name, as a property's getter and setter do, can share one
    span: the lines must run to the hit and stay indented under the first one.
    """
    header = python_definition_header(lines)
    if header is None or len(lines) < min(hit, scan):
        return None
    body = (
        text
        for text in lines[header.end : hit]
        if text.strip() and not text.lstrip().startswith("#")
    )
    return header if all(_indent(text) > _indent(lines[0]) for text in body) else None


def _header_layout(
    header: DefinitionHeader, start: int, read: int, shown: set[int]
) -> tuple[set[int], list[dict[str, int]]]:
    """The lines a header adds to a page showing `shown`, and the docstring runs left out.

    `read` counts the lines read from `start`. A run whose end was not read has no
    `end_line`.
    """
    head, tail = shown_header_lines(header)
    added = {start + offset for offset in (*head, *tail)} - shown
    if not header.closed and header.end == header.signature:
        return added, []  # the lines stop at the signature: no docstring is known
    cuts: list[dict[str, int]] = []
    line, stop = start + head.stop, start + (tail.start if header.closed else read)
    while line < stop:
        if line in shown:
            line += 1
            continue
        first = line
        while line < stop and line not in shown:
            line += 1
        if line - first < _DOCSTRING_CUT_MIN_LINES and (header.closed or line < stop):
            added.update(range(first, line))
        else:
            cuts.append({"start_line": first, "end_line": line - 1})
    if not header.closed:
        # The docstring's end was not read: the last run has no known end.
        if cuts and cuts[-1]["end_line"] == stop - 1:
            del cuts[-1]["end_line"]
        else:
            cuts.append({"start_line": stop})
    return added, cuts


def _unread_headers(
    source: ContextSource, matches: list[dict[str, Any]], wanted: dict[str, set[int]]
) -> dict[str, set[int]]:
    """Lines to read, beyond `wanted`, for the headers this page can still show.

    Definitions are taken in match order against the page's line budget: a header the
    source holds costs the lines it adds, and one to be read a docstring at the cap.
    """
    budget = GREP_HEADER_PAGE_LINES
    unread: dict[str, set[int]] = {}
    for (path, start), (last, hit) in _python_definitions(matches).items():
        lines = _header_lines(source, path, start, last)
        scan = last - start + 1
        header = _hit_header(lines, hit, scan)
        shown = wanted.get(path, set())
        if header is not None and (header.closed or len(lines) == scan):
            cost = len(_header_layout(header, start, len(lines), shown)[0])
            if cost <= budget:
                budget -= cost
        elif len(lines) < scan and budget > 0:
            budget -= DOCSTRING_MAX_LINES
            unread.setdefault(path, set()).update(set(range(start, last + 1)) - shown)
    return unread


def _show_headers(
    source: ContextSource, matches: list[dict[str, Any]], wanted: dict[str, set[int]]
) -> dict[tuple[str, int], dict[str, int]]:
    """Add each definition's signature and docstring to the page within its line budget.

    A header whose lines the source does not hold is not shown. Returns the docstring
    lines left out, keyed by the path and line shown before them.
    """
    cuts: dict[tuple[str, int], dict[str, int]] = {}
    budget = GREP_HEADER_PAGE_LINES
    for (path, start), (last, hit) in _python_definitions(matches).items():
        lines = _header_lines(source, path, start, last)
        header = _hit_header(lines, hit, last - start + 1)
        if header is None:
            continue
        shown = wanted.setdefault(path, set())
        added, left_out = _header_layout(header, start, len(lines), shown)
        if len(added) > budget:
            continue
        budget -= len(added)
        shown |= added
        for cut in left_out:
            cuts[path, cut["start_line"] - 1] = cut
    return cuts


def match_window_source(
    source: ContextSource,
    matches: list[dict[str, Any]],
    radius: int,
    *,
    complete_contexts: CompleteContexts = frozenset(),
) -> ContextSource:
    """The lines of `source` inside the match windows of `matches`."""
    wanted = _wanted_lines(matches, radius, complete_contexts=complete_contexts)
    return {
        path: {key: text for key, text in lines.items() if int(key) in wanted.get(path, ())}
        for path, lines in source.items()
    }


def collect_contexts(
    chunks: list[dict[str, Any]],
    matches: list[dict[str, Any]],
    radius: int,
    max_chars: int,
    *,
    match_commits: dict[tuple[str, int], str],
    complete_contexts: CompleteContexts = frozenset(),
    header_hits: list[dict[str, Any]] | None = None,
) -> ContextSource:
    """Keep context at each path's verified match revision, with omissions marked.

    `header_hits` names the served hits whose definitions also keep their first lines.
    """
    wanted = _wanted_lines(matches, radius, complete_contexts=complete_contexts)
    for (path, start), (last, _) in _python_definitions(header_hits or []).items():
        wanted.setdefault(path, set()).update(range(start, last + 1))
    revisions = match_revisions(matches, match_commits)
    by_path: ContextSource = {
        path: {str(line): None for line in lines}
        for path, lines in wanted.items()
        if path not in revisions
    }
    other_revisions: dict[str, set[str]] = {}
    scanned = 0
    for chunk in chunks:
        path = str(chunk["path"])
        scanned += len(str(chunk.get("content") or ""))
        if scanned > max_chars:
            break
        if path not in revisions or (lines := retained_source_lines(chunk)) is None:
            continue
        commit = str(chunk.get("indexed_commit") or "").rstrip("\0")
        if commit != revisions[path]:
            start = int(chunk["start_line"])
            other_revisions.setdefault(path, set()).update(
                str(line) for line in wanted[path].intersection(range(start, start + len(lines)))
            )
            continue
        source = by_path.setdefault(path, {})
        for line, text in enumerate(lines, int(chunk["start_line"])):
            if line in wanted[path]:
                key = str(line)
                if source.setdefault(key, text) != text:
                    source[key] = None
    for path, keys in other_revisions.items():
        source = by_path.setdefault(path, {})
        for key in keys:
            source.setdefault(key, None)
    return by_path


def page_contexts(
    source: ContextSource,
    matches: list[dict[str, Any]],
    radius: int,
    *,
    complete_contexts: CompleteContexts = frozenset(),
    headers: bool = False,
) -> dict[str, Any]:
    """Render only this page's windows from retained lines that agree.

    With `headers`, a window also covers the signature and docstring of each Python
    definition a hit sits in, and names the docstring lines it leaves out.
    """
    wanted = _wanted_lines(matches, radius, complete_contexts=complete_contexts, source=source)
    cuts = _show_headers(source, matches, wanted) if headers else {}
    partial = False
    contexts: list[dict[str, Any]] = []
    for path, lines in wanted.items():
        retained = source.get(path, {})
        window: list[str] = []
        start = previous = 0
        for line in sorted(lines):
            key = str(line)
            text = retained.get(key)
            if text is None and key in retained:
                partial = True
            if window and (text is None or line != previous + 1 or not window[-1].endswith("\n")):
                contexts.append(
                    {
                        "path": path,
                        "start_line": start,
                        "end_line": previous,
                        "text": "".join(window),
                    }
                )
                window = []
            if text is not None:
                if not window:
                    start = line
                window.append(text)
                previous = line
        if window:
            contexts.append(
                {"path": path, "start_line": start, "end_line": previous, "text": "".join(window)}
            )
    for context in contexts:
        if cut := cuts.get((context["path"], context["end_line"])):
            context["docstring_elided"] = cut
    return {"contexts": contexts, "contexts_partial": partial}


def _missing_context_ranges(
    source: ContextSource, wanted: dict[str, set[int]]
) -> list[CodeReadRange]:
    ranges: list[CodeReadRange] = []
    for path, lines in wanted.items():
        retained = source.setdefault(path, {})
        for line in sorted(lines):
            key = str(line)
            if retained.get(key) is not None:
                continue
            retained[key] = None
            if ranges and ranges[-1].path == path and ranges[-1].end_line + 1 == line:
                ranges[-1].end_line = line
            else:
                ranges.append(
                    CodeReadRange(path=path, start_line=line, end_line=line, status="not_indexed")
                )
    return ranges


def _merge_verified_context(source: ContextSource, ranges: list[CodeReadRange]) -> None:
    for result in ranges:
        retained = source[result.path]
        if result.windows:
            window = result.windows[0]
            lines = StringIO(window.text, newline="\n")
            for line, text in enumerate(lines, window.start_line):
                retained[str(line)] = text
            eof_start = window.end_line + 1
        elif result.status == "out_of_range":
            eof_start = result.start_line
        else:
            continue
        for line in range(eof_start, result.end_line + 1):
            retained.pop(str(line), None)


async def recover_page_context(
    repo: CodeRepo,
    org: str,
    ns: str,
    source: ContextSource,
    matches: list[dict[str, Any]],
    radius: int,
    revisions: dict[str, str],
    *,
    max_source_bytes: int,
    complete_contexts: CompleteContexts = frozenset(),
    headers: bool = False,
    budget: Budget | None = None,
) -> None:
    """Fill gaps around served hits only at revisions agreed by the full pool."""
    wanted = _wanted_lines(
        matches,
        radius,
        complete_contexts=complete_contexts,
        source=source,
        include_incomplete_preferred=True,
    )
    missing = _missing_context_ranges(source, wanted)
    if headers:
        # Header lines are read after the match windows, from the bytes those leave. A
        # caller's deadline pays for match windows: it reads no file for a header alone.
        window_paths = {result.path for result in missing}
        missing += [
            result
            for result in _missing_context_ranges(source, _unread_headers(source, matches, wanted))
            if budget is None or result.path in window_paths
        ]
    if not missing:
        return
    readable = [result for result in missing if result.path in revisions]
    with code_span("grep.context_recovery") as span:
        if not readable:
            span_attrs(span, abstain=True, reason="revision_unavailable")
            return
        if budget is not None and budget.left_ms() <= 0:
            budget.drop("grep context recovery skipped")
            span_attrs(span, abstain=True, reason="deadline")
            return
        try:
            async with asyncio.timeout(None if budget is None else budget.left_ms() / 1000):
                await fill_verified_ranges(
                    repo,
                    org,
                    ns,
                    readable,
                    expected_revisions=revisions,
                    max_source_bytes=max_source_bytes,
                )
        except TimeoutError:
            if budget is not None:
                budget.drop("grep context recovery timed out")
            span_attrs(span, reason="deadline")
        except Exception as exc:  # noqa: BLE001 — keep the surrounding indexed evidence when recovery fails
            degradations.partial("code_index", "context_recovery_dropped", exc)
            logger.debug("grep context recovery failed: %s", type(exc).__name__)
            span_attrs(span, reason="source_unavailable")
        recovered = sum(bool(result.windows) for result in readable)
        eof = sum(result.status == "out_of_range" for result in readable)
        span_attrs(span, results=recovered, truncated=recovered + eof < len(missing))
    _merge_verified_context(source, readable)


def _summary_spans(chunks: list[dict[str, Any]]) -> dict[tuple[str, str, str], tuple[int, int]]:
    spans: dict[tuple[str, str, str], tuple[int, int]] = {}
    for chunk in chunks:
        if chunk.get("kind") != "class_skeleton" or not chunk.get("embedding_model"):
            continue
        key = (str(chunk["path"]), str(chunk["embedding_model"]), str(chunk.get("scope") or ""))
        start, end = int(chunk["start_line"]), int(chunk["end_line"])
        if key in spans:
            start, end = min(start, spans[key][0]), max(end, spans[key][1])
        spans[key] = start, end
    return spans


async def recover_source_chunks(
    repo: CodeRepo,
    org: str,
    ns: str,
    chunks: list[dict[str, Any]],
    *,
    max_chars: int,
    budget: Budget | None = None,
) -> list[dict[str, Any]]:
    """Recover a summary only when its raw source has no gaps or disagreements.

    Source reads share the grep scan's existing character bound and the caller's
    optional deadline. Failed or incomplete reads retain the summary and its warning.
    """
    recovered: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    remaining = max_chars - sum(len(str(row.get("content") or "")) for row in chunks)
    for key, (start, end) in _summary_spans(chunks).items():
        if remaining <= 0:
            break
        if budget is not None and not budget.allows(150):
            budget.drop("grep source recovery skipped")
            break
        path, model, _ = key
        try:
            with code_span("grep.source", path=path) as span:
                async with asyncio.timeout(None if budget is None else budget.left_ms() / 1000):
                    rows = await repo.grep_source_chunks_for_span(org, ns, path, start, end, model)
                    chars = sum(len(str(row.get("content") or "")) for row in rows)
                    body = ""
                    if len(rows) <= 400 and chars <= remaining:
                        known = [
                            row
                            for row in chunks
                            if row.get("kind") != "class_skeleton"
                            and row.get("path") == path
                            and row.get("embedding_model") == model
                            and int(row["start_line"]) <= end
                            and int(row["end_line"]) >= start
                        ]
                        body = await asyncio.to_thread(
                            complete_source_span, rows + known, start, end, max_chars=0
                        )
                span_attrs(span, rows=len(rows))
        except TimeoutError:
            if budget is not None:
                budget.drop("grep source recovery timed out")
            break
        except Exception as exc:  # noqa: BLE001 — retain disclosed partial grep hits when source recovery fails
            degradations.partial("code_index", "source_recovery_dropped", exc)
            logger.warning("code.grep source recovery failed for %s: %s", path, exc)
            continue
        remaining -= chars
        if remaining < 0:
            break
        if body:
            recovered[key] = [dict(row, path=path, embedding_model=model) for row in rows]
    if not recovered:
        return chunks
    source_locs = {
        (row["path"], row.get("indexed_commit")): loc
        for row in chunks
        if (loc := row.get("source_loc"))
    }
    output = [
        row
        for row in chunks
        if row.get("kind") != "class_skeleton"
        or (str(row["path"]), str(row.get("embedding_model") or ""), str(row.get("scope") or ""))
        not in recovered
    ]
    for rows in recovered.values():
        for row in rows:
            if loc := source_locs.get((row["path"], row.get("indexed_commit"))):
                row["source_loc"] = loc
        output.extend(rows)
    output.sort(key=lambda row: (str(row["path"]), int(row["start_line"]), int(row["end_line"])))
    return output
