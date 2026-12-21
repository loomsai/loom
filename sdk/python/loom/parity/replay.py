"""Replay a parity recording against a Loom deployment, at the time each query was
recorded, under tokens checked read-only.

Phase 1 (coverage) reads each mapped baseline document with `knowledge.get`, once per
token, namespace, address and time. Phase 2 (retrieval) runs each query with
`knowledge.search` once per namespace (a search at a past time reads one), folds the hits
to documents and compares Loom's first k with the baseline's. Each cell counts, by reason,
the gaps the answers' coverage blocks named (a retention window, history not yet
retained), so a document Loom lacks reads apart from one the server said it may have left
out. Every request carries `known_as_of`, the consumer `parity-replay` and a request id
derived from the inputs, so a second run of the same inputs sends the same requests. At
most `IN_FLIGHT` requests of a run are in flight. No clock is read and every result is
gathered under a deterministic key, so the report's bytes depend only on the inputs and
the answers.

Exit codes of `run`: 0 every gate passed; 1 a gate failed, or the run was refused or not
answered; 2 bad flags or input, an `--out` the report cannot be written to among them;
130 interrupted, with the report so far written.
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import itertools
import json
import logging
import os
import random
import re
import sys
from collections import Counter, defaultdict
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, TypeVar

from loom._not_applied import not_applied
from loom.errors import (
    AuthInsufficient,
    AuthInvalid,
    BackendUnavailable,
    LoomError,
    NotAppliedError,
    NotFound,
    PastTimeNotAnswered,
    ValidationError,
)
from loom.ops import PAST_TIME_OPS
from loom.parity import report
from loom.parity.identifiers import IdentifierCase, identifier_case
from loom.parity.measures import mean, overlap_at_k, rbo, recall_at_k
from loom.parity.readonly import RefusedToken, require_read_only
from loom.parity.recording import (
    DEFAULT_LABEL,
    GOVERNED,
    LABEL,
    REFERENCE_LABEL,
    IdMap,
    MapEntry,
    RecordedQuery,
    Recording,
    RecordingError,
    aware_time,
    read_id_map,
    read_recording,
)
from loom.parity.thresholds import CLASSES, IDENTIFIER_CLASSES
from loom.transport import Transport, checked_base_url

logger = logging.getLogger("loom.parity")

# The ledger's consumer column separates replay traffic.
CONSUMER: Final = "parity-replay"
# Requests in flight at once, across every token of a run.
IN_FLIGHT: Final = 4
# Passages asked per document wanted: a search counts passages, the replay documents.
CHUNK_FACTOR: Final = 3
TOP_K_MAX: Final = 100
K_MAX: Final = 100
PROGRESS_EVERY: Final = 50
# The recorded filters a replayed search sends as recorded; a query with any other is
# not comparable.
FILTER_FIELDS: Final = frozenset(
    {
        "tags",
        "tags_every",
        "exclude_tags",
        "since",
        "until",
        "uri_prefix",
        "contains",
        "contains_whole",
        "match",
        "source_classes",
        "formats",
        "block_types",
    }
)
# The fields every search sends; a server that does not apply one stops the run.
CORE_FIELDS: Final = ("namespace", "namespace_scope", "query", "top_k", "known_as_of", "rerank")
# Coverage states whose documents a search should rank as the baseline did.
COMPARED: Final = frozenset({"present", "not_found", "not_readable"})
# Coverage states of a document still upstream that the query's principal cannot read.
MISSING: Final = (*GOVERNED, "waived", "not_readable", "not_found")
# Gap reasons that say nothing of which documents an answer holds: today's title and tags
# stand in for those of then.
CONTENT_GAPS: Final = frozenset({"todays"})
_NO_GAPS: Final = frozenset[str]()
_VAR = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class ReplayOptions:
    k: int = 10
    # None: every class the recording holds.
    classes: frozenset[str] | None = None
    # None: each query's own recorded_at.
    as_of: datetime | None = None
    # Queries kept per class, drawn with `seed`; None keeps all.
    sample: int | None = None
    seed: int = 0
    identifier_gate: bool = False
    show_queries: bool = False


class ReplayStopped(Exception):
    """A refusal or a missing answer that ends the run with no report. The text names a
    query id, an op and a code, never query or document text."""

    def __init__(self, why: str) -> None:
        super().__init__(f"parity: {why}")


class InputError(ValueError):
    """A flag or token mapping the replay cannot use."""

    def __init__(self, why: str) -> None:
        super().__init__(f"parity: {why}")


class _Interrupted(Exception):
    """A KeyboardInterrupt raised in a request's task, carried to the run as an exception:
    a task that ends with KeyboardInterrupt is re-raised past the event loop."""


@dataclass(slots=True)
class ReplayResult:
    inputs: dict[str, Any]
    principals: list[dict[str, str]]
    # (principal, class) -> coverage counts.
    phase1: dict[tuple[str, str], dict[str, Any]]
    # (principal, class) -> retrieval measures and counts.
    phase2: dict[tuple[str, str], dict[str, Any]]
    # "<principal>/<class>" -> the cases of its identifier-class queries.
    identifier_cases: dict[str, list[IdentifierCase]]
    # (principal, class) -> addresses only the reference token reads.
    reach: dict[tuple[str, str], list[str]]
    # Per query that finished phase 2: outcome and request ids.
    queries: list[dict[str, Any]]
    options: ReplayOptions
    # False for an interrupted run, which judges nothing; `phase` is the phase it reached
    # and `finished` the queries that phase finished.
    complete: bool = True
    phase: int = 2
    finished: int = 0


@dataclass(frozen=True, slots=True)
class _Hit:
    """A baseline document among a query's first k: its coverage state, address and link."""

    state: str
    address: str
    link: str


