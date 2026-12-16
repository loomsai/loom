"""`decision.pr_block`: a pull request's Loom decisions block, rendered on the server so
every client (both plugins, the CLI, the SDKs) shows the same bytes.

With the repository's offers off (its maintainers' switch, read only when the caller reads
the repository), it answers no block. The runs are the PR's linked runs, the run the call
names, the runs the sent block's `Loom-Run:` lines name, and, when no run is linked or
named, the caller's own runs on the PR's branch. Their decisions are read in the trunk,
the runs' namespaces and the named ones, each only when the caller reads it, through the
caller's read scope; then selected (`pr_block_select`), rendered and spliced (`pr_block`).
A read: nothing is stored, and the logs hold counts and ids, never body text. A part that
cannot be read names itself in `degraded`, and the answer still renders.
"""

from __future__ import annotations

import logging
from collections import Counter
from collections.abc import Awaitable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from operator import itemgetter
from typing import Final, NamedTuple, cast

from server.code.app import history, pr_decisions_state, run_links
from server.code.app.repo_scope import ReadableRepository, readable_repository
from server.code.domain.index.remote import remote_parts
from server.code.domain.index.repos import registry_unread
from server.core.background import bounded_gather, gather_or_cancel
from server.core.datetimes import to_naive_utc
from server.core.errors import NotFoundError
from server.core.logging_config import log_value
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app.readable import readable_subset
from server.memory.api.models_decision import DecisionRow
from server.memory.api.models_pr_block import (
    PRIVATE_KEYS_MAX,
    DecisionPrBlockInput,
    DecisionPrBlockOutput,
    Forge,
    PrBlockDecision,
    PrBlockElsewhere,
    PrBlockKey,
    PrBlockNotCurrent,
    PrBlockRemoved,
    PrBlockWithheld,
)
from server.memory.app.decision import AtKey, decisions_at_keys
from server.memory.app.decision_targets import Departure, KeyState, key_states
from server.memory.domain import pr_block, pr_block_select
from server.memory.domain.decision_statement import states_reason
from server.memory.domain.pr_block import BlockEntry, Found
from server.memory.domain.pr_block_select import (
    PER_RUN,
    Candidate,
    Departed,
    KeyRowFacts,
    RunsFrom,
    Selection,
    served_privacy,
    writer_row,
)
from server.memory.domain.request_repo import current_request_repo
from server.memory.store import records
from server.tasks.app import branch_runs, linked_runs, repo_ref
from server.tasks.app.run import existing_run_ids
from server.tasks.app.run_resolve import requested_run_id
from server.tasks.domain.repo_ref import RepoRef
from server.tasks.domain.run_visibility import Tier
from server.tasks.domain.session_runs import is_reserved_run_id

log = logging.getLogger(__name__)

NAMESPACE_READS: Final = 4  # not a setting: the namespaces one call reads at once
LINKED_RUNS_MAX: Final = 5  # not a setting: the linked runs a block reads
# The fewest paths at which a merged PR's stored list may have been cut by its read:
# `github.pr_files` reads 6 pages of 100, `forgejo.pr_files` 12 of 50. The row does not
# record whether the forge listed more, so a list this long counts as partial.
MERGED_FILES_FULL: Final = 600


@dataclass(frozen=True, slots=True)
class _Run:
    namespace: str  # "" for a Loom-Run id of the sent block
    run_id: str
    found_by: RunsFrom


@dataclass(frozen=True, slots=True)
class _NsRead:
    namespace: str
    at: dict[str, AtKey]  # key -> its current decision and who wrote it, for `run_of`'s keys
    run_of: dict[str, str]  # key -> its run id; "" for a sent key read by key
    facts: dict[str, list[KeyRowFacts]]  # key -> its rows in the caller's read scope
    states: dict[str, KeyState]  # sent keys with rows, none of them live
    departed: list[str]  # keys the runs recorded that no active record of theirs holds


class _Places(NamedTuple):
    """Where a run's decision may belong: each run's PRs in link order, by run id ({} when
    unread, which gives every decision to the asked PR); the changed paths known for each
    PR; the PRs whose known paths are their whole list."""

    run_prs: dict[str, list[tuple[int, datetime]]]
    paths: dict[int, list[str]]
    complete: frozenset[int]


class _Repository(NamedTuple):
    ref_text: str  # the reference as sent, else the request's repository
    ref: RepoRef
    readable: ReadableRepository | None  # None: served as a repository Loom does not index
    offers_off: bool  # its maintainers turned decision offers off


