"""The decisions mined from meetings and chats that quote or name one person: what a
speaker preview lists (docs/architecture/speaker-erasure.md).

A decision quotes the person when one of its quotes is a turn of theirs at the revision
the preview read, a quote names one of their labels as its speaker, or any of its texts
holds a run of the person's words (`speaker_match.quotes_person`). It names the person
when, not quoting, a text names them (`speaker_match.names_person`). Decisions copied into
other namespaces are found too: the caller decides which it may list.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass

from server.erasure.domain.speaker_match import names_person, quotes_person
from server.knowledge.domain.discussion import normalize_name
from server.memory.app.decision_lineage import frozen_by, served
from server.memory.app.decisions import parse_record_json
from server.memory.domain.decision_statement import alternatives
from server.memory.domain.lineage import LineageEdge, MemoryKey
from server.memory.domain.trust import row_content_sha256
from server.memory.store import MemoryRow, memory_rows_by_identity_keys, records
from server.memory.store import decision_sources as store

_SERVED_EDGES = ("live", "kept")
OUTCOME_CHARS = 200  # not a setting: wire contract of a listed outcome


@dataclass(frozen=True, slots=True)
class FoundDecision:
    key: MemoryKey  # (namespace, agent, user_id, session_id, memory_key)
    memory_id: str
    outcome: str  # the first OUTCOME_CHARS characters
    source_uri: str
    frozen_by: str  # why the row stays when its document leaves, '' when it does not
    quoting: bool
    naming: bool


def _texts(record: dict[str, object], edges: Sequence[LineageEdge]) -> list[str]:
    """Every text of a decision a run of words may sit in: its record's fields and the
    quotes of its edges."""
    fields = [str(record.get(k) or "") for k in ("scenario", "reasoning", "outcome")]
    fields += alternatives(dict(record)) + [str(record.get("decision_maker") or "")]
    fields += [q.text for e in edges for q in e.quotes]
    return [t for t in fields if t.strip()]


def _quotes_turn(
    edges: Sequence[LineageEdge],
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[str, tuple[int, frozenset[int]]],
) -> bool:
    """A quote that is the person's turn at the revision read, or names their label."""
    for e in edges:
        revision, turns = person_turn_ids.get(e.source_uri, (-1, frozenset()))
        labels = person_labels.get(e.source_uri, frozenset())
        for q in e.quotes:
            if q.turn_id is not None and e.doc_revision == revision and q.turn_id in turns:
                return True
            if q.speaker and normalize_name(q.speaker) in labels:
                return True
    return False


async def _rows(org: str, keys: Collection[MemoryKey]) -> dict[MemoryKey, MemoryRow]:
    found = await memory_rows_by_identity_keys([(org, *k) for k in keys])
    return {k6[1:]: row for k6, row in found.items() if served(row)}


async def find_decisions(
    org: str,
    doc_namespace: str,
    runs: Mapping[str, set[tuple[str, ...]]],
    *,
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[str, tuple[int, frozenset[int]]],
    needles: frozenset[tuple[str, ...]],
    include_naming: bool,
) -> list[FoundDecision]:
    """The served decisions mined from the documents of `runs` (address -> the person's
    runs of words in it) that quote the person, and with `include_naming` those that name
    them without quoting. One edge read, one row read, then per namespace of the
    decisions one record read and one author read."""
    by_key: dict[MemoryKey, list[LineageEdge]] = defaultdict(list)
    for e in await store.edges_of_documents(org, doc_namespace, sorted(runs)):
        if e.state in _SERVED_EDGES:
            by_key[e.key].append(e)
    if not by_key:
        return []
    rows = await _rows(org, by_key)
    by_ns: dict[str, list[MemoryKey]] = defaultdict(list)
    for k in rows:
        by_ns[k[0]].append(k)
    found: list[FoundDecision] = []
    for ns, keys in sorted(by_ns.items()):
        names = sorted({k[4] for k in keys})
        active = await records.active_decision_records(org, ns, names)
        record_of = {(r.memory_key, *r.identity): parse_record_json(r.record_json) for r in active}
        authors = await store.content_authors(
            org, ns, [(rows[k].memory_key, row_content_sha256(rows[k])) for k in keys]
        )
        for k in sorted(keys):
            found.extend(
                _judged(
                    k,
                    rows[k],
                    record_of.get((k[4], k[1], k[2], k[3]), {}),
                    by_key[k],
                    authors.get(k[4]),
                    runs,
                    person_labels,
                    person_turn_ids,
                    needles,
                    include_naming,
                )
            )
    return found


def _judged(
    key: MemoryKey,
    row: MemoryRow,
    record: dict[str, object],
    edges: Sequence[LineageEdge],
    author: str | None,
    runs: Mapping[str, set[tuple[str, ...]]],
    person_labels: Mapping[str, frozenset[str]],
    person_turn_ids: Mapping[str, tuple[int, frozenset[int]]],
    needles: frozenset[tuple[str, ...]],
    include_naming: bool,
) -> list[FoundDecision]:
    texts = _texts(record, edges)
    person_runs = set().union(*(runs.get(e.source_uri, set()) for e in edges))
    quoting = _quotes_turn(edges, person_labels, person_turn_ids) or quotes_person(
        texts, person_runs
    )
    naming = not quoting and include_naming and names_person(texts, needles)
    if not (quoting or naming):
        return []
    edge = next((e for e in edges if e.state == "kept"), edges[0])
    outcome = str(record.get("outcome") or "") or _value_text(row)
    return [
        FoundDecision(
            key=key,
            memory_id=row.memory_id,
            outcome=outcome[:OUTCOME_CHARS],
            source_uri=edge.source_uri,
            frozen_by=frozen_by(row, edge, content_author=author),
            quoting=quoting,
            naming=naming,
        )
    ]


async def citing_counts(
    org: str, doc_namespace: str, uris: Sequence[str], *, excluding: Collection[str]
) -> dict[str, int]:
    """address -> the served edges citing it whose decision is not in `excluding` (memory
    ids): the other decisions a retitle marks "source changed". One edge read."""
    if not uris:
        return {}
    counts: dict[str, int] = defaultdict(int)
    for e in await store.edges_of_documents(org, doc_namespace, sorted(set(uris))):
        if e.state in _SERVED_EDGES and e.memory_id not in excluding:
            counts[e.source_uri] += 1
    return dict(counts)


def _value_text(row: MemoryRow) -> str:
    value = row.value
    if isinstance(value, dict):
        return str(value.get("outcome") or "")
    return value if isinstance(value, str) else ""


__all__ = ["OUTCOME_CHARS", "FoundDecision", "citing_counts", "find_decisions"]