@dataclass(frozen=True, slots=True)
class _Read:
    """One token's `knowledge.get` of an address: whether it found it, and the gaps the
    answer's coverage block named."""

    found: bool
    gaps: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Coverage:
    counts: Counter[str]
    # "<state>/<reason>" of each document not present whose map row names a reason.
    reasons: Counter[str]
    # The gaps the principal's reads named, once per document not found.
    gaps: Counter[str]
    top: tuple[_Hit, ...]
    lost: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class _Retrieval:
    outcome: str
    request_ids: tuple[str, ...]
    recall: float | None = None
    overlap: float | None = None
    rbo: float | None = None
    by_link: int = 0
    case: IdentifierCase | None = None
    # The gaps the searches' coverage blocks named.
    gaps: frozenset[str] = _NO_GAPS


@dataclass(slots=True)
class _Doc:
    address: str
    link: str
    chunks: list[str] = field(default_factory=list)


def label_of(q: RecordedQuery) -> str:
    """The token label a query replays under: its principal, or `default`."""
    return q.principal or DEFAULT_LABEL


def select(queries: Sequence[RecordedQuery], options: ReplayOptions) -> list[RecordedQuery]:
    """The queries of the classes asked, then `sample` of each class drawn with a generator
    seeded by `seed` and the class, kept in file order."""
    chosen = [q for q in queries if options.classes is None or q.cls in options.classes]
    if options.sample is None:
        return chosen
    keep: set[str] = set()
    for cls in CLASSES:
        ids = sorted(q.query_id for q in chosen if q.cls == cls)
        drawn = random.Random(f"{options.seed}:{cls}").sample(ids, min(options.sample, len(ids)))
        keep.update(drawn)
    return [q for q in chosen if q.query_id in keep]