async def _repository(org: str, inp: DecisionPrBlockInput, degraded: list[str]) -> _Repository:
    """The PR's repository: 404 only for a name that resolves to no id. One the caller
    cannot read is served as one Loom does not index (no trunk, explicit links only), and
    its switch is not read. A switch that cannot be read reads as on, noted
    `switch_unread`."""
    ref_text = inp.repo.strip() or (f"repo:{rid}" if (rid := current_request_repo()) else "")
    ref = await repo_ref.resolve(org, ref_text)
    if not ref.repo_id:
        raise NotFoundError("No repository you can read has this name.")
    if registry_unread():
        degraded.append("registry_unread")
    readable = await readable_repository(org, repo=f"repo:{ref.repo_id}", namespace="")
    if readable is None or not readable.namespace:
        return _Repository(ref_text, ref, readable, False)
    try:
        switch = await pr_decisions_state.read_state(org, readable.namespace)
    except Exception as e:  # noqa: BLE001 — an unread switch degrades the answer, never offered
        log.warning("decision.pr_block: switch of %s unread: %s", log_value(readable.namespace), e)
        degraded.append("switch_unread")
        return _Repository(ref_text, ref, readable, False)
    return _Repository(ref_text, ref, readable, not switch.offers)


async def handle_decision_pr_block(inp: DecisionPrBlockInput) -> DecisionPrBlockOutput:
    org, degraded, ignored = inp.org, list[str](), list[str]()
    ref_text, ref, readable, offers_off = await _repository(org, inp, degraded)
    if offers_off:
        log.info(
            "decision.pr_block repo=%s pr=%d offers_off", log_value(ref.repo_id), inp.pr_number
        )
        return DecisionPrBlockOutput(
            forge=_forge(readable, ref_text), inactive_because=["offers_off"], degraded=degraded
        )
    trunk = readable.namespace if readable else ""
    found = pr_block.find_block(inp.body) if inp.body is not None else None
    sent = found if isinstance(found, Found) else None

    runs = await _runs(org, inp, ref.repo_id, trunk, sent, degraded, ignored)
    wanted = [*([trunk] if trunk else []), *(r.namespace for r in runs if r.namespace)]
    nss = await readable_subset(org, inp.namespace, [*wanted, *inp.namespaces])
    nss.sort(key=lambda ns: ns != trunk)  # the trunk's decision first, where a key is twice
    run_ids = [r.run_id for r in runs]
    marker = list(sent.keys) if sent else []
    scope = request_scope()
    (reads, failed), places = cast(
        tuple[tuple[list[_NsRead], int], _Places],
        await gather_or_cancel(
            _read_all(org, nss, run_ids, marker, scope),
            _places(org, ref.repo_id, trunk, inp, runs, nss, degraded),
        ),
    )
    cands, departed, unresolved, unread = await _assemble(org, reads, marker, scope)
    failed += unread
    owner = pr_block_select.owners(
        cands, inp.pr_number, places.run_prs, places.paths, places.complete
    )

    # Select, render and splice; while the body is too long, one new entry fewer.
    room = pr_block.MAX_SHOWN
    while True:
        sel = pr_block_select.select(
            cands,
            departed,
            sent,
            unresolved,
            pr=inp.pr_number,
            owner=owner,
            run_order=run_ids,
            room=room,
        )
        rendered, footer = _render(sel, sent)
        spliced = pr_block.splice(inp.body, rendered, found) if inp.body is not None else None
        if spliced is None or spliced.error != "body_too_long":
            break
        if all(c.in_block for c in sel.shown):
            break  # only sent entries left, and they never drop
        room = len(sel.kept_raw) + len(sel.shown) - 1
        if room == 0 and not sel.removed:
            # With nothing to remove, an emptied block would change nothing and only hide
            # the entry that does not fit: body_too_long. Otherwise the emptied block
            # applies the removals, and `more` counts the entry.
            break

    not_current = PrBlockNotCurrent()
    if not sel.shown and not sel.kept_raw and runs:
        not_current, unread = await _not_current(org, reads)
        failed += unread
    if failed:
        degraded.append(f"decisions_unread:{failed}")
    body, changed, body_chars = None, False, 0
    if spliced is not None:
        body_chars = len(inp.body or "") - (sent.end - sent.start if sent else 0)
        if spliced.error:
            degraded.append(spliced.error)
        body, changed = spliced.body, spliced.changed
    log.info(
        "decision.pr_block repo=%s pr=%d runs=%d shown=%d more=%d withheld=%d degraded=%s",
        log_value(ref.repo_id),
        inp.pr_number,
        len(runs),
        len(sel.shown),
        sel.more,
        len(sel.withheld),
        ",".join(degraded),
    )
    withheld = Counter(c.privacy for c in sel.withheld)
    return DecisionPrBlockOutput(
        block=rendered.text,
        hash=rendered.hash,
        offer_hash=_offer_hash(cands, runs, inp.pr_number, owner),
        preview=(
            pr_block.preview([c.entry for c in sel.shown], sel.kept_raw, footer)
            if rendered.text
            else ""
        ),
        body=body,
        changed=changed,
        body_chars=body_chars,
        decisions=[_decision(c) for c in sel.shown],
        added=[_decision(c) for c in sel.shown if not c.in_block],
        removed=[_removed(d, sent) for d in sel.removed],
        more=sel.more,
        elsewhere=PrBlockElsewhere(count=sel.elsewhere_count, prs=list(sel.elsewhere_prs)),
        withheld=PrBlockWithheld(
            private=withheld["private"],
            sensitive=withheld["sensitive"],
            private_keys=[
                PrBlockKey(key=c.key, namespace=c.namespace)
                for c in sel.withheld
                if c.privacy == "private"
            ][:PRIVATE_KEYS_MAX],
        ),
        not_current=not_current,
        redacted=rendered.redacted,
        runs=run_ids,
        runs_from=[r.found_by for r in runs],
        edited=bool(sent and sent.edited),
        forge=_forge(readable, ref_text),
        degraded=degraded,
        ignored_args=ignored,
    )


