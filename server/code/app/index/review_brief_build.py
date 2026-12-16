"""Building a review brief: each section from its op call, the brief row for a merge
or an open PR, and the tier budget it is served under."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

from server.code.app.index.pr_overlay import HEAD_MOVED, NO_GIT_MIRROR, note_may_change
from server.code.app.index.review_brief import (
    DRIFTED,
    EMPTY,
    FAILED,
    GATE_ROWS,
    HELD_BACK,
    INDEX_ERROR,
    MAX_COVERAGE_SETTINGS,
    MAX_COVERAGE_SYMBOLS,
    MAX_DIFF_CHARS,
    MAX_HISTORY_SYMBOLS,
    MAX_SETTINGS,
    MAX_SYMBOL_ROWS,
    NO_DIFF_POSTED,
    NOT_BUILT,
    NOT_CLAIMED,
    NOT_READ,
    PATHS_ROWS,
    PAYLOAD_VERSION,
    SECTION_ORDER,
    SEED_FILES,
    SERVED,
    SYMBOLS_NOT_READ,
    UNDECIDED,
    UNGRAPHED,
    WIRING_CONSTRUCTOR,
    WIRING_FACTORY,
    WIRING_KINDS,
    WIRING_ONE_LINE,
    WIRING_REGISTRATION,
    BriefInputs,
    CallOp,
    DiffFacts,
    blame_verdict,
    canonical,
    class_member,
    decisions_of,
    deleted_paths,
    deleted_ranges,
    failed_of,
    failed_reads,
    failed_section,
    failure_cause,
    history_verdict,
    old_blobs,
    parse_diff,
    paths_verdict,
    placed_old_side,
    placed_runs,
    refused,
    reversed_diff,
    section,
    settings_verdict,
    source_stems,
    tests_verdict,
    whole_files,
    wiring_kind,
)
from server.code.app.symbol.diff import Hunk, _parse_unified_diff_full, is_blank
from server.code.app.symbol.resolve import _parse_file_symbol
from server.code.domain import lines_since
from server.code.domain.index.epistemic import (
    CAUSE_NEW_SIDE_FAILED,
    CAUSE_PLACEMENT_PENDING,
    CAUSE_TRUNCATED,
    CAUSE_UNMAPPED,
)
from server.code.domain.index.test_gate import is_test_path, run_first
from server.code.domain.spread import round_robin_by_file
from server.core import ch
from server.observability import degradations

logger = logging.getLogger(__name__)


def _placed(inp: BriefInputs, facts: DiffFacts) -> tuple[str, DiffFacts, BriefInputs]:
    """The diff `code.impact` maps, its old side the merge commit for a merged PR (the base
    for an open one, which `build_for_open` reads no hunks since for), with the files whose
    lines `inp.hunks_since_merge` places moved onto the index rows' commit and taken out of
    `inp.drifted`, and `facts.added` moved the same way (`placed_runs`)."""
    if inp.open:
        return inp.diff, facts, inp
    diff, unplaced = reversed_on_index(inp.diff, inp.hunks_since_merge)
    if not inp.hunks_since_merge:
        return diff, facts, inp
    placed = {p: h for p, h in inp.hunks_since_merge.items() if p not in unplaced}
    facts = dataclasses.replace(facts, added=placed_runs(facts.added, placed))
    inp = dataclasses.replace(inp, drifted=tuple(p for p in inp.drifted if p not in placed))
    return diff, facts, inp


def reversed_on_index(diff: str, since: dict[str, list[lines_since.Hunk]]) -> tuple[str, set[str]]:
    """(a merged PR's `diff` reversed, so its old side is the merge commit, with the hunks
    of each file of `since` moved to where their lines are on the index rows' commit; the
    files of `since` it could not place so), `placed_old_side` over `reversed_diff`."""
    diff = reversed_diff(diff)
    return placed_old_side(diff, since) if since else (diff, set())


async def build_brief(
    inp: BriefInputs,
    *,
    call: CallOp,
    repo: Any = None,
    tracker_rows: Callable[..., Awaitable[tuple[str, list[dict[str, Any]]]]] | None = None,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """Assemble the brief: one code.impact read seeds `paths` and `symbols`
    and names the functions every other section fans out over (bounded);
    the fan-outs run concurrently, each op failing open to a `failed`
    section. Returns the payload dict (canonicalise with `canonical`).

    The fan-outs start more statements at once than a process's pool holds, so they run in
    the pool's share (`ch.bulk_share()`): a statement past it waits for a share slot up to
    its class deadline instead of the pool's `ch_pool_wait_ms`, and the rest of the pool
    stays free for other requests."""
    with ch.bulk_share():
        return await _assemble(inp, call=call, repo=repo, tracker_rows=tracker_rows, now=now)


async def _assemble(
    inp: BriefInputs,
    *,
    call: CallOp,
    repo: Any,
    tracker_rows: Callable[..., Awaitable[tuple[str, list[dict[str, Any]]]]] | None,
    now: Callable[[], datetime] | None,
) -> dict[str, Any]:
    started = time.monotonic()
    sections: dict[str, dict[str, Any]] = {}
    facts = parse_diff(inp.diff)
    paths = list(dict.fromkeys([*inp.changed_paths, *facts.paths]))
    # A merged PR's diff is mapped reversed, its old side the merge commit; an open PR's as
    # written, its old side the base. A file that differs between that side and the commit
    # the index rows are at is drifted (`_drift`), unless its lines are placed there
    # (`inp.hunks_since_merge`)
    diff, facts, inp = _placed(inp, facts)

    impact: dict[str, Any] | None = None
    try:
        impact = await call(
            "code.impact",
            {
                "org": inp.org,
                "namespace": inp.ns,
                # impact seeds every function of a file sent without its lines
                "files": [] if inp.diff_empty else paths[:SEED_FILES],
                "diff": diff[:MAX_DIFF_CHARS],
                "depth": 1,
                "per_hop_limit": 200,
                # each touched row's extent and ids, for its caller count and the pick
                "touched_ids": True,
                # A merged PR's reversed diff adds lines its parent holds
                **({} if inp.open else {"new_side_sha": inp.parent_sha}),
            },
        )
    except Exception as e:  # noqa: BLE001 — every section fails open
        degradations.partial("code.review_brief", "symbols_failed", e)
        logger.info("review_brief: code.impact failed for PR %s: %s", inp.pr_number, e)
        sections["symbols"] = failed_section("code.impact", e)

    # The symbols section's reads that raised: the brief is then served and not stored
    failed: list[str] = []
    kinds = await _path_kinds(inp, repo, paths, failed)
    sections["paths"] = _paths_section(impact, paths, inp, diff, kinds)
    # A test the PR adds or changes is what a claim reads, never the subject of one
    every_touched = [
        t
        for t in (impact or {}).get("touched_symbols") or []
        if not is_test_path(str(t.get("path") or ""))
    ]
    # The rows the symbols section read, the folded wiring too, one per file before a second
    picked: list[dict[str, Any]] = []
    # Stored as the payload's `symbols_not_read`, outside `sections`, so N-1 never serves
    # it unbudgeted; `serve` puts it in the symbols section
    not_read: list[dict[str, Any]] = []
    if impact is not None:
        sections["symbols"], picked, not_read = await _symbols_section(
            impact,
            every_touched,
            inp,
            repo,
            facts=facts,
            diff=diff,
            failed=failed,
            kinds=kinds,
        )
    # A claim is about a name: overloads and C++ registrations share one.
    names = list(dict.fromkeys(str(r["qualified_name"]) for r in picked))
    stems = source_stems(paths)
    setting_names = [n for n, _ in facts.settings][:MAX_SETTINGS]
    from server.code.domain.index.verdicts import is_graphed_path

    ranges = deleted_ranges(facts, src_only=is_graphed_path)

    # a changed source file the index holds at another revision, or a drift read that
    # failed: the gate may have mapped the diff's lines onto other definitions
    moved = bool(inp.drift_failed) or any(kinds.get(p) for p in inp.drifted)
    tests_t = _tests_section(
        call,
        inp,
        names[:MAX_COVERAGE_SYMBOLS],
        setting_names,
        stems,
        paths=paths,
        diff=diff,
        moved=moved,
    )
    settings_t = _settings_section(call, inp, facts.settings[:MAX_SETTINGS])
    hubs = _hubs(picked)
    defs = list(dict.fromkeys((str(r["qualified_name"]), str(r["path"])) for r in picked))
    # A hub's fixes are mostly its callers': read it last (past the cap it is in not_read).
    defs.sort(key=lambda d: d in hubs)
    history_t = _history_section(
        call, inp, defs[:MAX_HISTORY_SYMBOLS], touched_failed=_touched_failed(inp, sections)
    )
    blame_t = _blame_section(call, inp, ranges)
    qa_t = _tracker_section(inp, picked, tracker_rows)
    risk_t = _risk_section(inp, paths, repo, now=now)
    legs: list[Awaitable[dict[str, Any]]] = [tests_t, settings_t, history_t, blame_t, qa_t, risk_t]
    names_built = ["tests", "settings", "history", "blame", "tracker", "risk"]
    sections.update(zip(names_built, await asyncio.gather(*legs), strict=True))
    if inp.history_before:
        sections["history"]["before"] = inp.history_before
    _rank_history(sections["history"], sections["blame"], hubs)
    # What the fan-out caps left unchecked, so the verdict cannot settle without it
    claimed = min(len(names), MAX_COVERAGE_SYMBOLS) + min(
        len(facts.settings), MAX_COVERAGE_SETTINGS
    )
    _cut(sections["tests"], NOT_CLAIMED, len(names) + len(facts.settings) - claimed)
    _cut(sections["history"], NOT_READ, len(defs) - MAX_HISTORY_SYMBOLS)
    _cut(sections["settings"], NOT_READ, len(facts.settings) - MAX_SETTINGS)
    sections["do_not_flag"] = section(
        NOT_BUILT,
        verdict="",
        note="mined do-not-flag rules are not built yet",
    )
    ordered = {n: sections[n] for n in SECTION_ORDER}
    built_at = (now or (lambda: datetime.now(UTC)))().replace(microsecond=0)
    return {
        **_overlay_keys(inp, impact),
        "v": PAYLOAD_VERSION,
        "pr_number": int(inp.pr_number),
        "merge_sha": inp.merge_sha,
        "title": inp.title[:200],
        "built_at": built_at.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "indexed_commit": inp.indexed_commit,
        "build_ms": int((time.monotonic() - started) * 1000),
        "decisions": decisions_of(ordered),
        "sections": ordered,
        **({SYMBOLS_NOT_READ: not_read} if not_read else {}),
    }


def _overlay_keys(inp: BriefInputs, impact: dict[str, Any] | None) -> dict[str, Any]:
    """An open brief's keys from its impact read: the count of functions the PR adds (the
    symbols section holds at most `MAX_SYMBOL_ROWS` rows), and why its overlay was off or
    what it left out; none on a merged brief."""
    out: dict[str, Any] = {}
    if not inp.open or impact is None:
        return out
    note = str(impact.get("overlay_note") or "")
    head = str(impact.get("overlay_head_sha") or "")
    if impact.get("overlay"):
        out["overlay_added"] = int(impact.get("overlay_added") or 0)
        # a push between the diff's read and the overlay's: it parsed another head, which
        # is named beside whatever else the overlay's note says
        if inp.head_sha and head != inp.head_sha:
            note = "; ".join(n for n in (note, f"{HEAD_MOVED}: {head[:12]}") if n)
    if note:
        out["overlay_note"] = note
    return out


def _cut(sec: dict[str, Any], cause: str, left: int) -> None:
    """Name in `sec`'s causes how many subjects a cap left out of it, when any, added to
    the count a cause of that name already holds."""
    if left <= 0:
        return
    prior = [c for c in sec["causes"] if c.startswith(f"{cause}:")]
    left += sum(int(c.rsplit(":", 1)[1]) for c in prior)
    sec["causes"] = [*(c for c in sec["causes"] if c not in prior), f"{cause}:{left}"]


# What a changed path is to the symbols section (`_path_kinds`)
SRC, UNREAD, ERRORED = "src", "unread", "errored"


async def _path_kinds(
    inp: BriefInputs, repo: Any, paths: list[str], failed: list[str]
) -> dict[str, str]:
    """What each changed path inside the indexed prefixes, tests aside, is to the symbols
    section: `src` when a lane parser reads it for its symbols (`ingest_parse.is_lane`),
    by the language its `code_files` row records, or by its text for a file absent where
    the rows are, which the diff holds whole (one a merged PR deletes, one an open PR
    adds); `unread` when the index holds no row of a file the ingest reads for its
    symbols, by its path (`detect_lang`) and `_denylist`; `errored` when the row of such a
    file, or of one in no language, records an index error: a file over the size cap or
    whose chunking failed keeps the symbol rows of an older commit, and a failed parse
    leaves none; '' for any other path (an image, a document, a generated file the
    denylist refuses). Without a repository, or when the read raised (named in `failed`),
    by the path alone. A file read by its text is read off the event loop, since a
    language rule may parse it; one whose rule's parse could not run here is `unread`,
    and that read is named in `failed`."""
    from server.code.app.index.ingest_parse import detect_lang, is_lane

    pre = inp.path_prefixes
    wanted = [p for p in paths if p and (not pre or p.startswith(pre)) and not is_test_path(p)]
    absent = whole_files(inp.diff, added=inp.open)
    rows: dict[str, dict[str, Any]] | None = None
    if repo is not None and wanted:
        try:
            rows = await repo.file_rows_for_paths(inp.org, inp.ns, wanted)
        except Exception as e:  # noqa: BLE001 — the symbols section names it; the brief is not stored
            degradations.partial("code_index", "file_rows_unread", e)
            logger.info("review_brief: file rows read failed for PR %s: %s", inp.pr_number, e)
            failed.append(failure_cause("file_rows_for_paths", e))
    deny = _denylist(inp)
    out: dict[str, str] = {}
    for p in wanted:
        row = (rows or {}).get(p)
        if p in absent:
            try:
                lang = await asyncio.to_thread(detect_lang, p, "\n".join(absent[p]).encode())
            except Exception as e:  # noqa: BLE001 — a later read may answer; the brief is not stored
                degradations.partial("code.review_brief", "detect_lang_failed", e)
                logger.info("review_brief: language of %s not read: %s", p, e)
                if (cause := failure_cause("detect_lang", e)) not in failed:
                    failed.append(cause)
                out[p] = UNREAD
                continue
        elif rows is None:
            lang = detect_lang(p, b"")
        elif row is None:
            read = not deny.reason(p) and is_lane(p, detect_lang(p, b""))
            out[p] = UNREAD if read else ""
            continue
        else:
            lang = str(row.get("lang") or "")
            if row.get("index_error"):
                out[p] = ERRORED if not lang or is_lane(p, lang) else ""
                continue
        out[p] = SRC if is_lane(p, lang) else ""
    return out


def _denylist(inp: BriefInputs) -> Any:
    """The files the ingest refuses in the namespace's repository, by its config's rules:
    its ignore file and attributes are not read, and the denylist without them refuses
    fewer files, so more read as unread. One that refuses nothing when the config is
    unread."""
    from server.code.app.index.denylist import Denylist, default_denylist, denylist_for
    from server.code.domain.index.repos import repo_for_namespace

    try:
        cfg = repo_for_namespace(inp.org, inp.ns)
        return denylist_for(cfg) if cfg is not None else default_denylist()
    except Exception as e:  # noqa: BLE001 — refusing nothing reads every such file as unread
        logger.info("review_brief: repository config unread for PR %s: %s", inp.pr_number, e)
        return Denylist()


def impact_failure(cause: str) -> str:
    """The symbols section's `failed` entry for a `code.impact` cause a later build may not
    meet (`review_brief._rebuild_under_hold` reads `placement_pending`'s)."""
    return f"code.impact:{cause}"


def _paths_section(
    impact: dict[str, Any] | None,
    paths: list[str],
    inp: BriefInputs,
    diff: str,
    kinds: dict[str, str],
) -> dict[str, Any]:
    """Every changed path with its class (impact's where it read the path, which knows the
    paths the index does not hold, else `verdicts.paths_seen`'s), and as causes what of the
    PR impact did not read: the diff (`diff_unread`), a diff with no line, whose files
    impact is not sent (`diff_empty`), a source path with hunks past the `MAX_DIFF_CHARS`
    of `diff` it was sent (`diff_cut`), the source paths past its file list
    (`not_read:<n>`). The rows are the first `PATHS_ROWS` paths; `rows_total`, the
    verdict and the causes count every one."""
    from server.code.domain.index.verdicts import PATH_CLASS_CONFIG, PATH_CLASS_SRC, paths_seen

    read = {
        str(r.get("path") or ""): str(r.get("class") or "")
        for r in (impact or {}).get("paths_seen") or []
    }
    rows = [
        {"path": e["path"], "class": read.get(e["path"]) or e["class"]}
        for e in paths_seen(paths, prefixes=inp.path_prefixes, limit=len(paths))
    ]
    # A file a lane parser reads is source, in a language the call graph is built for or
    # not (`.ts`, `.go`, a Kubernetes manifest): `classify_path` reads it as configuration
    for r in rows:
        if r["class"] == PATH_CLASS_CONFIG and kinds.get(r["path"]) == SRC:
            r["class"] = PATH_CLASS_SRC
    # a diff the brief needed and did not read is a failed read: the brief is not of the
    # PR's change
    unread_diff = ["diff_unread"] if inp.diff_unread else []
    causes = list(unread_diff)
    if inp.diff_empty:
        causes.append("diff_empty")
    cut = cut_paths(diff, diff[:MAX_DIFF_CHARS])
    if any(r["class"] == PATH_CLASS_SRC and r["path"] in cut for r in rows):
        causes.append("diff_cut")
    unread = sum(1 for r in rows if r["class"] == PATH_CLASS_SRC and r["path"] not in read)
    if impact is not None and unread and not inp.diff_empty:
        causes.append(f"{NOT_READ}:{unread}")
    out = section(
        SERVED,
        verdict=paths_verdict(rows),
        epistemic="exact",
        causes=causes,
        rows=rows[:PATHS_ROWS],
        note=f"the first {PATHS_ROWS} of {len(rows)} changed paths"
        if len(rows) > PATHS_ROWS
        else "",
        failed=unread_diff,
    )
    out["rows_total"] = len(rows)
    return out


def cut_paths(diff: str, sent: str) -> set[str]:
    """The paths whose hunks `sent`, the start of `diff` impact is sent, does not hold in
    full. A source file an open PR deletes, which impact's parse leaves out, is counted by
    `_unmapped` over the whole diff."""
    if len(sent) == len(diff):
        return set()
    whole = _changes(_parse_unified_diff_full(diff)[2])
    held = _changes(_parse_unified_diff_full(sent)[2])
    return {p for p, hunks in whole.items() if held.get(p) != hunks}


def _changes(by_path: dict[str, list[Hunk]]) -> dict[str, list[Hunk]]:
    """The hunks without the old lines they show: a cut inside trailing context leaves
    every changed line."""
    return {p: [h._replace(old_lines=()) for h in hunks] for p, hunks in by_path.items()}


_CLASS_KINDS = ("class", "struct")


async def _function_rows(
    inp: BriefInputs, repo: Any, paths: list[str], failed: list[str]
) -> list[dict[str, Any]]:
    """The functions and classes the index holds in `paths`, the files of the rows the
    symbols section read, in one statement: the ids for the fan-in stats, and the extents,
    overloads and classes the collapse reads. A read that raised is named in `failed`."""
    from server.code.store.index.symbols import FUNCTION_KINDS

    wanted = [p for p in paths if p]
    if repo is None or not wanted:
        return []
    try:
        rows = await repo.functions_for_paths(
            inp.org,
            inp.ns,
            wanted,
            limit=400,
            kinds=(*FUNCTION_KINDS, *_CLASS_KINDS),
            per_statement=len(wanted),  # one statement: the store's LIMIT grows 300 rows a path
        )
    except Exception as e:  # noqa: BLE001 — the symbols section names it; the brief is not stored
        degradations.partial("code_index", "function_rows_unread", e)
        logger.info("review_brief: functions_for_paths failed for PR %s: %s", inp.pr_number, e)
        failed.append(failure_cause("functions_for_paths", e))
        return []
    return list(rows)


# A touched definition: its stored row and impact's row of it
type _Touched = tuple[dict[str, Any], dict[str, Any]]


async def _symbols_section(
    impact: dict[str, Any],
    touched: list[dict[str, Any]],
    inp: BriefInputs,
    repo: Any,
    *,
    facts: DiffFacts,
    diff: str,
    failed: list[str],
    kinds: dict[str, str],
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    """(the section, the rows `_pick` read, in its order, and the touched definitions it
    did not read, by file (`_not_read_groups`)). A read the section rests on that raised
    is a cause and in `failed`."""
    # each stored row beside impact's row, which holds its extent and ids
    pairs = [(_symbol_row(t), t) for t in touched]
    uncounted = False
    try:
        await _count_callers(pairs, inp, repo)
    except Exception as e:  # noqa: BLE001 — the rows stay uncounted; the section names it
        degradations.partial("code_index", "caller_counts_unread", e)
        logger.info("review_brief: caller counts failed for PR %s: %s", inp.pr_number, e)
        failed.append(failure_cause("caller_counts", e))
        uncounted = True
    added = {} if inp.open else facts.added  # an open PR folds nothing
    read, unread = _pick(pairs, added)
    rows = [r for r, _ in read]
    # The function rows of the files read, for the fold and the fan-in; uncounted rows
    # never fold and show no fan-in
    files = [] if uncounted else [r["path"] for r in rows if r.get("via") != "added"]
    fn_rows = await _function_rows(inp, repo, list(dict.fromkeys(files)), failed)
    count_ids, overload_ids = _tier_ids(fn_rows)
    by_key = _by_key(fn_rows)
    # only the read rows show fan-in and are read for hubs
    await _read_fan_in(read, inp, repo, overload_ids, failed)
    not_read = _not_read_groups(unread, {r["path"] for r in rows})
    verdict = str(impact.get("verdict") or "") or ("touched" if rows else "no_symbols")
    shown_failed: list[str] = []  # the fold's read: no verdict rests on it
    kept, collapsed = await _collapse(
        rows, fn_rows, by_key, count_ids, added, inp, repo, shown_failed
    )
    causes = _mapping_causes(impact, inp, kinds, diff, failed)
    by_hop: dict[Any, Any] = dict(impact.get("by_hop_counts") or {})
    hop1 = int(by_hop.get(1) or by_hop.get("1") or 0)
    # impact's list leaves out what is past its cap; those count, unnamed
    left_out = int(impact.get("touched_source_left_out") or 0)
    total = len(pairs) + left_out
    left = total - len(rows)
    note = _symbols_note(
        read=len(rows),
        total=total,
        read_files=len({r["path"] for r in rows}),
        # whole files may be past impact's cap, so there is no file total then
        all_files=None if left_out else len({r["path"] for r, _ in pairs}),
        kept=len(kept),
        folded=sum(collapsed.values()),
    )
    out = section(
        SERVED,
        verdict=verdict,
        epistemic=str(impact.get("epistemic") or "lower_bound"),
        # what the cap left unread leads the causes
        causes=[*([f"{NOT_READ}:{left}"] if left else []), *causes, *failed],
        rows=kept,
        note=f"{note}; {hop1} hop-1 call sites in total" if rows else "",
        failed=[*failed, *shown_failed],
    )
    if collapsed:
        # The key rides only when the brief folded something
        out["collapsed"] = collapsed
    return out, rows, not_read


def _symbols_note(
    *, read: int, total: int, read_files: int, all_files: int | None, kept: int, folded: int
) -> str:
    """The symbols note: `read` of `total` touched definitions in `read_files` of
    `all_files` files, with no file total when `all_files` is None."""
    if read == total:
        return f"{kept} touched definitions" + (f" and {folded} collapsed" if folded else "")
    if all_files is None:
        files = f"{read_files} {'file' if read_files == 1 else 'files'}"
    else:
        files = f"{read_files} of {all_files} {'file' if all_files == 1 else 'files'}"
    return (
        f"{read} of {total} touched definitions read"
        + (f" ({folded} collapsed)" if folded else "")
        + f" in {files}"
    )


def _mapping_causes(
    impact: dict[str, Any],
    inp: BriefInputs,
    kinds: dict[str, str],
    diff: str,
    failed: list[str],
) -> list[str]:
    """Impact's causes and the symbols section's own for changed lines mapped onto rows of
    another commit, onto none, or onto no function; a read a later build may make goes to
    `failed` instead."""
    causes = [str(c) for c in (impact.get("causes") or [])]
    # a read of the new side that failed, or a placement held back while the rows may not
    # be the running parser's, is a read a later build may make
    for cause in (CAUSE_NEW_SIDE_FAILED, CAUSE_PLACEMENT_PENDING):
        if cause in causes:
            causes.remove(cause)
            failed.append(impact_failure(cause))
    drifted = sum(1 for p in inp.drifted if kinds.get(p))
    if drifted:
        causes.append(f"{DRIFTED}:{drifted}")
    if inp.drift_failed:
        failed.append(inp.drift_failed)
    # A changed source file the index holds no row of: its lines land on nothing
    ungraphed = sum(1 for k in kinds.values() if k == UNREAD)
    if ungraphed:
        causes.append(f"{UNGRAPHED}:{ungraphed}")
    errored = sum(1 for k in kinds.values() if k == ERRORED)
    if errored:
        causes.append(f"{INDEX_ERROR}:{errored}")
    if CAUSE_UNMAPPED not in causes and _unmapped(diff, inp, kinds):
        causes.append(CAUSE_UNMAPPED)
    return causes


def _pick(
    pairs: list[_Touched], added: dict[str, list[tuple[int, int]]]
) -> tuple[list[_Touched], list[dict[str, Any]]]:
    """(the `MAX_SYMBOL_ROWS` pairs read, in read order; the rows of the others, in
    impact's order). Rows are read one per file before a second, each file's most-called
    first and the rows that may fold after its other rows. A row may fold when
    `_foldable_kind` says so on impact's row, read only when `_parsed` (the check
    `_definition_row` applies for `_collapse`), so a fold empties no file's first slot while
    the file has a row that cannot fold."""

    def rank(i: int) -> tuple[bool, int, str, str]:
        r, impact_row = pairs[i]
        foldable = _foldable_kind(r, impact_row if _parsed(impact_row) else None, added)
        return bool(foldable), -int(r["callers_hop1"]), r["qualified_name"], r["path"]

    ranked = sorted(range(len(pairs)), key=rank)
    picked = round_robin_by_file(ranked, lambda i: pairs[i][0]["path"])[:MAX_SYMBOL_ROWS]
    taken = set(picked)
    return [pairs[i] for i in picked], [r for i, (r, _) in enumerate(pairs) if i not in taken]


def _not_read_groups(rows: list[dict[str, Any]], read_paths: set[str]) -> list[dict[str, Any]]:
    """`_symbol_row` rows by file: `{path, definitions_left_out, definitions:
    [[qualified_name, start_line], ...]}`. The files not in `read_paths` come first, each
    part in impact's order: a budget trims the groups last first, and a file no row names
    is named only here."""
    by_path: dict[str, list[list[Any]]] = {}
    for r in rows:
        by_path.setdefault(r["path"], []).append([r["qualified_name"], r["start_line"]])
    groups = [
        {"path": p, "definitions_left_out": len(d), "definitions": d} for p, d in by_path.items()
    ]
    return sorted(groups, key=lambda g: g["path"] in read_paths)


def _symbol_row(t: dict[str, Any]) -> dict[str, Any]:
    return {
        "qualified_name": str(t.get("qualified_name") or ""),
        "path": str(t.get("path") or ""),
        "start_line": int(t.get("start_line") or 0),
        "tier": str(t.get("tier") or ""),
        "callers_hop1": 0,
        "fan_in": 0,
        "fan_in_nontest": 0,
        # A function an open PR's overlay seeds; the key rides only then
        **({"via": "added"} if str(t.get("via") or "") == "added" else {}),
    }


def _unmapped(diff: str, inp: BriefInputs, kinds: dict[str, str]) -> bool:
    """Whether a changed source line impact does not map sits in no function: a line that
    is not blank (`diff.is_blank`) of a source file the call graph is not built for, any
    change to one the diff carries no text of, and a line that is not blank of a source
    file an open PR deletes, which impact's parse of its diff leaves out. Impact maps
    every other source line (`diff.place_lines`)."""
    from server.code.domain.index.verdicts import is_graphed_path

    # ponytail: a blank line inside a multi-line string or a heredoc in no function reads
    # as no change; telling it apart needs the lexer's string spans
    if inp.open:
        deleted = whole_files(diff)
        if any(not is_blank(t) for p, ls in deleted.items() if kinds.get(p) == SRC for t in ls):
            return True
    _, _, changes = _parse_unified_diff_full(diff)
    for p, hunks in changes.items():
        if not hunks or kinds.get(p) != SRC or is_graphed_path(p):
            continue
        if any(not h.blocks for h in hunks):
            return True
        if any(not is_blank(t) for h in hunks for b in h.blocks for t in (*b.removed, *b.added)):
            return True
    return False


# A factory or a constructor whose call sites outside a registration are all in methods of
# its own class (`std::make_shared<FunctionX>` in `FunctionX::create`) is wiring; its
# callers are read when it has at most this many call sites: a class builds itself from a
# handful of sites, and a constructor called from more is not wiring.
# not a setting: it decides which functions the brief folds
OWN_CLASS_SITES = 8
# A registration, a factory or a constructor of more lines than this is not wiring,
# whatever its name: a `create` that parses an engine's arguments, or a registration
# whose creator lambda checks them, is the code a review reads; `make_shared`, a member
# initializer list or a `registerFunction<T>()` call fits in it.
# not a setting: it decides which functions the brief folds
WIRING_MAX_LINES = 8


async def _collapse(
    rows: list[dict[str, Any]],
    fn_rows: list[dict[str, Any]],
    by_key: dict[tuple[str, str], list[dict[str, Any]]],
    count_ids: dict[tuple[str, str], list[str]],
    added: dict[str, list[tuple[int, int]]],
    inp: BriefInputs,
    repo: Any,
    failed: list[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """(the rows the symbols section keeps, how many touched functions of each wiring kind
    it folds, in `WIRING_KINDS` order). The fold is how the rows show: every row's claim
    and record are read all the same. A touched function folds only when the PR adds it
    (its parser extent lies in one run of lines added where the diff deletes none:
    wiring the PR changes keeps its row) and its call sites were counted for it alone
    (`count_ids`, one definition of that name in the file). Then a registration function
    of at most `WIRING_MAX_LINES` lines folds when it has at most one call site and that
    one is a registration (a registry method such as `registerFunction` is called by
    every registration). A one-line definition, a factory or a constructor folds only as
    a member of a class the PR adds in its file (one it inserts into an existing class
    changes that class): a one-line definition when nothing but a registration calls it,
    a factory or a constructor of at most `WIRING_MAX_LINES` lines when nothing but a
    registration or a method of that class does (`_own_class_only`)."""
    classes = {
        (str(f.get("path")), class_member(str(f.get("qualified_name") or ""))[1])
        for f in fn_rows
        if str(f.get("kind")) in _CLASS_KINDS and _is_added(f, added.get(str(f.get("path"))) or [])
    }
    alone = _single_definitions(fn_rows)
    candidates: list[tuple[int, str]] = []  # (row index, wiring kind) that may fold
    for i, r in enumerate(rows):
        kind = _foldable_kind(r, _definition_row(r, by_key), added)
        key = (r["path"], r["qualified_name"])
        if not kind or key not in count_ids or key not in alone:
            continue
        member = kind != WIRING_REGISTRATION
        if member and (r["path"], class_member(r["qualified_name"])[0]) not in classes:
            continue
        candidates.append((i, kind))
    outside = {
        i: int(rows[i]["callers_hop1"]) - int(rows[i].get("callers_registration") or 0)
        for i, _ in candidates
    }
    asked = [
        i
        for i, k in candidates
        if k in (WIRING_FACTORY, WIRING_CONSTRUCTOR)
        and outside[i] > 0
        and int(rows[i]["callers_hop1"]) <= OWN_CLASS_SITES
    ]
    keys = {i: (rows[i]["path"], rows[i]["qualified_name"]) for i, _ in candidates}
    own = await _own_class_only(
        repo, inp, [(count_ids[keys[i]], rows[i]["qualified_name"]) for i in asked], failed
    )
    folds: dict[int, str] = {}
    for i, k in candidates:
        if k == WIRING_REGISTRATION:
            fold = outside[i] == 0 and int(rows[i]["callers_hop1"]) <= 1
        elif k == WIRING_ONE_LINE:
            fold = outside[i] == 0
        else:
            fold = outside[i] == 0 or count_ids[keys[i]][0] in own
        if fold:
            folds[i] = k
    kept = [r for i, r in enumerate(rows) if i not in folds]
    counts = {k: sum(1 for v in folds.values() if v == k) for k in WIRING_KINDS}
    return kept, {k: n for k, n in counts.items() if n}


def _single_definitions(fn_rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """The (path, qualified name) keys one definition per tier answers to: the fold reads
    callers by key (`count_ids`, `_own_class_only`), so a C++ overload's may be its
    sibling's."""
    seen: dict[tuple[str, str, str], int] = {}
    for f in fn_rows:
        k = (str(f.get("path")), str(f.get("qualified_name")), str(f.get("tier")))
        seen[k] = seen.get(k, 0) + 1
    many = {(p, q) for (p, q, _), n in seen.items() if n > 1}
    return {(p, q) for p, q, _ in seen} - many


def _is_added(f: dict[str, Any], runs: list[tuple[int, int]]) -> bool:
    """Whether the definition `f`'s extent lies in one of the diff's runs of inserted
    lines (`DiffFacts.added`)."""
    start, end = int(f.get("start_line") or 0), int(f.get("end_line") or 0)
    return 0 < start <= end and any(a <= start and end <= b for a, b in runs)


async def _own_class_only(
    repo: Any, inp: BriefInputs, asked: list[tuple[list[str], str]], failed: list[str]
) -> set[str]:
    """The definitions among `asked` (the tier ids and qualified name of a factory or a
    constructor of a class), by their first id, whose every caller is a registration
    function or a method of that class, from one read of their callers in both tiers;
    none when the read raises, so the rows stay and `failed` names it."""
    if not asked or repo is None:
        return set()
    from server.code.domain.extract.registration import is_registration_caller

    of = {tid: tids[0] for tids, _ in asked for tid in tids}
    try:
        edges = await repo.edges_for_symbols(
            inp.org,
            inp.ns,
            list(of),
            direction="callers",
            edge_kinds=["calls"],
            # every site, in both tiers
            per_match=2 * OWN_CLASS_SITES,
            limit=2 * OWN_CLASS_SITES * len(asked),
        )
    except Exception as e:  # noqa: BLE001 — the rows stay; the symbols section names it
        degradations.partial("code_index", "wiring_callers_unread", e)
        logger.info("review_brief: wiring callers read failed for PR %s: %s", inp.pr_number, e)
        failed.append(failure_cause("edges_for_symbols", e))
        return set()
    callers: dict[str, list[str]] = {}
    for edge in edges:
        sid = of.get(str(edge["to_symbol_id"]), "")
        callers.setdefault(sid, []).append(str(edge["from_qualified_name"]))
    out: set[str] = set()
    for tids, qn in asked:
        owner = class_member(qn)[0]
        names = callers.get(tids[0]) or []
        if names and all(is_registration_caller(n) or class_member(n)[0] == owner for n in names):
            out.add(tids[0])
    return out


def _by_key(fn_rows: list[dict[str, Any]]) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """The function rows by (path, qualified name), so finding a row's definition is not a
    scan of every function row."""
    out: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for f in fn_rows:
        out.setdefault((str(f.get("path")), str(f.get("qualified_name"))), []).append(f)
    return out


def _foldable_kind(
    row: dict[str, Any], f: dict[str, Any] | None, added: dict[str, list[tuple[int, int]]]
) -> str:
    """The wiring kind of the touched function `row` (its definition `f`) when `_collapse`
    may fold it, '' otherwise: the PR adds its whole extent (`_is_added`) and it spans at
    most `WIRING_MAX_LINES` lines. Its callers and class are read later."""
    if f is None or not _is_added(f, added.get(row["path"]) or []):
        return ""
    lines = _lines(f)
    if lines > WIRING_MAX_LINES:
        return ""
    return wiring_kind(row["qualified_name"], lines=lines, path=row["path"])


def _definition_row(
    row: dict[str, Any], by_key: dict[tuple[str, str], list[dict[str, Any]]]
) -> dict[str, Any] | None:
    """The index's definition of the touched function `row`, with its extent, or None when
    the extent is not known. `functions_for_paths` gives one row per definition: where both
    tiers hold it, the compiler row carries `tier_ids` and the parser's start, and its end
    too when the compiler spans one line (`symbol_rank._prefer_scip`); a compiler line
    outside the parser's span leaves the parser row. A row only the compiler tier holds (a
    file the parser does not read, a function a macro expands to) spans its first line
    alone, so its extent is not known. Of several rows of the name (C++ overloads) the one
    whose extent holds the touched line."""
    path, qn, line = row["path"], row["qualified_name"], int(row.get("start_line") or 0)
    own = [
        f
        for f in by_key.get((path, qn), [])
        if str(f.get("kind")) not in _CLASS_KINDS and _parsed(f)
    ]
    if len(own) == 1:
        return own[0]
    holding = [
        f for f in own if int(f.get("start_line") or 0) <= line <= int(f.get("end_line") or 0)
    ]
    return holding[0] if len(holding) == 1 else None


def _parsed(f: dict[str, Any]) -> bool:
    """Whether the parser read the definition row `f`: its own row, a compiler row joined
    to it (`tier_ids`), or a compiler row it gave its extent to."""
    lines = int(f.get("end_line") or 0) - int(f.get("start_line") or 0)
    return str(f.get("tier")) != "scip" or bool(f.get("tier_ids")) or lines > 0


def _lines(f: dict[str, Any]) -> int:
    start, end = int(f.get("start_line") or 0), int(f.get("end_line") or 0)
    return end - start + 1 if 0 < start <= end else 0


def _tier_ids(
    fn_rows: list[dict[str, Any]],
) -> tuple[dict[tuple[str, str], list[str]], dict[tuple[str, str], list[str]]]:
    """Return (count_ids, overload_ids), keyed by (path, qualified_name): count_ids holds
    the first row's tier ids (compiler tier first), under which the fold's callers are
    read; overload_ids holds every id under the key. A compiler row carries
    the parser's id too when the two differ, and parser-tier edges point at that one. An
    overload set in one file shares its key."""
    count_ids: dict[tuple[str, str], list[str]] = {}
    overload_ids: dict[tuple[str, str], list[str]] = {}
    for f in sorted(fn_rows, key=lambda f: 0 if str(f.get("tier")) == "scip" else 1):
        key = (str(f["path"]), str(f["qualified_name"]))
        tids = [str(t) for t in f.get("tier_ids") or [f["symbol_id"]]]
        count_ids.setdefault(key, tids)
        overload_ids.setdefault(key, []).extend(tids)
    return count_ids, overload_ids


def definition_ids(
    rows: list[dict[str, Any]], fn_rows: list[dict[str, Any]]
) -> list[tuple[list[str], int]]:
    """For each touched function row, (the ids the index keeps its calls under, its last
    line or 0 when its extent is not known), from the function rows of its file: its
    definition's tier ids (`_definition_row`), else every id under its file and name."""
    _, overload_ids = _tier_ids(fn_rows)
    by_key = _by_key(fn_rows)
    out: list[tuple[list[str], int]] = []
    for r in rows:
        f = _definition_row(r, by_key)
        if f is None:
            out.append((overload_ids.get((str(r["path"]), str(r["qualified_name"])), []), 0))
        else:
            ids = [str(t) for t in f.get("tier_ids") or [f["symbol_id"]]]
            out.append((ids, int(f.get("end_line") or 0)))
    return out


def _own_id(impact_row: dict[str, Any]) -> str:
    """The id an impact row's callers and stats are under."""
    return str(impact_row.get("symbol_id") or "")


async def _count_callers(pairs: list[_Touched], inp: BriefInputs, repo: Any) -> None:
    """Set each row's hop-1 call sites in both tiers, read for the ids of its impact row
    (`tier_ids`, or its own id) in one grouped edge read. Impact lists at most twice
    `impact.TOUCHED_ROWS` rows, each with at most two tier ids; `caller_counts` reads at
    most 800 ids."""
    if repo is None:
        return
    of = {tid: _own_id(w) for _, w in pairs for tid in w.get("tier_ids") or [_own_id(w)]}
    counts = await repo.caller_counts(inp.org, inp.ns, of) if of else {}
    for r, w in pairs:
        c = counts.get(_own_id(w)) or {}
        r["callers_hop1"] = int(c.get("call_sites") or 0)
        # How many of those sites are registration functions; the key rides only when
        # there are any, so a brief without them carries no extra key
        if int(c.get("registration") or 0):
            r["callers_registration"] = int(c["registration"])


async def _read_fan_in(
    pairs: list[_Touched],
    inp: BriefInputs,
    repo: Any,
    overload_ids: dict[tuple[str, str], list[str]],
    failed: list[str],
) -> None:
    """Set the picked rows' weekly fan-in stats, when they are on, read for every id of
    the key, so a name's count reaches the row through any of its overloads. A row's own
    counts are its definition's, under the id its callers are counted under. A read that
    raised is named in `failed`: no row is then a hub, so the history section may read
    other definitions."""
    from server.code.app import fan_in as code_fan_in

    keys = [(r["path"], r["qualified_name"]) for r, _ in pairs]
    wanted = list(dict.fromkeys(t for k in keys for t in overload_ids.get(k, [])))
    if not wanted:
        return
    try:
        stats = await code_fan_in.stats_for(repo, inp.org, inp.ns, wanted)
    except Exception as e:  # noqa: BLE001 — no row is a hub; the section names it
        degradations.partial("code_index", "fan_in_unread", e)
        logger.info("review_brief: fan-in stats failed for PR %s: %s", inp.pr_number, e)
        failed.append(failure_cause("fan_in", e))
        return
    for (r, w), key in zip(pairs, keys, strict=True):
        # A stats row carries `fan_in_calls` / `fan_in_nontest` (the table's columns);
        # the brief's `fan_in` is every live call site (the row's key is not `fan_in`).
        st = stats.get(_own_id(w)) or {}
        r["fan_in"] = int(st.get("fan_in_calls") or 0)
        r["fan_in_nontest"] = int(st.get("fan_in_nontest") or 0)
        # The name's busiest definition, read off any id of the key (an uncalled overload
        # has no stats row), only when larger than the row's own count.
        by_name = max(
            (int((stats.get(t) or {}).get("fan_in_name") or 0) for t in overload_ids.get(key, [])),
            default=0,
        )
        if by_name > r["fan_in_nontest"]:
            r["fan_in_name"] = by_name


async def _tests_section(
    call: CallOp,
    inp: BriefInputs,
    names: list[str],
    setting_names: list[str],
    stems: list[str],
    *,
    paths: list[str],
    diff: str,
    moved: bool,
) -> dict[str, Any]:
    base = {"org": inp.org, "namespace": inp.ns}
    subjects = [("symbol", n) for n in names] + [
        ("setting", s) for s in setting_names[:MAX_COVERAGE_SETTINGS]
    ]
    bare = [n.split("::")[-1] for n in names]
    tasks: list[Awaitable[dict[str, Any]]] = [
        call("code.coverage_claim", {**base, kind: subject, "limit": 5})
        for kind, subject in subjects
    ]
    home_wanted = bool(stems or setting_names or bare)
    if home_wanted:
        tasks.append(
            call(
                "code.test_home",
                {
                    **base,
                    "file_stems": stems[:10],
                    "settings": setting_names[:10],
                    "symbols": bare[:10],
                    "limit": 5,
                },
            )
        )
    (results, (first, advice_failed)) = await asyncio.gather(
        asyncio.gather(*tasks, return_exceptions=True),
        _run_first_row(call, inp, paths, diff, moved=moved),
    )
    # The tests to run first are advice no verdict rests on, first so a token budget trims
    # them last
    rows: list[dict[str, Any]] = [first] if first else []
    causes: list[str] = []
    left = 0  # claims an op refused to read: a cap
    epistemic = "lower_bound"
    for (kind, subject), res in zip(subjects, results[: len(subjects)], strict=True):
        if isinstance(res, BaseException):
            if refused(res):
                left += 1
            else:
                degradations.partial("code.review_brief", "coverage_claim_failed", res)
                causes.append(failure_cause("coverage_claim", res))
            continue
        # The claim's strongest evidence tier and the tests of that tier alone, by their
        # repository paths: a count of the claim's every tier would carry the grep of a
        # bare name (`create` is in thousands of test files).
        tier = str(res.get("strongest_tier") or "")
        at_tier = [t for t in res.get("tests") or [] if str(t.get("tier") or "") == tier]
        rows.append(
            {
                "kind": kind,
                "subject": subject,
                "verdict": str(res.get("verdict") or "unknown"),
                "strongest_tier": tier,
                "tests": [str(t.get("test_path") or "") for t in at_tier[:2]],
                "tests_at_tier": len(at_tier),
                "epistemic": str(res.get("epistemic") or "lower_bound"),
            }
        )
    # The home is advice no verdict rests on: a read of it that raised only keeps the
    # brief unstored, and a refused one leaves the row out
    if home_wanted:
        res = results[-1]
        if isinstance(res, BaseException):
            if not refused(res):
                degradations.partial("code.review_brief", "test_home_failed", res)
                advice_failed.append(failure_cause("test_home", res))
        else:
            rows.append(
                {
                    "kind": "home",
                    "subject": " ".join(str(p) for p in (res.get("parts") or [])[:6]),
                    "verdict": str(res.get("verdict") or "unknown"),
                    "home": str(res.get("home") or ""),
                    "candidates": [
                        str(c.get("path") or "") for c in (res.get("candidates") or [])[:3]
                    ],
                    "next_free_stateless_number": int(res.get("next_free_stateless_number") or 0),
                }
            )
    # the tests to run first say nothing of what the claims read: a section of the home
    # alone is exact, one of the tests to run first alone is not
    claims = [r for r in rows if r.get("kind") in ("symbol", "setting")]
    if any(r.get("kind") != "run_first" for r in rows) and all(
        r.get("epistemic") == "exact" for r in claims
    ):
        epistemic = "exact"
    out = section(
        SERVED,
        verdict=tests_verdict(rows),
        epistemic=epistemic,
        causes=causes,
        rows=rows,
        failed=[*causes, *advice_failed],  # every cause here is a read that raised
    )
    _cut(out, NOT_CLAIMED, left)
    return out


async def _run_first_row(
    call: CallOp, inp: BriefInputs, paths: list[str], diff: str, *, moved: bool
) -> tuple[dict[str, Any] | None, list[str]]:
    """(the `run_first` row of the tests section, the read of it that raised): the first
    `must_run` tests code.test_gate lists for the PR's diff (`run_first`), None when it
    lists and counts none. The gate reads a diff's old side as the revision the index holds,
    so `diff` is the one code.impact reads: a merged PR's reversed, an open PR's as written;
    `moved` says it may have mapped a source file's lines onto rows of another revision. A
    test file the PR deletes or renames away is no test to run, and its row is neither
    listed nor counted. A diff git read empty sends no request: the gate would list the
    tests of every function of the files sent without lines. A read that raised only keeps
    the brief unstored, and a refused one leaves the row out."""
    if inp.diff_empty or not (paths or diff):
        return None, []
    try:
        gate = await call(
            "code.test_gate",
            {
                "org": inp.org,
                "namespace": inp.ns,
                "files": paths[:SEED_FILES],
                "diff": diff[:MAX_DIFF_CHARS],
                "limit": GATE_ROWS,
            },
        )
    except Exception as e:  # noqa: BLE001 — the tests to run first are advice
        if refused(e):
            return None, []
        degradations.partial("code.review_brief", "test_gate_failed", e)
        return None, [failure_cause("test_gate", e)]
    deleted = deleted_paths(inp.diff)
    every = list(gate.get("tests") or [])
    tests = [t for t in every if t.get("test_path") not in deleted]
    gone = [t for t in every if t.get("test_path") in deleted]
    total = int(gate.get("tests_total") or 0) - len(gone)
    # a gate can list none (or only deleted files) and still count tests past its rows or
    # the leads it cut: the row then names no test and counts them
    unnamed = int(gate.get("tests_unnamed") or 0)
    if not (tests or unnamed or total):
        return None, []
    picked = run_first(
        tests,
        tests_total=total,
        must_run_total=int(gate.get("must_run_total") or 0)
        - sum(1 for t in gone if t.get("must_run")),
        tests_unnamed=unnamed,
    )
    # the gate read a cut change (a changed file it did not read), cut its own walk or
    # coverage read, or may have mapped a source file's lines onto rows of another revision
    # (`moved`), or the brief has no diff to tell the files the PR deletes: the list and
    # counts are of what it read
    cut = (
        bool(set(paths) - set(gate.get("changed_files") or []))
        or len(diff) > MAX_DIFF_CHARS
        or CAUSE_TRUNCATED in (gate.get("causes") or [])
        or moved
        or not inp.diff
    )
    return {"kind": "run_first", **picked, **({"cut": True} if cut else {})}, []


async def _settings_section(
    call: CallOp,
    inp: BriefInputs,
    settings: list[tuple[str, str]],
) -> dict[str, Any]:
    if not settings:
        return section(EMPTY, verdict="none", epistemic="exact")
    results = await asyncio.gather(
        *(
            call(
                "code.setting_facts",
                {"org": inp.org, "namespace": inp.ns, "name": n, "history_limit": 3},
            )
            for n, _ in settings
        ),
        return_exceptions=True,
    )
    rows: list[dict[str, Any]] = []
    causes: list[str] = []
    unread: dict[str, int] = {}
    left = 0  # settings an op refused to read: a cap
    for (name, source), res in zip(settings, results, strict=True):
        if isinstance(res, BaseException):
            if refused(res):
                left += 1
            else:
                degradations.partial("code.review_brief", "setting_facts_failed", res)
                causes.append(failure_cause("setting_facts", res))
            continue
        # a read the op failed open (`randomizer_unread`): its part of the row is unread
        for c in res.get("causes") or []:
            if str(c).endswith("_unread"):
                unread[str(c)] = unread.get(str(c), 0) + 1
        rand = dict(res.get("randomized_in_ci") or {})
        hist = list(res.get("history") or [])
        rows.append(
            {
                "name": name,
                "source": source,
                "verdict": str(res.get("verdict") or "unknown"),
                "tier": str(res.get("tier") or ""),
                "randomized_in_ci": bool(rand.get("randomized") or rand.get("sampler")),
                "history_entries": len(hist),
                "last_change": str((hist[0] or {}).get("version") or "") if hist else "",
                "tests_total": int(res.get("tests_total") or 0),
            }
        )
    causes += [f"{c}:{n}" for c, n in unread.items()]
    out = section(
        SERVED,
        verdict=settings_verdict(rows),
        epistemic="exact" if rows else "lower_bound",
        causes=causes,
        rows=rows,
        failed=causes,  # every cause here is a read that raised
    )
    _cut(out, NOT_READ, left)
    _cut(out, UNDECIDED, sum(1 for r in rows if r["verdict"] == "unknown"))
    return out


# Copied: the brief's modules import no server.code.api
# (test_review_brief_builder_imports_no_handler_or_operation).
# not a setting: CodeSymbolHistoryInput.name's max_length
HISTORY_NAME_MAX = 300


def _history_name(name: str, path: str) -> str:
    """`path:name` when that form parses back to them and fits the op's name bound, else the
    bare name."""
    form = f"{path}:{name}"
    carried = len(form) <= HISTORY_NAME_MAX and _parse_file_symbol(form) == (path, name)
    return form if carried else name


# `_tracker_gate`: a tracker the brief may carry rows of, one it may not, and an
# unread classification (closed too, and the brief is not stored, so the next read
# builds it again)
TRACKER_OPEN, TRACKER_CLOSED, TRACKER_UNREAD = "open", "closed", "unread"


async def _tracker_gate(org: str, ns: str, results: list[Any]) -> str:
    """Whether the brief may carry the rows of the tracker namespaces the history records
    may rest on: the one bound to the code namespace now (a record whose tracker side
    raised names none) and each one a record says it read (the binding may have moved
    since). A stored brief is read by every viewer of the code namespace, so as for the
    `qa` section, a restricted tracker's rows never enter it."""
    from server.auth.directory import ClassificationUnavailable
    from server.identity.app.namespace_classification import is_restricted
    from server.tracker.app.binding import refresh_overrides, tracker_namespace_for

    await refresh_overrides()  # the links as of the refresh interval, branches included
    trackers = {tracker_namespace_for(org, ns)} | {
        str(r.get("tracker_namespace") or "") for r in results if not isinstance(r, BaseException)
    }
    for tracker in sorted(trackers - {""}):
        try:
            if await is_restricted(org, tracker):
                return TRACKER_CLOSED
        except ClassificationUnavailable:
            return TRACKER_UNREAD
    return TRACKER_OPEN


# The symbols section's reads that decide which definitions are touched (impact's) and
# which of them the history reads: the caller counts `_pick` orders by, and the function
# rows and fan-in that find the hubs it reads last
_TOUCHED_READS = ("code.impact:", "functions_for_paths:", "caller_counts:", "fan_in:")


def _touched_failed(inp: BriefInputs, sections: dict[str, dict[str, Any]]) -> list[str]:
    """The reads the touched definitions and their order rest on that failed: the impact
    read (raised or held one back), the caller counts they are picked by, the function
    rows and fan-in that find the hubs, the drift read (a line may be on another
    definition) and the PR's diff."""
    failed = [f for f in sections["symbols"].get("failed") or [] if f.startswith(_TOUCHED_READS)]
    failed += [inp.drift_failed] if inp.drift_failed else []
    failed += [inp.diff_failed or "git_diff:unread"] if inp.diff_unread else []
    # without the mirror the diff and drift reads fail with one cause
    return list(dict.fromkeys(failed))


async def _history_section(
    call: CallOp,
    inp: BriefInputs,
    defs: list[tuple[str, str]],
    touched_failed: list[str] | None = None,
) -> dict[str, Any]:
    """The regression record of each touched definition, `defs` as (qualified name, path).
    Read by name only, a name many files define (a C++ registration's) resolves to one of
    their records, so it is read as `path:name` (`_history_name`). A record whose
    `symbol.path` is another file is `unknown`. `touched_failed` names the reads `defs`
    rests on that failed (`_touched_failed`): the records read are served with them as
    failed reads, and with no touched definition the section is failed, not `no_symbols`."""
    if touched_failed and not defs:
        return failed_of(touched_failed)
    if not defs:
        return section(EMPTY, verdict="no_symbols", epistemic="lower_bound")
    results = await asyncio.gather(
        *(
            call(
                "code.symbol_history",
                {
                    "org": inp.org,
                    "namespace": inp.ns,
                    "name": _history_name(name, path),
                    "limit": 5,
                    "before": inp.history_before,
                },
            )
            for name, path in defs
        ),
        return_exceptions=True,
    )
    rows: list[dict[str, Any]] = []
    causes: list[str] = []
    unavailable = 0
    times_unread = 0  # records read with `before` that left out their traced issues
    left = 0  # functions an op refused to read: a cap
    # a name that resolved to another file's definition reads as unknown
    results = [
        {"verdict": "unknown"}
        if isinstance(r, dict) and str((r.get("symbol") or {}).get("path") or "") not in ("", path)
        else r
        for (_, path), r in zip(defs, results, strict=True)
    ]
    listed = any(not isinstance(r, BaseException) and r.get("regression_prs") for r in results)
    gate = await _tracker_gate(inp.org, inp.ns, results) if listed else TRACKER_OPEN
    for (name, path), res in zip(defs, results, strict=True):
        if isinstance(res, BaseException):
            if refused(res):
                left += 1
            else:
                degradations.partial("code.review_brief", "symbol_history_failed", res)
                causes.append(failure_cause("symbol_history", res))
            continue
        s = dict(res.get("summary") or {})
        row: dict[str, Any] = {
            "qualified_name": name,
            "path": path,
            "verdict": str(res.get("verdict") or "unknown"),
            "prs_total": int(s.get("prs_total") or 0),
            "fix_prs": int(s.get("fix_prs") or 0),
            "named_fix_prs": int(s.get("named_fix_prs") or 0),
            "reverts": int(s.get("reverts") or 0),
            "caused_issues": len(list(s.get("caused_issues") or [])),
            "open_issues_naming": int(s.get("open_issues_naming") or 0),
            "last_touched": str(s.get("last_touched") or ""),
            "tracker": not bool(res.get("tracker_unavailable"))
            and bool(res.get("tracker_namespace")),
        }
        prs = list(res.get("regression_prs") or []) if gate == TRACKER_OPEN else []
        if prs:
            # the PRs behind the counts that make `regressions` (the op names none on a
            # row without them), each with its title and the test files it changed
            row["regression_prs"] = prs
        rows.append(row)
        # the tracker is bound and its read failed: the issues it traces are unread
        unavailable += bool(res.get("tracker_unavailable"))
        times_unread += "issue_times_unread" in (res.get("causes") or [])
    rows.sort(
        key=lambda r: (
            -(r["named_fix_prs"] + r["reverts"] + r["caused_issues"]),
            -r["fix_prs"],
            r["qualified_name"],
        )
    )
    causes += [f"tracker_unavailable:{unavailable}"] if unavailable else []
    causes += [f"issue_times_unread:{times_unread}"] if times_unread else []
    out = section(
        SERVED,
        verdict=history_verdict(rows),
        epistemic="lower_bound",
        causes=causes,
        rows=rows,
        # every cause here is a read that raised; then the reads the verdict rests on that
        # are not this section's: a failed touched-set read (the set may be short) and an
        # unread tracker classification
        failed=[
            *causes,
            *(touched_failed or []),
            *(["tracker_classification_unread"] if gate == TRACKER_UNREAD else []),
        ],
        note="touch is file-level unless `qa` is true on the row; every count is a floor",
    )
    _cut(out, NOT_READ, left)
    _cut(out, UNDECIDED, sum(1 for r in rows if r["verdict"] == "unknown"))
    return out


def _hubs(rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """The touched definitions whose name is called from at least
    `code_symbol_uses_hub_fan_in` sites outside tests (`fan_in_name` when the row has it),
    as (qualified name, path). Unlike `symbol_uses.hub_fan_in`, a row without a name count
    falls back to its own non-test count, not to one with tests: a function its tests call
    from hundreds of sites is not a hub here."""
    from server.settings import settings

    threshold = settings.code_symbol_uses_hub_fan_in
    return {
        (str(r["qualified_name"]), str(r["path"]))
        for r in rows
        if threshold and int(r.get("fan_in_name") or r.get("fan_in_nontest") or 0) >= threshold
    }


def _rank_history(
    history: dict[str, Any], blame: dict[str, Any], hubs: set[tuple[str, str]]
) -> None:
    """Order the history section by what the PR changed. A regression PR that last touched
    lines this PR deletes or replaces in the row's file carries `lines_blamed` (the lines
    the blame section blames on it in that file, summed over its ranges) and comes first in
    its row, and a row with one comes first in the section. A hub (`_hubs`) is marked `hub`;
    one whose record traces no issue and shares no blamed line comes last, as its fixes are
    mostly its callers'."""
    blamed: dict[tuple[str, int], int] = {}
    for b in blame.get("rows") or []:
        for c in b.get("candidates") or []:
            key = (str(b["path"]), int(c["pr_number"]))
            blamed[key] = blamed.get(key, 0) + int(c.get("lines_blamed") or 0)
    rows = history.get("rows") or []
    for row in rows:
        prs = row.get("regression_prs") or []
        for pr in prs:
            if lines := blamed.get((row["path"], int(pr["pr_number"]))):
                pr["lines_blamed"] = lines
        prs.sort(key=lambda pr: -int(pr.get("lines_blamed") or 0))
        if (row["qualified_name"], row["path"]) in hubs:
            row["hub"] = True

    def order(row: dict[str, Any]) -> tuple[bool, bool]:
        overlap = any(pr.get("lines_blamed") for pr in row.get("regression_prs") or [])
        quiet_hub = bool(row.get("hub")) and not row["caused_issues"] and not overlap
        return not overlap, quiet_hub

    rows.sort(key=order)


async def _blame_section(
    call: CallOp,
    inp: BriefInputs,
    ranges: list[tuple[str, int, int]],
) -> dict[str, Any]:
    if not ranges:
        return section(EMPTY, verdict="no_deleted_lines", epistemic="exact")
    if not inp.parent_sha:
        return section(EMPTY, verdict="unknown", epistemic="lower_bound", causes=["parent_unknown"])
    results = await asyncio.gather(
        *(
            call(
                "code.blame_range",
                {
                    "org": inp.org,
                    "namespace": inp.ns,
                    "path": p,
                    "start_line": s,
                    "end_line": e,
                    "to_sha": inp.parent_sha,
                    "limit": 3,
                },
            )
            for p, s, e in ranges
        ),
        return_exceptions=True,
    )
    rows: list[dict[str, Any]] = []
    causes: list[str] = []
    failed: list[str] = []
    exact = True
    left = 0  # ranges an op refused to read: a cap
    for (p, s, e), res in zip(ranges, results, strict=True):
        if isinstance(res, BaseException):
            if refused(res):
                left += 1
            else:
                degradations.partial("code.review_brief", "blame_range_failed", res)
                failed.append(failure_cause("blame_range", res))
                causes.append(failed[-1])
            exact = False
            continue
        exact = exact and str(res.get("epistemic") or "") == "exact"
        rows.append(
            {
                "path": p,
                "start": s,
                "end": e,
                "verdict": str(res.get("verdict") or "unknown"),
                "latest_pr": int(res.get("latest_pr") or 0),
                "candidates": [
                    {
                        "pr_number": int(c.get("pr_number") or 0),
                        "title": str(c.get("title") or "")[:80],
                        "merged_at": str(c.get("merged_at") or "")[:10],
                        "lines_blamed": int(c.get("lines_blamed") or 0),
                    }
                    for c in (res.get("candidates") or [])[:3]
                ],
            }
        )
        for c in res.get("causes") or []:
            if str(c) not in causes:
                causes.append(str(c))
    out = section(
        SERVED,
        verdict=blame_verdict(rows, ranges=len(ranges)),
        epistemic="exact" if exact and rows else "lower_bound",
        causes=causes,
        rows=rows,
        note="blame is exact for last touched, not for introduced",
        failed=failed,
    )
    _cut(out, NOT_READ, left)
    return out


async def _tracker_section(
    inp: BriefInputs,
    touched: list[dict[str, Any]],
    tracker_rows: Callable[..., Awaitable[tuple[str, list[dict[str, Any]]]]] | None,
) -> dict[str, Any]:
    reader = tracker_rows
    if reader is None:
        from server.code.app.index.packs import tracker_section_rows

        reader = tracker_section_rows
    try:
        status, rows = await reader(inp.org, inp.ns, inp.pr_number, touched)
    except Exception as e:  # noqa: BLE001 — the section reports its failure; the brief still serves
        degradations.partial("code.review_brief", "tracker_failed", e)
        return failed_section("tracker", e)
    if status != SERVED:
        return section(
            status,
            verdict="tracker_unavailable" if status != EMPTY else "no_record",
            epistemic="lower_bound",
        )
    return section(
        SERVED,
        verdict="record" if rows else "no_record",
        epistemic="lower_bound",
        rows=rows,
    )


RISK_NOTE = "priors for ranking hypotheses, never a gate"


async def _risk_section(
    inp: BriefInputs,
    paths: list[str],
    repo: Any,
    *,
    now: Callable[[], datetime] | None = None,
) -> dict[str, Any]:
    """`jit_risk` and `author_revert_prior` from the stored fit — one point read of
    code_index_state, then arithmetic. Lines added are counted on the diff in hand,
    files changed are the PR's paths, the author is the ledger's login (blank when the
    ledger has no row yet: the prior is then the base rate and the row says so)."""
    from server.code.app.index import risk_fit
    from server.code.domain.index import risk_calibration as rc

    no_fit = section(EMPTY, verdict="no_fit", epistemic="prior", causes=["no_fit"], note=RISK_NOTE)
    if repo is None:
        return no_fit
    try:
        fit = await risk_fit.stored_fit(repo, inp.org, inp.ns)
    except Exception as e:  # noqa: BLE001 — the section reports its failure; the brief still serves
        degradations.partial("code.review_brief", "risk_failed", e)
        return failed_section("risk_fit", e)
    if fit is None:
        return no_fit
    lines_added = rc.lines_added_in(inp.diff)
    files_changed = len(paths)
    scored = rc.score(fit, lines_added=lines_added, files_changed=files_changed, author=inp.author)
    holdout = dict(fit.get("holdout") or {})
    causes: list[str] = []
    if not scored["author_known"]:
        causes.append("author_unknown" if not scored["author"] else "author_unseen")
    from server.settings import settings

    moment = (now or (lambda: datetime.now(UTC)))()
    max_age = float(settings.code_jit_risk_max_age_days)
    stale = rc.fit_age_days(fit, moment) > max_age
    if stale:
        causes.append("fit_stale")
    rows = [
        {
            "kind": "jit_risk",
            "value": scored["jit_risk"],
            "lines_added": lines_added,
            "files_changed": files_changed,
            "author_prior": scored["author_revert_prior"],
            "base_rate": float(fit.get("base_rate") or 0.0),
            "fit_at": str(fit.get("fit_at") or ""),
            "fit_n": int(fit.get("n") or 0),
            "fit_positives": int(fit.get("positives") or 0),
            "holdout_auc": float(holdout.get("auc") or 0.0),
            "coefficients": dict(fit.get("coef") or {}),
        },
        {
            "kind": "author_revert_prior",
            "value": scored["author_revert_prior"],
            "author": scored["author"],
            "merged": scored["author_merged"],
            "reverted_or_caused": scored["author_reverted"],
            "window_months": int(fit.get("window_months") or 0),
            "smoothing_m": float(fit.get("smoothing_m") or 0.0),
        },
    ]
    return section(
        SERVED,
        verdict="scored_stale" if stale else "scored",
        epistemic="prior",
        causes=causes,
        rows=rows,
        note=RISK_NOTE,
    )


# ---------------------------------------------------------------------------
# Store + serve
# ---------------------------------------------------------------------------


def brief_row(org: str, ns: str, payload: dict[str, Any]) -> dict[str, Any]:
    from server.code.store.index import build_row

    sections = payload.get("sections") or {}
    return build_row(
        "code_review_briefs",
        org=org,
        namespace=ns,
        pr_number=int(payload["pr_number"]),
        merge_sha=str(payload.get("merge_sha") or ""),
        payload=canonical(payload),
        sections=[
            n for n in SECTION_ORDER if (sections.get(n) or {}).get("status") in (SERVED, EMPTY)
        ],
        indexed_commit=str(payload.get("indexed_commit") or ""),
        tokens=sum(int((sections.get(n) or {}).get("tokens") or 0) for n in SECTION_ORDER),
        build_ms=int(payload.get("build_ms") or 0),
    )


def mark_held_back(payload: dict[str, Any]) -> list[str]:
    """Why a build must not store `payload` (a stored brief is served without its build's
    `degraded`), marking it `HELD_BACK` when there is a reason. Call it inside the build's
    `degradations.unit()`."""
    why = []
    if failed := failed_reads(payload.get("sections") or {}):
        why.append(f"failed reads {failed}")
    if not degradations.keepable():
        why.append("a read fell back")
    if (payload.get("provenance") or {}).get("tracker") == FAILED:
        why.append("tracker failed")
    if note_may_change(str(payload.get("overlay_note") or "")):
        why.append("overlay off or partial")
    if why:
        payload[HELD_BACK] = True
    return why


async def build_for_merge(
    repo: Any,
    org: str,
    ns: str,
    *,
    git_dir: str,
    pr_number: int,
    title: str,
    merge_sha: str,
    parent_sha: str = "",
    changed_paths: list[str] | None = None,
    path_prefixes: tuple[str, ...] = (),
    call: CallOp,
    store: bool = True,
    provenance: dict[str, Any] | None = None,
    author: str = "",
    rows_at: str = "",
    gap: str = "",
    history_before: str = "",
) -> dict[str, Any]:
    """Build the brief of one merged PR from the mirror's diff and store it. Used by the
    ingest step after the pack and by the op on a miss. `provenance` rides the payload
    when given — a brief built without a ledger row says so; a ledger-backed payload
    carries no such key. The author comes from the
    caller or the ledger's row, when the PR backfill has written it (one point read);
    blank otherwise. `rows_at` is the commit the index rows of the PR's files are at: the
    ingest step passes the merge it just wrote, before it moves `git_head`; else
    `git_head`. An empty `git_dir` is a host without the mirror, and `gap` says why
    (`mirrors.history_dir`): no git is started, and a brief of a PR that changed files
    is built from the caller's file list, names the gap and is not stored.
    `history_before` bounds the history section's record (`BriefInputs`)."""
    # the brief is stored only when the reads that built it noted nothing
    with degradations.unit():
        if not author:
            author = await _ledger_author(repo, org, ns, pr_number)
        m = await merged_diff(
            repo,
            org,
            ns,
            git_dir=git_dir,
            gap=gap,
            merge_sha=merge_sha,
            parent_sha=parent_sha,
            changed_paths=list(changed_paths or []),
            path_prefixes=path_prefixes,
            rows_at=rows_at,
        )
        inp = BriefInputs(
            org=org,
            ns=ns,
            pr_number=int(pr_number),
            merge_sha=merge_sha,
            title=title,
            changed_paths=list(changed_paths or []),
            diff=m.diff,
            # an empty diff git returned counts as read
            diff_unread=bool(changed_paths and m.diff_failed),
            parent_sha=m.parent_sha,
            indexed_commit=m.head,
            path_prefixes=path_prefixes,
            author=author,
            drifted=m.drifted,
            drift_failed=m.drift_failed,
            hunks_since_merge=m.since,
            history_before=history_before,
            diff_failed=m.diff_failed,
        )
        payload = await build_brief(inp, call=call, repo=repo)
        if provenance:
            payload["provenance"] = dict(provenance)
        why = mark_held_back(payload)
        if store and why:
            logger.info("review_brief: PR %s served unstored: %s", pr_number, ", ".join(why))
            payload["stored"] = False
        elif store:
            try:
                await repo.insert_rows("code_review_briefs", [brief_row(org, ns, payload)])
            except Exception as e:  # noqa: BLE001 — served now, stored on a later call
                logger.warning(
                    "review_brief: store of PR %s failed (served unstored): %s", pr_number, e
                )
                payload["stored"] = False
        return payload


@dataclasses.dataclass(frozen=True)
class MergedDiff:
    """A merged PR's diff and where its files are on the index rows' commit (`merged_diff`)."""

    # the merge's parent, the caller's or its first; '' when unread
    parent_sha: str
    # parent..merge as git wrote it; '' when unread
    diff: str
    # why the diff was not read (`failure_cause`, `_no_mirror`); '' when read
    diff_failed: str
    # the namespace's indexed head (`git_head`); '' when unread
    head: str
    # the changed source files that differ between the merge and the rows' commit
    drifted: tuple[str, ...]
    # the `-U0` hunks since the merge of those of them whose lines can be placed
    since: dict[str, list[lines_since.Hunk]]
    # why the drift or the hunks since were not read; '' when read
    drift_failed: str


async def merged_diff(
    repo: Any,
    org: str,
    ns: str,
    *,
    git_dir: str,
    gap: str,
    merge_sha: str,
    parent_sha: str,
    changed_paths: list[str],
    path_prefixes: tuple[str, ...],
    rows_at: str = "",
    tests: bool = False,
) -> MergedDiff:
    """The merge's diff from its parent (`_merge_diff`), the indexed head, the changed
    files that drifted between the merge and `rows_at`, the commit the index rows are at
    (else the head), and the hunks since the merge of those it can place (`_hunks_since`).
    The drift of a test file is read only with `tests`: the brief reads none as a subject.
    Every read that fails or is not made on a host without the mirror (`git_dir` empty,
    `gap` why) is noted, so what it built is not kept."""
    parent, diff, diff_failed = await _merge_diff(
        git_dir, merge_sha, parent_sha, changed=bool(changed_paths), gap=gap
    )
    head = await _indexed_head(repo, org, ns)
    drifted, drift_failed = await _drift(
        git_dir,
        merge_sha,
        rows_at or head,
        [*changed_paths, *parse_diff(diff).paths],
        path_prefixes,
        gap,
        tests=tests,
    )
    # an unread diff has no line to place
    since, since_failed = (
        await _hunks_since(git_dir, merge_sha, rows_at or head, drifted) if diff else ({}, "")
    )
    return MergedDiff(parent, diff, diff_failed, head, drifted, since, drift_failed or since_failed)


async def _merge_diff(
    git_dir: str, merge_sha: str, parent: str, *, changed: bool, gap: str
) -> tuple[str, str, str]:
    """(parent, diff, why the diff was not read). `parent` is the caller's or the merge's
    first parent; the third is blank when the diff was read, else `failure_cause` or
    `_no_mirror`'s. A PR that `changed` files and whose diff was not read is noted, which
    keeps its brief unstored."""
    from server.code.app.index import gitrepo

    if not git_dir:
        return parent, "", _no_mirror("git_diff", "diff_unread", gap) if changed else ""
    if not parent:
        try:
            parent = (await gitrepo.run(git_dir, "rev-parse", f"{merge_sha}^1")).strip()
        except Exception as e:  # noqa: BLE001 — blame section degrades without it
            logger.info("review_brief: parent of %s unknown: %s", merge_sha[:12], e)
            if changed:
                degradations.partial("git_mirror", "diff_unread", e)
            return "", "", failure_cause("git_rev_parse", e)
    try:
        diff = await gitrepo.run(git_dir, "diff", "--no-renames", parent, merge_sha)
    except Exception as e:  # noqa: BLE001 — the brief still has the file list
        logger.info("review_brief: diff of %s failed: %s", merge_sha[:12], e)
        if changed:
            degradations.partial("git_mirror", "diff_unread", e)
        return parent, "", failure_cause("git_diff", e)
    return parent, diff, ""


async def _indexed_head(repo: Any, org: str, ns: str) -> str:
    """The commit the index is at (`git_head`); blank when it is unread."""
    try:
        return str(await repo.get_state(org, ns, "git_head") or "")
    except Exception as e:  # noqa: BLE001 — an unread head is blank; `_drift` names it
        degradations.partial("code_index", "head_unread", e)
        return ""


def _drift_paths(paths: list[str], prefixes: tuple[str, ...], *, tests: bool = False) -> set[str]:
    """The changed paths inside the indexed `prefixes`, tests aside unless `tests`: those a
    drift read checks."""
    return {
        p
        for p in paths
        if p and (not prefixes or p.startswith(prefixes)) and (tests or not is_test_path(p))
    }


def _no_mirror(op: str, effect: str, gap: str) -> str:
    """A mirror read not made on a host without the mirror: noted with why (`gap`, what
    `mirrors.history_dir` answered), and the cause a section names for it, `<op>:` and
    the gap's kind (`git_diff:no_git_mirror`). The note keeps the brief unstored."""
    gap = gap or NO_GIT_MIRROR
    degradations.partial("git_mirror", effect, gap)
    return f"{op}:{gap.split(':', 1)[0]}"


async def _drift(
    git_dir: str,
    side: str,
    rows_at: str,
    paths: list[str],
    prefixes: tuple[str, ...],
    gap: str = "",
    *,
    tests: bool = False,
) -> tuple[tuple[str, ...], str]:
    """(the PR's changed paths inside the indexed `prefixes`, tests aside unless `tests`,
    that differ between `side`, the commit its diff's old side is, and `rows_at`, the one the
    index rows are at, by the mirror's `git diff --name-only`; the read's failure,
    `failure_cause`, or on a host without the mirror (`git_dir` empty, `gap` why) that it
    was not made, `_no_mirror`). A line of such a file lands on a row of other code, so the
    symbols section reads a source file among them as unread, unless a merged PR's lines are
    placed there (`_hunks_since`)."""
    from server.code.app.index import gitrepo

    src = _drift_paths(paths, prefixes, tests=tests)
    if not src or side == rows_at:
        return (), ""
    if not rows_at:
        return (), "git_head:unread"  # the commit the rows are at is not known
    if not git_dir:
        return (), _no_mirror("git_diff", "drift_unread", gap)
    try:
        names = await gitrepo.run(
            git_dir,
            "--literal-pathspecs",
            "diff",
            "--name-only",
            "-z",
            "--no-renames",
            side,
            rows_at,
            "--",
            *sorted(src),
        )
    except Exception as e:  # noqa: BLE001 — the symbols section names it; the brief is not stored
        degradations.partial("git_mirror", "drift_unread", e)
        logger.info("review_brief: drift read %s..%s failed: %s", side[:12], rows_at[:12], e)
        return (), failure_cause("git_diff", e)
    return tuple(sorted(src & set(gitrepo.nul_fields(names)))), ""


# A merged brief places the lines of at most this many drifted files, read this many at a
# time; a file whose change since the merge has more hunks than this is not placed.
# not a setting: bounds on the brief's git reads, not tunables
_SINCE_FILES = 50
_SINCE_READS = 8
_SINCE_HUNKS = 10_000


async def _hunks_since(
    git_dir: str, side: str, rows_at: str, paths: tuple[str, ...]
) -> tuple[dict[str, list[lines_since.Hunk]], str]:
    """The `-U0` hunks from `side` to `rows_at` of each of the first `_SINCE_FILES` source
    files of `paths` (`is_graphed_path`: only their lines are placed on rows), by path. A
    path either commit holds no file at (deleted, renamed or added back since), or one whose
    change has more than `_SINCE_HUNKS` hunks, is left out: its lines are not placed, and it
    stays drifted. A read that fails places no file and is named, as `_drift`'s is
    (`failure_cause`): the brief is not stored."""
    from server.code.app.index import gitrepo
    from server.code.domain.index.verdicts import is_graphed_path

    wanted = [p for p in paths if is_graphed_path(p)][:_SINCE_FILES]
    if not wanted:
        return {}, ""
    gate = asyncio.Semaphore(_SINCE_READS)

    async def read(path: str) -> list[lines_since.Hunk] | None:
        async with gate:
            headers, cut = await gitrepo.file_hunk_headers(
                git_dir, side, path, rows_at, path, max_headers=_SINCE_HUNKS
            )
        return None if cut else lines_since.hunks("\n".join(headers))

    failed: list[Exception] = []
    try:
        held = await gitrepo.blob_ids_at(git_dir, [side, rows_at], set(wanted))
        present = [p for p in wanted if all(p in held.get(c, {}) for c in (side, rows_at))]
        # one failed read cancels the others
        async with asyncio.TaskGroup() as group:
            reads = [group.create_task(read(p)) for p in present]
    except* (gitrepo.GitError, OSError) as e:
        failed = list(e.exceptions)
    if failed:
        degradations.partial("git_mirror", "since_unread", failed[0])
        logger.info("review_brief: lines since %s not read: %s", side[:12], failed[0])
        return {}, failure_cause("git_diff_since", failed[0])
    since = {p: h for p, r in zip(present, reads, strict=True) if (h := r.result()) is not None}
    return since, ""


async def _drift_of_sent(
    git_dir: str,
    diff: str,
    rows_at: str,
    paths: list[str],
    prefixes: tuple[str, ...],
    gap: str = "",
) -> tuple[tuple[str, ...], str]:
    """`_drift` for a diff the caller sent, whose old side may be no commit the mirror
    holds: a changed source file is drifted when the blob its `index` line names is not
    the file at its path at `rows_at` (one `git ls-tree`), the path its lines are placed
    on. A file that arrives at its path (one the diff adds, or a rename's or a copy's
    new path) is drifted only when `rows_at` holds another file there: with none, no row
    holds its lines. A file git names with no `index` line and no hunk (a rename, a copy
    or a mode change that changes no line) has no line to place and is not drifted, nor
    is any file of a post-image sent with no diff. A file with hunks and no `index`
    line, as in a diff not made by git, cannot be placed and is drifted. On a host
    without the mirror (`git_dir` empty, `gap` why) the read is not made (`_no_mirror`)."""
    from server.code.app.index import gitrepo

    src = _drift_paths(paths, prefixes)
    if not src or not diff.strip():
        return (), ""
    if not rows_at:
        return (), "git_head:unread"
    if not git_dir:
        return (), _no_mirror("git_ls_tree", "drift_unread", gap)
    blobs = old_blobs(diff)
    try:
        listed = await gitrepo.run(
            git_dir, "--literal-pathspecs", "ls-tree", "-z", rows_at, "--", *sorted(src)
        )
    except Exception as e:  # noqa: BLE001 — the symbols section names it
        degradations.partial("git_mirror", "drift_unread", e)
        logger.info("review_brief: sent drift read at %s failed: %s", rows_at[:12], e)
        return (), failure_cause("git_ls_tree", e)
    at_rows = {}
    for entry in gitrepo.nul_fields(listed):
        meta, _, path = entry.partition("\t")
        at_rows[path] = meta.split(" ")[-1]

    def drifted(path: str) -> bool:
        if path not in blobs:
            return True
        blob, arrives = blobs[path]
        if not blob:
            return False
        if arrives:
            return path in at_rows and not at_rows[path].startswith(blob)
        return not at_rows.get(path, "").startswith(blob)

    return tuple(sorted(p for p in src if drifted(p))), ""


async def _ledger_author(repo: Any, org: str, ns: str, pr_number: int) -> str:
    """The ledger row's author, for a caller that has none; the row is one point read
    and may not exist yet. The whole ledger: the ingest briefs a merge before it moves
    the head to it, and every other caller has placed the merge inside the head."""
    try:
        facts = await repo.pr_merge_facts(org, ns, pr_number=int(pr_number), within_head=False)
    except Exception as e:  # noqa: BLE001 — the prior falls back to the base rate
        degradations.partial("code_index", "pr_author_unread", e)
        logger.info("review_brief: ledger facts read failed for PR %s: %s", pr_number, e)
        facts = None
    return str((facts or {}).get("author") or "")


def overlay_call(pr_number: int, call: CallOp) -> CallOp:
    """The op seam with the PR's number on the impact read: the post-image overlay seeds
    the functions the PR adds; every other section reads the index as it stands."""

    async def _call(op: str, body: dict[str, Any]) -> dict[str, Any]:
        if op == "code.impact":
            body = {**body, "pr_number": int(pr_number)}
        return await call(op, body)

    return _call


async def build_for_open(
    repo: Any,
    org: str,
    ns: str,
    *,
    git_dir: str,
    pr_number: int,
    title: str,
    head_sha: str,
    base_sha: str,
    changed_paths: list[str] | None = None,
    path_prefixes: tuple[str, ...] = (),
    call: CallOp,
    store: bool = True,
    author: str = "",
    diff: str | None = None,
    gap: str = "",
) -> dict[str, Any]:
    """The brief of an OPEN PR: its head on the mirror (`refs/pull/N/head`) diffed
    against its merge-base with the indexed branch, through the same builder with the
    overlay on the impact read. Stored under the head as the row's `merge_sha` key, so a
    pushed head is a miss and a rebuild; the payload says `overlay: true`, `head_sha`,
    `base_sha`, and its `merge_sha` is ''. A `diff` the caller sent replaces the
    mirror's: git reads no diff, and its drift is read off the blobs it names, since the
    base the caller names may be no commit the mirror holds. An empty `git_dir` is a
    host without the mirror, and `gap` says why (`mirrors.history_dir`): no git is
    started, and a read the brief needed names the gap and keeps it unstored."""
    # the brief is stored only when the reads that built it noted nothing
    with degradations.unit():
        from server.code.app.index import gitrepo

        sent = diff is not None
        diff_failed = ""  # why the diff was not read
        if sent and changed_paths and not diff:
            degradations.partial("code.review_brief", "diff_unread", NO_DIFF_POSTED)
        if not sent and not git_dir:
            diff = ""  # no mirror here to read it from
            if changed_paths:
                diff_failed = _no_mirror("git_diff", "diff_unread", gap)
        if diff is None:
            diff = ""
            try:
                diff = await gitrepo.run(git_dir, "diff", "--no-renames", base_sha, head_sha)
            except Exception as e:  # noqa: BLE001 — the brief still has the file list
                logger.info("review_brief: open diff of PR %s failed: %s", pr_number, e)
                if changed_paths:
                    degradations.partial("git_mirror", "diff_unread", e)
                diff_failed = failure_cause("git_diff", e)
        head = await _indexed_head(repo, org, ns)
        paths = [*(changed_paths or []), *parse_diff(diff).paths]
        drifted, drift_failed = await (
            _drift_of_sent(git_dir, diff, head, paths, path_prefixes, gap)
            if sent
            else _drift(git_dir, base_sha, head, paths, path_prefixes, gap)
        )
        diff_unread = bool(changed_paths) and not diff
        inp = BriefInputs(
            org=org,
            ns=ns,
            pr_number=int(pr_number),
            merge_sha="",
            title=title,
            changed_paths=list(changed_paths or []),
            diff=diff,
            diff_unread=diff_unread,
            parent_sha=base_sha,
            indexed_commit=head,
            path_prefixes=path_prefixes,
            author=author,
            open=True,
            head_sha=head_sha,
            drifted=drifted,
            drift_failed=drift_failed,
            diff_failed=diff_failed,
        )
        payload = await build_brief(inp, call=overlay_call(pr_number, call), repo=repo)
        payload["overlay"] = True
        payload["head_sha"] = head_sha
        payload["base_sha"] = base_sha
        why = mark_held_back(payload)
        if store and why:
            logger.info("review_brief: open PR %s served unstored: %s", pr_number, ", ".join(why))
            payload["stored"] = False
        elif store:
            try:
                await repo.insert_rows(
                    "code_review_briefs", [brief_row(org, ns, {**payload, "merge_sha": head_sha})]
                )
            except Exception as e:  # noqa: BLE001 — served now, stored on a later call
                logger.warning(
                    "review_brief: store of open PR %s failed (served unstored): %s", pr_number, e
                )
                payload["stored"] = False
        return payload