def request_id(digest: str, phase: str, label: str, key: str) -> str:
    """The `X-Request-Id` of one request: the same inputs give the same id."""
    return "parity-" + hashlib.sha256(f"{digest}|{phase}|{label}|{key}".encode()).hexdigest()[:24]


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _canonical(options: ReplayOptions) -> str:
    return json.dumps(
        {
            "k": options.k,
            "classes": sorted(options.classes) if options.classes is not None else None,
            "as_of": _iso(options.as_of) if options.as_of else None,
            "sample": options.sample,
            "seed": options.seed,
            "identifier_gate": options.identifier_gate,
            "show_queries": options.show_queries,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def _not_applied_line(fields: Iterable[str]) -> str:
    # The words every Loom command prints for a field the server did not apply.
    from loom.cli_output import not_applied_line

    return not_applied_line(list(fields))


def _gaps(op: str, answer: Mapping[str, Any] | None) -> frozenset[str]:
    """The reasons the answer's coverage block gives for documents it may leave out
    (`retention_window`, `before_retained_history`, `pending`, `cut` and the rest)."""
    block = answer.get(PAST_TIME_OPS[op][1]) if answer else None
    gaps = block.get("gaps") if isinstance(block, dict) else None
    if not isinstance(gaps, list):
        return _NO_GAPS
    reasons = (g.get("reason") for g in gaps if isinstance(g, dict))
    return frozenset(r for r in reasons if isinstance(r, str) and r not in CONTENT_GAPS)


def _total(counters: Iterable[Counter[str]]) -> Counter[str]:
    total: Counter[str] = Counter()
    for counter in counters:
        total.update(counter)
    return total


def _documents(results: object) -> list[_Doc]:
    """A search's passages folded to documents by `source_uri`, in rank order."""
    docs: dict[str, _Doc] = {}
    for hit in results if isinstance(results, list) else ():
        uri = hit.get("source_uri") if isinstance(hit, dict) else None
        if not isinstance(uri, str):
            continue
        doc = docs.setdefault(uri, _Doc(uri, str(hit.get("source_link") or "")))
        doc.chunks.append(str(hit.get("content") or ""))
    return list(docs.values())


def _interleave(lists: Sequence[Sequence[_Doc]]) -> list[_Doc]:
    """Rank 1 of each namespace in order, then rank 2, each address once: the calls' scores
    do not compare, so their ranks are merged."""
    seen: set[str] = set()
    merged: list[_Doc] = []
    for rank in itertools.zip_longest(*lists):
        for doc in rank:
            if doc is not None and doc.address not in seen:
                seen.add(doc.address)
                merged.append(doc)
    return merged


async def _each(items: Sequence[T], work: Callable[[int, T], Awaitable[None]]) -> None:
    """`work(index, item)` for every item, by IN_FLIGHT workers. Each worker sends one
    request at a time, so at most IN_FLIGHT are in flight; the first failure cancels the
    rest and is raised."""
    queue = iter(enumerate(items))

    async def worker() -> None:
        try:
            for i, item in queue:
                await work(i, item)
        except KeyboardInterrupt as e:
            raise _Interrupted from e

    tasks = [asyncio.ensure_future(worker()) for _ in range(IN_FLIGHT)]
    try:
        await asyncio.gather(*tasks)
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


def _retrieved(future: asyncio.Future[bool]) -> None:
    # A read that failed stops the run; its waiters, if any, see the same error.
    if not future.cancelled():
        future.exception()


class _Run:
    """One replay's requests and the per-query results they give, keyed by the query's
    position among the selected queries."""

    def __init__(
        self,
        recording: Recording,
        id_map: IdMap,
        options: ReplayOptions,
        transports: Mapping[str, Transport],
    ) -> None:
        self.id_map = id_map
        self.options = options
        self.transports = transports
        self.digest = hashlib.sha256(
            f"{recording.sha256}|{id_map.sha256}|{_canonical(options)}".encode()
        ).hexdigest()
        self.top_k = min(TOP_K_MAX, CHUNK_FACTOR * options.k)
        # Labels that share a token read through the first of them in sorted order, so
        # each token reads an address once.
        first: dict[int, str] = {}
        self.readers = {
            label: first.setdefault(id(t), label) for label, t in sorted(transports.items())
        }
        self.reads: dict[tuple[str, str, str, str], asyncio.Future[_Read]] = {}
        self.coverage: dict[int, _Coverage] = {}
        self.retrieval: dict[int, _Retrieval] = {}

    def as_of(self, q: RecordedQuery) -> str:
        return _iso(self.options.as_of or q.recorded_at)

    async def _call(
        self, label: str, op: str, body: dict[str, Any], rid: str, query_id: str
    ) -> tuple[dict[str, Any] | None, list[str]]:
        """The answer and the sent fields it did not apply; (None, []) for a 403 or 404,
        which reads as nothing there for this token. Anything else that is not an answer
        stops the run."""
        logger.debug("%s %s %s rid=%s", op, label, body["namespace"], rid)
        answer: dict[str, Any] | None = None
        try:
            result = await self.transports[label].post_with_meta(f"/v1/{op}", body, request_id=rid)
        except NotAppliedError as e:
            ignored = list(e.fields)
        except (AuthInsufficient, NotFound):
            return None, []
        except PastTimeNotAnswered as e:
            raise ReplayStopped(_not_applied_line(e.fields)) from e
        except ValidationError as e:
            raise ReplayStopped(
                f"query {query_id}: {op} refused the request ({e.code}); fix the recording"
            ) from e
        except AuthInvalid as e:
            raise ReplayStopped(
                f"query {query_id}: {op} refused the request ({e.code}); check the token"
            ) from e
        except BackendUnavailable as e:
            raise ReplayStopped(
                f"query {query_id}: {op} was not answered ({e.code}); try again later"
            ) from e
        except LoomError as e:
            raise ReplayStopped(f"query {query_id}: {op} failed ({e.code})") from e
        else:
            answer = result.data
            ignored = not_applied(answer, body)
        if core := [f for f in ignored if f in CORE_FIELDS]:
            raise ReplayStopped(_not_applied_line(core))
        return answer, ignored

    async def _reads(
        self, label: str, namespace: str, address: str, as_of: str, query_id: str
    ) -> _Read:
        """What `label`'s token reads of the address in the namespace at `as_of`: one
        `knowledge.get` per token and key, sent under the token's reader label, which every
        query asking it awaits."""
        reader = self.readers[label]
        key = (reader, namespace, address, as_of)
        if (known := self.reads.get(key)) is not None:
            return await known
        future = self.reads[key] = asyncio.get_running_loop().create_future()
        future.add_done_callback(_retrieved)
        body = {"namespace": namespace, "source_uri": address, "known_as_of": as_of}
        rid = request_id(self.digest, "get", reader, f"{namespace}|{address}|{as_of}")
        try:
            answer, _ = await self._call(reader, "knowledge.get", body, rid, query_id)
        except Exception as e:
            future.set_exception(e)
            raise
        except BaseException:
            future.cancel()
            raise
        read = _Read(
            answer is not None and answer.get("found") is True, _gaps("knowledge.get", answer)
        )
        future.set_result(read)
        return read

    async def _present(self, label: str, entry: MapEntry, q: RecordedQuery, as_of: str) -> _Read:
        """The first read that finds the address in the map's namespace, else in the
        query's namespaces in order; else not found, with every read's gaps."""
        gaps: set[str] = set()
        for namespace in (entry.namespace,) if entry.namespace else q.namespaces:
            read = await self._reads(label, namespace, entry.address, as_of, q.query_id)
            if read.found:
                return read
            gaps |= read.gaps
        return _Read(False, frozenset(gaps))

    async def _state(
        self, q: RecordedQuery, hit_id: str, exists: bool | None
    ) -> tuple[str, frozenset[str]]:
        """The document's coverage state, and for one not found the gaps the principal's
        reads named."""
        entry = self.id_map.entries.get(hit_id)
        if exists is False or (entry is not None and entry.state == "deleted_upstream"):
            return "deleted_upstream", _NO_GAPS
        if entry is None:
            return "unmapped", _NO_GAPS
        if not entry.address:
            return entry.state, _NO_GAPS
        as_of = self.as_of(q)
        read = await self._present(label_of(q), entry, q, as_of)
        if read.found:
            return "present", _NO_GAPS
        if entry.state in GOVERNED:
            return entry.state, _NO_GAPS
        if hit_id in q.waived:
            return "waived", _NO_GAPS
        reference = REFERENCE_LABEL in self.transports
        if reference and (await self._present(REFERENCE_LABEL, entry, q, as_of)).found:
            return "not_readable", _NO_GAPS
        return "not_found", read.gaps

    async def cover(self, i: int, q: RecordedQuery) -> None:
        """Phase 1: the coverage state of every document the baseline ranked for `q`."""
        counts: Counter[str] = Counter()
        reasons: Counter[str] = Counter()
        gaps: Counter[str] = Counter()
        top: list[_Hit] = []
        lost: list[str] = []
        for rank, hit in enumerate(q.ranked):
            state, read_gaps = await self._state(q, hit.id, hit.exists)
            entry = self.id_map.entries.get(hit.id)
            address = entry.address if entry is not None else ""
            counts[state] += 1
            gaps.update(read_gaps)
            if state != "present" and entry is not None and entry.reason:
                reasons[f"{state}/{entry.reason}"] += 1
            if state == "present" and entry is not None and entry.state != "mapped":
                counts["map_stale"] += 1
            if state == "not_readable":
                lost.append(address)
            if rank < self.options.k:
                top.append(_Hit(state, address, hit.link))
        self.coverage[i] = _Coverage(counts, reasons, gaps, tuple(top), tuple(lost))

    def _body(self, q: RecordedQuery, namespace: str, as_of: str) -> dict[str, Any]:
        # Every recorded filter is on the allow-list here; the core fields come last.
        return {
            **q.filters,
            "namespace": namespace,
            "namespace_scope": "this",
            "query": q.query,
            "top_k": self.top_k,
            "known_as_of": as_of,
            "rerank": "none",
        }

    async def retrieve(self, i: int, q: RecordedQuery) -> None:
        """Phase 2: Loom's first k documents for `q` against the baseline's."""
        if not set(q.filters) <= FILTER_FIELDS:
            self.retrieval[i] = _Retrieval("not_comparable:filter_unsupported", ())
            return
        label, as_of = label_of(q), self.as_of(q)
        lists: list[list[_Doc]] = []
        ids: list[str] = []
        gaps: set[str] = set()
        for namespace in q.namespaces:
            ids.append(request_id(self.digest, "search", label, f"{q.query_id}|{namespace}"))
            body = self._body(q, namespace, as_of)
            answer, ignored = await self._call(label, "knowledge.search", body, ids[-1], q.query_id)
            if ignored:
                self.retrieval[i] = _Retrieval("not_comparable:filter_not_applied", tuple(ids))
                return
            if answer is None:
                continue
            if answer.get("reranked_by"):
                raise ReplayStopped(
                    f"query {q.query_id}: the server reranked though the replay sent rerank none"
                )
            gaps |= _gaps("knowledge.search", answer)
            lists.append(_documents(answer.get("results")))
        k = self.options.k
        docs = _interleave(lists)[:k]
        top = self.coverage[i].top
        expected = list(dict.fromkeys(h.address for h in top if h.state in COMPARED))
        got = [d.address for d in docs]
        links = {d.link for d in docs if d.link}
        self.retrieval[i] = _Retrieval(
            "measured" if lists else "not_readable",
            tuple(ids),
            recall_at_k(expected, got, k),
            overlap_at_k(expected, got, k),
            rbo(expected, got),
            sum(1 for h in top if h.state == "unmapped" and h.link in links),
            identifier_case(
                q.query_id,
                q.identifiers,
                expected,
                [(d.address, "\n".join(d.chunks)) for d in docs],
            )
            if q.cls in IDENTIFIER_CLASSES
            else None,
            frozenset(gaps),
        )

    def _counted(
        self, phase: int, total: int, work: Callable[[int, RecordedQuery], Awaitable[None]]
    ) -> Callable[[int, RecordedQuery], Awaitable[None]]:
        """`work`, with progress on standard error every PROGRESS_EVERY queries and at the
        phase's end: counts only, so standard output stays the report."""
        done = 0

        async def counted(i: int, q: RecordedQuery) -> None:
            nonlocal done
            await work(i, q)
            done += 1
            if done % PROGRESS_EVERY == 0 or done == total:
                print(f"parity: phase {phase}: {done} of {total} queries", file=sys.stderr)

        return counted

    async def phases(self, selected: Sequence[RecordedQuery], *, partial: bool) -> tuple[bool, int]:
        """Both phases; (complete, the phase reached). With `partial`, an interrupt or a
        cancellation stops the requests in flight and keeps what finished; without it,
        either propagates, an interrupt as `KeyboardInterrupt`."""
        phase = 1
        try:
            await _each(selected, self._counted(1, len(selected), self.cover))
            logger.info("phase 1: %d queries, %d reads", len(selected), len(self.reads))
            phase = 2
            await _each(selected, self._counted(2, len(selected), self.retrieve))
            logger.info("phase 2: %d queries", len(selected))
        except _Interrupted as e:
            if not partial:
                raise KeyboardInterrupt from e
            return False, phase
        except asyncio.CancelledError:
            if not partial:
                raise
            # The cancellation ends here, in the report of what finished.
            if (task := asyncio.current_task()) is not None:
                task.uncancel()
            return False, phase
        return True, phase

    def _query_row(self, q: RecordedQuery, r: _Retrieval) -> dict[str, Any]:
        row: dict[str, Any] = {
            "query_id": q.query_id,
            "principal": label_of(q),
            "class": q.cls,
            "outcome": r.outcome,
            "request_ids": list(r.request_ids),
        }
        if self.options.show_queries:
            row.update(query=q.query, filters=dict(q.filters), identifiers=list(q.identifiers))
        return row

    def result(
        self,
        recording: Recording,
        selected: Sequence[RecordedQuery],
        principals: list[dict[str, str]],
        *,
        complete: bool,
        phase: int,
    ) -> ReplayResult:
        """The per-query results folded into cells, in file order."""
        covered: defaultdict[tuple[str, str], list[_Coverage]] = defaultdict(list)
        rows: defaultdict[tuple[str, str], list[_Retrieval]] = defaultdict(list)
        cases: defaultdict[str, list[IdentifierCase]] = defaultdict(list)
        reach: dict[tuple[str, str], list[str]] = {}
        queries = []
        for i, q in enumerate(selected):
            cell = (label_of(q), q.cls)
            if (cov := self.coverage.get(i)) is not None:
                covered[cell].append(cov)
                if cov.lost:
                    reach.setdefault(cell, []).extend(cov.lost)
            if (r := self.retrieval.get(i)) is not None:
                rows[cell].append(r)
                if r.case is not None:
                    cases["/".join(cell)].append(r.case)
                queries.append(self._query_row(q, r))
        options = self.options
        chosen = options.classes if options.classes is not None else {q.cls for q in selected}
        return ReplayResult(
            inputs={
                "recording_sha256": recording.sha256,
                "map_sha256": self.id_map.sha256,
                "queries": len(recording.queries),
                "selected": len(selected),
                "k": options.k,
                "classes": [c for c in CLASSES if c in chosen],
                "as_of": _iso(options.as_of) if options.as_of else None,
                "sample": options.sample,
                "seed": options.seed,
                "identifier_gate": options.identifier_gate,
                "show_queries": options.show_queries,
                "reach_measured": REFERENCE_LABEL in self.transports,
                "single_principal": len({label_of(q) for q in selected}) == 1,
            },
            principals=principals,
            phase1={cell: _coverage_cell(c) for cell, c in covered.items()},
            phase2={cell: _retrieval_cell(r) for cell, r in rows.items()},
            identifier_cases=dict(cases),
            reach=reach,
            queries=queries,
            options=options,
            complete=complete,
            phase=phase,
            finished=len(self.coverage if phase == 1 else self.retrieval),
        )


def _coverage_cell(rows: Sequence[_Coverage]) -> dict[str, Any]:
    counts = _total(r.counts for r in rows)
    return {
        "hits": counts.total() - counts["map_stale"],
        "present": counts["present"],
        "missing": {state: counts[state] for state in MISSING if counts[state]},
        "reasons": dict(_total(r.reasons for r in rows)),
        "not_found_gaps": dict(_total(r.gaps for r in rows)),
        "unmapped": counts["unmapped"],
        "deleted_upstream": counts["deleted_upstream"],
        "map_stale": counts["map_stale"],
    }


def _retrieval_cell(rows: Sequence[_Retrieval]) -> dict[str, Any]:
    compared = [r for r in rows if not r.outcome.startswith("not_comparable")]
    measured = [r for r in compared if r.recall is not None]
    return {
        "queries": len(rows),
        "measured": len(measured),
        "not_comparable": len(rows) - len(compared),
        "not_readable": sum(1 for r in compared if r.outcome == "not_readable"),
        "no_expected": len(compared) - len(measured),
        "recall": mean(r.recall for r in measured),
        "overlap": mean(r.overlap for r in measured),
        "rbo": mean(r.rbo for r in measured),
        "unmapped_found_by_link": sum(r.by_link for r in rows),
        "gaps": dict(_total(Counter(r.gaps) for r in rows)),
    }


def _token(label: str, tokens: Mapping[str, str], default_token: str | None) -> str:
    token = tokens.get(label) or default_token
    if not token:
        raise InputError(
            f"no token for principal '{label}': map it with --principal-token {label}=env:VAR, "
            "or set the default with --principal-token default=env:VAR or LOOM_API_KEY"
        )
    return token


async def replay(
    recording: Recording,
    id_map: IdMap,
    *,
    base_url: str,
    tokens: Mapping[str, str],
    default_token: str | None,
    options: ReplayOptions,
    partial: bool = False,
) -> ReplayResult:
    """Replay the selected queries. Every token is checked read-only before any query: each
    mapped label's in sorted order, then the default token when a label replays under it.
    `tokens` maps a principal label (or `reference`) to its token; a label it does not map
    replays under `default_token`. Raises `InputError`, `RefusedToken` or `ReplayStopped`.
    A cancellation or an interrupt propagates, unless `partial` asks for what finished in
    its place, marked incomplete (`run` does)."""
    selected = select(recording.queries, options)
    if not selected:
        raise InputError("no recorded query is in the classes asked")
    try:
        server = checked_base_url(base_url)
    except LoomError as e:
        raise InputError(f"the server: {e}") from e
    labels = sorted({label_of(q) for q in selected} | ({REFERENCE_LABEL} & set(tokens)))
    token_of = {label: _token(label, tokens, default_token) for label in labels}
    checks = [(label, tokens[label]) for label in labels if label in tokens]
    if default_token and len(checks) < len(labels):
        checks.append((DEFAULT_LABEL, default_token))
    for label, token in checks:
        await require_read_only(server, label, token)
    async with contextlib.AsyncExitStack() as stack:
        made: dict[str, Transport] = {}
        for token in dict.fromkeys(token_of.values()):
            made[token] = Transport(server, token, consumer=CONSUMER)
            stack.push_async_callback(made[token].close)
        run = _Run(recording, id_map, options, {label: made[t] for label, t in token_of.items()})
        complete, phase = await run.phases(selected, partial=partial)
    principals = [
        {"label": label, "token": "mapped" if label in tokens else DEFAULT_LABEL}
        for label in labels
    ]
    return run.result(recording, selected, principals, complete=complete, phase=phase)


def _bounded(low: int, high: int | None) -> Callable[[str], int]:
    def parse(value: str) -> int:
        try:
            n = int(value)
        except ValueError:
            n = low - 1
        if n < low or (high is not None and n > high):
            raise argparse.ArgumentTypeError(
                f"takes a whole number from {low}" + (f" to {high}" if high else "")
            )
        return n

    return parse


def _classes(value: str) -> frozenset[str]:
    names = frozenset(c.strip() for c in value.split(",") if c.strip())
    if not names or not names <= set(CLASSES):
        raise argparse.ArgumentTypeError(f"takes classes among {', '.join(CLASSES)}")
    return names


def _aware(value: str) -> datetime:
    if (at := aware_time(value)) is None:
        raise argparse.ArgumentTypeError("takes an ISO 8601 time with an offset")
    return at


def add_arguments(parser: argparse.ArgumentParser) -> None:
    """The replay's flags, shared by every command that runs it, so none can drift."""
    parser.add_argument("--recording", type=Path, required=True, help="recorded queries (JSONL)")
    parser.add_argument(
        "--map", type=Path, required=True, help="each baseline id's Loom address (CSV)"
    )
    parser.add_argument(
        "--principal-token",
        action="append",
        default=[],
        metavar="LABEL=env:VAR",
        help="the variable holding the viewer token a principal label replays under "
        "(repeatable); 'default' names the default token, 'reference' the token that "
        "measures reach loss",
    )
    parser.add_argument(
        "--k", type=_bounded(1, K_MAX), default=10, help="documents compared per query"
    )
    parser.add_argument(
        "--classes", type=_classes, default=None, help="comma-separated classes to replay"
    )
    parser.add_argument(
        "--as-of",
        type=_aware,
        default=None,
        help="replay every query at this time (default: when each was recorded)",
    )
    parser.add_argument(
        "--sample", type=_bounded(1, None), default=None, help="queries replayed per class"
    )
    parser.add_argument("--seed", type=int, default=0, help="the sample's seed (default 0)")
    parser.add_argument(
        "--identifier-gate", action="store_true", help="fail the run on an identifier decoy"
    )
    parser.add_argument(
        "--show-queries", action="store_true", help="write query text into the report"
    )
    parser.add_argument("--server", default=None, help="the Loom server (default: LOOM_BASE_URL)")
    parser.add_argument(
        "--out", type=Path, default=Path("parity-report"), help="the report's folder"
    )
    parser.add_argument(
        "--json", action="store_true", help="print the JSON report in place of the summary"
    )


def options_from(args: argparse.Namespace) -> ReplayOptions:
    return ReplayOptions(
        k=args.k,
        classes=args.classes,
        as_of=args.as_of,
        sample=args.sample,
        seed=args.seed,
        identifier_gate=args.identifier_gate,
        show_queries=args.show_queries,
    )


def tokens_from(specs: Sequence[str], environ: Mapping[str, str]) -> dict[str, str]:
    """`--principal-token LABEL=env:VAR` values as label -> token. A token never sits on
    the command line, so a value other than `env:VAR` is refused, as are a repeated label
    and an unset or empty variable."""
    tokens: dict[str, str] = {}
    for spec in specs:
        label, sep, source = spec.partition("=")
        var = source.removeprefix("env:")
        # A spec with no `=` may be the token itself: it is never echoed.
        labelled = bool(sep) and LABEL.fullmatch(label) is not None
        if not labelled or source == var or not _VAR.fullmatch(var):
            raise InputError(
                f"--principal-token {label if labelled else 'LABEL'}=...: give the label and the "
                "variable holding its token as LABEL=env:VAR, never the token itself"
            )
        if label in tokens:
            raise InputError(f"--principal-token names '{label}' twice")
        token = environ.get(var, "")
        if not token.strip():
            raise InputError(f"--principal-token {label}=env:{var}: the variable is unset or empty")
        tokens[label] = token
    return tokens


def _writable(out: Path) -> Path:
    """`out`, refused unless the report can be written there: the folder, or its nearest
    parent that exists, is a directory this process may write. Nothing is created yet, so
    a refused run leaves no folder."""
    held = next((p for p in (out, *out.parents) if p.exists()), None)
    if held is None or not held.is_dir() or not os.access(held, os.W_OK | os.X_OK):
        raise InputError(f"--out {out}: the report cannot be written there")
    return out


async def run(args: argparse.Namespace, *, base_url: str, default_token: str | None) -> int:
    """Read the inputs, replay, write the report and print its summary (or, with `--json`,
    the report); the exit code. `--out` is checked before the first request. A refusal or
    a stop prints one line on standard error and writes no file; an interrupt or a
    cancellation ends here, in the report so far, marked incomplete."""
    try:
        recording = read_recording(args.recording)
        id_map = read_id_map(args.map)
        tokens = tokens_from(args.principal_token, os.environ)
        default = tokens.pop(DEFAULT_LABEL, None) or default_token
        out = _writable(Path(args.out))
        result = await replay(
            recording,
            id_map,
            base_url=base_url,
            tokens=tokens,
            default_token=default,
            options=options_from(args),
            partial=True,
        )
    except RecordingError as e:
        print(f"parity: {e}", file=sys.stderr)
        return 2
    except InputError as e:
        print(e, file=sys.stderr)
        return 2
    except (RefusedToken, ReplayStopped) as e:
        print(e, file=sys.stderr)
        return 1
    try:
        paths = report.write(result, out)
    except OSError as e:
        why = e.strerror or type(e).__name__
        print(f"parity: the report cannot be written to {out} ({why})", file=sys.stderr)
        return 2
    verdict = report.verdict(result)
    if args.json:
        sys.stdout.write(report.to_json(result))
    else:
        print(f"parity: {verdict}")
        for g in report.gates(result):
            if g.verdict == "fail":
                print(f"  {g.gate} {g.cell} {g.value} {g.threshold}")
        print("\n".join(f"  {p}" for p in paths))
    if not result.complete:
        print(
            f"parity: interrupted after {result.finished} of {result.inputs['selected']} "
            f"queries; "
            f"the report so far is in {out}, marked incomplete",
            file=sys.stderr,
        )
        return 130
    return 0 if verdict == "pass" else 1