async def _runs(
    org: str,
    inp: DecisionPrBlockInput,
    repo_id: str,
    trunk: str,
    sent: Found | None,
    degraded: list[str],
    ignored: list[str],
) -> list[_Run]:
    """The runs whose decisions go in, each once, at its first source: the PR's linked
    runs the caller reads whole and the ledger still holds (the first `LINKED_RUNS_MAX` in
    namespace and run order), the run the call names, then the sent block's. Only when
    neither a linked nor a named run is found, the caller's own runs on `branch`: an offer
    sends no block and no branch, so the runs it reads decide the fallback alike."""
    runs: list[_Run] = []
    unread = False
    if inp.pr_number > 0:
        try:
            links = await run_links.for_prs(org, repo_id, [inp.pr_number])
            if not trunk:  # only links a run made itself: others come from PR history
                links = [link for link in links if link["link_source"] == "explicit"]
            # Only runs read whole go in, and a whole run's tier does not depend on the
            # presence scope: "off" asks for no presence check.
            tiers = await linked_runs.link_tiers(
                org, repo_id, {linked_runs.link_key(link): link for link in links}, scope="off"
            )
            whole = sorted(key for key, tier in tiers.items() if tier is Tier.FULL)
            # A link outlives an erased run, which takes no place.
            held = await existing_run_ids(org, {key[1:] for key in whole})
            live = [_Run(ns, rid, "linked") for _, ns, rid in whole if (ns, rid) in held]
            runs += live[:LINKED_RUNS_MAX]
        except Exception as e:  # noqa: BLE001 — an unread link degrades the answer, never fails it
            log.warning("decision.pr_block: linked runs unread: %s", e)
            unread = True
    rid = requested_run_id(inp.run_id)
    if rid and is_reserved_run_id(rid):
        ignored.append("run_id")
    elif rid:
        runs.append(_Run(inp.namespace, rid, "run"))
    if not runs and inp.branch.strip():
        try:
            names = await readable_subset(org, inp.namespace, inp.namespaces)
            mine = await branch_runs.runs_on_branch(org, names, repo_id=repo_id, branch=inp.branch)
            runs += [_Run(b.namespace, b.run_id, "branch") for b in mine]
        except Exception as e:  # noqa: BLE001 — as above
            log.warning("decision.pr_block: branch runs unread: %s", e)
            unread = True
    if unread:
        degraded.append("runs_unread")
    runs += [_Run("", b, "block") for b in (sent.run_ids if sent else ())]
    once: dict[str, _Run] = {}
    for r in runs:
        once.setdefault(r.run_id, r)
    return list(once.values())


async def _at_keys(
    org: str, ns: str, keys: list[str], scope: ReadFilters
) -> tuple[dict[str, AtKey], dict[str, list[KeyRowFacts]]]:
    """The current decision at each of `keys` in `ns` with who wrote it, and each key's
    rows in the caller's scope, read side by side."""
    if not keys:
        return {}, {}
    at, rows = cast(
        tuple[dict[str, AtKey], list[KeyRowFacts]],
        await gather_or_cancel(
            decisions_at_keys(org, ns, keys), records.key_row_facts(org, ns, keys, scope=scope)
        ),
    )
    facts: dict[str, list[KeyRowFacts]] = {}
    for f in rows:
        facts.setdefault(f.memory_key, []).append(f)
    return at, facts


async def _read_ns(
    org: str, ns: str, run_ids: list[str], marker: list[str], scope: ReadFilters
) -> _NsRead:
    """The runs' current decisions in `ns` (an earlier run claims a key first) and the
    sent keys no run names while a row of theirs is live, each with its rows in the
    caller's scope and its record's writer; the states of the sent keys whose rows are all
    gone; and the keys the runs recorded that no active record of theirs holds."""
    pairs, left = await records.run_decision_keys(org, ns, run_ids, per_run=PER_RUN)
    at, facts = await _at_keys(org, ns, sorted({k for _, k in pairs} | set(marker)), scope)
    order = {rid: i for i, rid in enumerate(run_ids)}
    run_of: dict[str, str] = {}
    for rid, key in sorted(pairs, key=lambda p: order[p[0]]):  # stable: newest first a run
        if key in at:
            run_of.setdefault(key, rid)
    for key in marker:
        if key in at and key not in run_of and any(f.live for f in facts.get(key, ())):
            run_of[key] = ""
    gone = [k for k in marker if k in facts and not any(f.live for f in facts[k])]
    return _NsRead(
        ns,
        at={k: at[k] for k in run_of},
        run_of=run_of,
        facts=facts,
        states=await key_states(org, ns, gone) if gone else {},
        departed=[k for _, k in left],
    )


async def _each_namespace[T](nss: Sequence[str], reads: Iterable[Awaitable[T]]) -> list[T | None]:
    """Each read's result, one a namespace of `nss` in order, at most `NAMESPACE_READS` at
    once; None for one that failed, which degrades the answer and never fails it."""
    got = await bounded_gather(NAMESPACE_READS, reads, return_exceptions=True)
    out: list[T | None] = []
    for ns, g in zip(nss, got, strict=True):
        if isinstance(g, BaseException):
            log.warning("decision.pr_block: %s unread: %s", log_value(ns), g)
            out.append(None)
        else:
            out.append(g)
    return out


async def _read_all(
    org: str, nss: list[str], run_ids: list[str], marker: list[str], scope: ReadFilters
) -> tuple[list[_NsRead], int]:
    """Each namespace's read, in `nss` order, and how many failed."""
    got = await _each_namespace(nss, (_read_ns(org, ns, run_ids, marker, scope) for ns in nss))
    reads = [g for g in got if g is not None]
    return reads, len(got) - len(reads)


async def _places(
    org: str,
    repo_id: str,
    trunk: str,
    inp: DecisionPrBlockInput,
    runs: list[_Run],
    nss: list[str],
    degraded: list[str],
) -> _Places:
    """The runs' PRs, then the changed paths known for those PRs."""
    run_prs = await _run_prs(org, repo_id, trunk, runs, nss, degraded)
    return _Places(run_prs, *await _pr_paths(org, trunk, inp, run_prs, degraded))


async def _run_prs(
    org: str, repo_id: str, trunk: str, runs: list[_Run], nss: list[str], degraded: list[str]
) -> dict[str, list[tuple[int, datetime]]]:
    """Each run's PRs in the repository in link order, by run id; {} when unread. A run
    the sent block names by id alone is looked for in each namespace read (`nss`), where
    its decisions are read, and an id two of them hold is one run here, as in the
    decision reads: a PR it linked in both counts once, at its first link. With no
    readable trunk, only the PRs a run linked itself: a trailer marker comes from the
    repository's PR history, which the caller may not read."""
    pairs = [(ns, r.run_id) for r in runs for ns in ([r.namespace] if r.namespace else nss)]
    try:
        found = await run_links.prs_of_runs(org, repo_id, pairs, explicit_only=not trunk)
    except Exception as e:  # noqa: BLE001 — unread link order degrades the answer
        log.warning("decision.pr_block: run links unread: %s", e)
        degraded.append("links_unread")
        return {}
    first: dict[str, dict[int, datetime]] = {}  # run id -> PR -> its first link
    for (_, run_id), prs in found.items():
        links = first.setdefault(run_id, {})
        for n, at in prs:
            links[n] = min(at, links.get(n, at))
    return {run_id: sorted(links.items(), key=itemgetter(1)) for run_id, links in first.items()}


async def _pr_paths(
    org: str,
    trunk: str,
    inp: DecisionPrBlockInput,
    run_prs: dict[str, list[tuple[int, datetime]]],
    degraded: list[str],
) -> tuple[dict[int, list[str]], frozenset[int]]:
    """The changed paths known for each PR a decision may belong to, and the PRs whose
    known paths are their whole list: the asked PR's from its client, whole unless the
    client says it may miss some; a merged PR's from PR history, whole below
    `MERGED_FILES_FULL`. An open PR the call is not about has none known."""
    pr = inp.pr_number
    paths: dict[int, list[str]] = {}
    complete: set[int] = set()
    if pr and inp.pr_files:
        paths[pr] = list(inp.pr_files)
        if inp.pr_files_complete:
            complete.add(pr)
    merged = {n for prs in run_prs.values() for n, _ in prs if n != pr}
    if pr and not inp.pr_files:
        merged.add(pr)
    if trunk and merged:
        try:
            stored = await history.merged_prs_files(org, trunk, sorted(merged))
        except Exception as e:  # noqa: BLE001 — unread files leave link order to place
            log.warning("decision.pr_block: merged PR files unread: %s", e)
            degraded.append("files_unread")
        else:
            for n, files in stored.items():
                paths[n] = files
                if len(files) < MERGED_FILES_FULL:
                    complete.add(n)
    return paths, frozenset(complete)


async def _assemble(
    org: str, reads: list[_NsRead], marker: list[str], scope: ReadFilters
) -> tuple[list[Candidate], dict[str, Departed], set[str], int]:
    """One candidate per key, from the first namespace (read order) holding it live; the
    departures of the sent keys no namespace holds live; the sent keys no read resolved;
    and how many namespaces' successor reads failed."""
    cands: list[Candidate] = []
    seen: set[str] = set()
    for r in reads:
        for k, (d, writer) in r.at.items():
            rows = r.facts.get(k, ())
            if k in seen or not any(f.live for f in rows):
                continue
            seen.add(k)
            row = writer_row(writer, rows)
            cands.append(
                Candidate(
                    key=k,
                    namespace=r.namespace,
                    run_id=r.run_of[k],
                    made_at=to_naive_utc(datetime.fromisoformat(d.made_at)),
                    entry=_entry(k, d),
                    files=row.files if row else (),
                    privacy=served_privacy(row),
                    in_block=k in marker,
                )
            )
    left: dict[str, tuple[str, str, Departure]] = {}  # key -> namespace, successor, why
    for k in marker:
        if k in seen:
            continue
        for r in reads:
            if (s := r.states.get(k)) is not None and s.departure:
                left[k] = (r.namespace, s.successor_key, s.departure)
                break
    lines, unread = await _successor_lines(org, left.values(), scope)
    departed = {
        k: Departed(k, why, lines.get((ns, succ), "")) for k, (ns, succ, why) in left.items()
    }
    unresolved = {k for k in marker if k not in seen and k not in departed}
    return cands, departed, unresolved, unread


def _entry(key: str, d: DecisionRow) -> BlockEntry:
    # A decision stated with no reason is recorded with its outcome as its reasoning.
    reason = d.reasoning if states_reason({"outcome": d.outcome, "reasoning": d.reasoning}) else ""
    return BlockEntry(
        key,
        d.stage,
        d.outcome,
        d.scenario,
        reason,
        tuple(d.alternatives),
        d.realized_outcome,
        d.success,
    )


async def _successor_lines(
    org: str, left: Iterable[tuple[str, str, Departure]], scope: ReadFilters
) -> tuple[dict[tuple[str, str], str], int]:
    """The line of each decision that superseded a sent one, by (namespace, key), when the
    block may show it, and how many namespaces' reads failed: their sent keys stay
    removed, with no successor line. The successors are read once a namespace, so a long
    sent marker costs no more reads."""
    succs: dict[str, set[str]] = {}
    for ns, succ, why in left:
        if why == "superseded" and succ:
            succs.setdefault(ns, set()).add(succ)

    async def lines(ns: str, keys: list[str]) -> dict[tuple[str, str], str]:
        at, facts = await _at_keys(org, ns, keys, scope)
        return {
            (ns, k): pr_block.clean_field(a.row.outcome, pr_block.LINE_CHARS)[0]
            for k, a in at.items()
            if served_privacy(writer_row(a.writer, facts.get(k, ()))) is None
        }

    per_ns = await _each_namespace(
        list(succs), (lines(ns, sorted(keys)) for ns, keys in succs.items())
    )
    return {k: line for part in per_ns for k, line in (part or {}).items()}, per_ns.count(None)


def _render(sel: Selection, sent: Found | None) -> tuple[pr_block.Rendered, str]:
    """The block and its last line. With nothing to show, a sent block keeps its markers
    around the empty-state line, or around the footer when the length trim left entries
    out, so they are still counted; a body without one gets nothing."""
    private = len(sel.withheld)
    if sel.shown or sel.kept_raw:
        rendered = pr_block.render(
            [c.entry for c in sel.shown],
            sel.kept_raw,
            more=sel.more,
            private=private,
            run_ids=sel.run_ids,
        )
        return rendered, pr_block.footer_line(sel.more, private, sel.run_ids)
    if sent is not None:
        line = (
            pr_block.footer_line(sel.more, private, sel.run_ids)
            if sel.more
            else pr_block.empty_line(sel.run_ids)
        )
        return pr_block.render_empty(sel.run_ids, line), line
    return pr_block.Rendered("", "", 0), ""


def _offer_hash(cands: list[Candidate], runs: list[_Run], pr: int, owner: dict[str, int]) -> str:
    """The hash of the block a call without `body` answers from the runs every client
    sends alike, the PR's linked runs and the call's run: an offer and an apply then
    compare equal for the same decisions, whatever branch or sent block the apply read."""
    base = [r.run_id for r in runs if r.found_by in ("linked", "run")]
    sel = pr_block_select.select(
        [replace(c, in_block=False) for c in cands if c.run_id in base],
        {},
        None,
        frozenset(),
        pr=pr,
        owner=owner,
        run_order=base,
    )
    return _render(sel, None)[0].hash


async def _not_current(org: str, reads: list[_NsRead]) -> tuple[PrBlockNotCurrent, int]:
    """How the runs' decisions left, each key counted once, in the first namespace (read
    order) where it left: the keys the runs recorded that no active record of theirs holds
    any more, and their current keys with no live row; and how many namespaces failed."""

    async def left(r: _NsRead) -> dict[str, str]:
        dead = [
            k for k, rid in r.run_of.items() if rid and not any(f.live for f in r.facts.get(k, ()))
        ]
        keys = list(dict.fromkeys([*r.departed, *dead]))
        states = await key_states(org, r.namespace, keys) if keys else {}
        return {k: s.departure for k, s in states.items() if not s.live and s.departure}

    per_ns = await _each_namespace([r.namespace for r in reads], (left(r) for r in reads))
    why: dict[str, str] = {}
    for found in per_ns:
        for k, departure in (found or {}).items():
            why.setdefault(k, departure)
    counts = Counter(why.values())
    not_current = PrBlockNotCurrent(
        superseded=counts["superseded"], retired=counts["retired"], expired=counts["expired"]
    )
    return not_current, per_ns.count(None)


def _decision(c: Candidate) -> PrBlockDecision:
    return PrBlockDecision(
        key=c.key,
        namespace=c.namespace,
        stage=c.entry.stage,
        line=pr_block.clean_field(c.entry.outcome, pr_block.LINE_CHARS)[0],
    )


def _removed(d: Departed, sent: Found | None) -> PrBlockRemoved:
    line = next((e.line for e in sent.entries if e.key == d.key), "") if sent else ""
    return PrBlockRemoved(key=d.key, line=line, why=d.why, successor_line=d.successor_line)


def _forge(readable: ReadableRepository | None, ref_text: str) -> Forge:
    """Where the repository's PRs live: its configured forge when the caller reads it
    (not known for history read from git), else `github` for a
    `github.com/<owner>/<name>` reference, else not known."""
    if readable is not None:
        source: Forge = "" if readable.cfg.pr_source == "git" else readable.cfg.pr_source
        return source
    parts = remote_parts(ref_text)
    return "github" if len(parts) >= 3 and parts[0] == "github.com" else ""
