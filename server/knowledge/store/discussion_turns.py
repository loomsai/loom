"""`loom.discussion_turns`: the turn map of one revision of a meeting or chat document
(docs/architecture/discussion-contract.md).

One row per (namespace, source_uri, revision), its turns as parallel arrays in turn
order. A map is written after its document row, at the row's own revision, and read by
key: a read names the revisions it serves. The table is the one home of a meeting's
topic, participants, recording start and link. ClickHouse under either storage
authority.

A recording source's link switch rewrites its maps' link: a new version of each row
with the link blanked or set, copied whole from the newest version (`blank_links`,
`set_link`). The copy filters on key columns in an inner query, since the replaced
column's alias would shadow the stored one, and the caller reads the rows back:
an `INSERT … SELECT` reports no written rows.

A source's transcripts an older build wrote have no map for their revision: the
backfill finds them (`pending_documents`, an anti join of the source's live transcripts
on any version of a map at their key), and inspect counts the source's discussion
documents by the precision of their maps (`precision_counts`, `precisions_of`).
"""

from __future__ import annotations

import json
import math
import time
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Literal, NamedTuple, Protocol, TypedDict, cast

from server.core import ch_params
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.discussion import (
    AUTHOR_KINDS,
    DISCUSSION_DOC_SQL,
    AuthorKind,
    Kind,
    Participant,
    TimePrecision,
    Turn,
    TurnMap,
)

TABLE = "loom.discussion_turns"
# The columns a read without turns takes: no array of turns.
_HEADER = (
    "namespace, source_uri, revision, kind, item_type, item_time, time_precision, "
    "recording_start, recording_link, recording_files, topic, participants, "
    "confidence_available"
)
_TURNS = (
    "turn_speaker, turn_speaker_ref, turn_start_ms, turn_end_ms, turn_file, turn_said_at, "
    "turn_char_start, turn_char_end, turn_permalink, turn_confidence, turn_author_kind, "
    "low_confidence"
)
_KEYS = "(namespace, source_uri, revision) IN {keys:Array(Tuple(String, String, UInt64))}"
# A delete returns once every replica holds its mask, as the retired purge's do.
_DELETE_SETTINGS = {"lightweight_deletes_sync": 2}

# (namespace, source_uri, revision)
MapKey = tuple[str, str, int]


class MapOwner(Protocol):
    """What a map's row copies from its document row: the identity tuple, the key and the
    document id. A `DocumentRow` is one; so is a `PendingDoc`, read without the text."""

    @property
    def org(self) -> str: ...
    @property
    def namespace(self) -> str: ...
    @property
    def agent(self) -> str: ...
    @property
    def user_id(self) -> str: ...
    @property
    def session_id(self) -> str: ...
    @property
    def source_uri(self) -> str: ...
    @property
    def revision(self) -> int: ...
    @property
    def doc_id(self) -> str: ...


class TurnRow(TypedDict):
    """A full `loom.discussion_turns` row."""

    org: str
    namespace: str
    agent: str
    user_id: str
    session_id: str
    source_uri: str
    revision: int
    doc_id: str
    kind: str
    item_type: str
    item_time: datetime | None
    time_precision: str
    recording_start: datetime | None
    recording_link: str
    recording_files: int
    topic: str
    participants: str
    participant_emails: list[str]
    speaker_keys: list[str]
    confidence_available: int
    turn_speaker: list[str]
    turn_speaker_ref: list[int]
    turn_start_ms: list[int]
    turn_end_ms: list[int]
    turn_file: list[int]
    turn_said_at: list[datetime | None]
    turn_char_start: list[int]
    turn_char_end: list[int]
    turn_permalink: list[str]
    turn_confidence: list[float]
    turn_author_kind: list[str]
    low_confidence: list[tuple[int, int, float, int]]
    version: int


def _score(stored: float) -> float:
    """A confidence as written, from its Float32 column: rounded to 7 significant digits,
    about a Float32's precision, so 0.42 reads 0.42 rather than 0.41999998688697815."""
    return float(f"{stored:.7g}")


def _participant(p: Participant) -> dict[str, Any]:
    """A participant as the row's JSON holds it; `non_human`, `store_kind` and
    `edits_unattributed` only when set, so a map without them is written as a build that
    does not know the keys writes it."""
    out: dict[str, Any] = {"name": p.name, "email": p.email, "store_id": p.store_id}
    if p.non_human:
        out["non_human"] = True
    if p.store_kind:
        out["store_kind"] = p.store_kind
    if p.edits_unattributed:
        out["edits_unattributed"] = True
    return out


def turn_row(doc: MapOwner, turn_map: TurnMap, *, version: int) -> TurnRow:
    """The row of `turn_map` at `doc`'s key, with its identity and `doc_id`. An unknown
    offset is -1, an unknown time NULL and an unknown confidence NaN."""
    turns = turn_map.turns
    return TurnRow(
        org=doc.org,
        namespace=doc.namespace,
        agent=doc.agent,
        user_id=doc.user_id,
        session_id=doc.session_id,
        source_uri=doc.source_uri,
        revision=doc.revision,
        doc_id=doc.doc_id,
        kind=turn_map.kind,
        item_type=turn_map.item_type,
        item_time=turn_map.item_time,
        time_precision=turn_map.time_precision,
        recording_start=turn_map.recording_start,
        recording_link=turn_map.recording_link,
        recording_files=turn_map.recording_files,
        topic=turn_map.topic,
        participants=json.dumps([_participant(p) for p in turn_map.participants]),
        participant_emails=list(turn_map.emails()),
        speaker_keys=list(turn_map.speaker_keys()),
        confidence_available=int(turn_map.confidence_available),
        turn_speaker=[t.speaker for t in turns],
        turn_speaker_ref=[t.speaker_ref for t in turns],
        turn_start_ms=[_known(t.offset_start_ms) for t in turns],
        turn_end_ms=[_known(t.offset_end_ms) for t in turns],
        turn_file=[t.recording_file for t in turns],
        turn_said_at=[t.said_at for t in turns],
        turn_char_start=[t.char_start for t in turns],
        turn_char_end=[t.char_end for t in turns],
        turn_permalink=[t.permalink for t in turns],
        turn_confidence=[math.nan if t.asr_confidence is None else t.asr_confidence for t in turns],
        turn_author_kind=[t.author_kind for t in turns],
        low_confidence=list(turn_map.low_confidence),
        version=version,
    )


def _known(ms: int | None) -> int:
    return -1 if ms is None else ms


def _author_kinds(row: Mapping[str, Any]) -> list[AuthorKind | Literal[""]]:
    """Each turn's author kind; '' for every turn of a row whose array does not match its
    turns (one written before the column, or by a build that does not write it), and
    for a kind this build does not know."""
    kinds = list(row.get("turn_author_kind") or [])
    if len(kinds) != len(row["turn_speaker"]):
        return [""] * len(row["turn_speaker"])
    return [k if k in AUTHOR_KINDS else "" for k in kinds]


def turn_map_of(row: Mapping[str, Any], *, with_turns: bool) -> TurnMap:
    """The map a row read back holds; without `with_turns`, a read of the header columns
    only, the map has no turn and no low-confidence span."""
    people = tuple(
        Participant(
            str(p.get("name") or ""),
            str(p.get("email") or ""),
            str(p.get("store_id") or ""),
            non_human=bool(p.get("non_human")),
            store_kind=str(p.get("store_kind") or ""),
            edits_unattributed=bool(p.get("edits_unattributed")),
        )
        for p in json.loads(row.get("participants") or "[]")
    )
    turns: tuple[Turn, ...] = ()
    spans: tuple[tuple[int, int, float, int], ...] = ()
    if with_turns:
        columns = zip(
            row["turn_speaker"],
            row["turn_speaker_ref"],
            row["turn_start_ms"],
            row["turn_end_ms"],
            row["turn_file"],
            row["turn_said_at"],
            row["turn_char_start"],
            row["turn_char_end"],
            row["turn_permalink"],
            row["turn_confidence"],
            strict=True,
        )
        kinds = _author_kinds(row)
        turns = tuple(
            Turn(
                turn_id=n,
                speaker=str(speaker),
                speaker_ref=int(ref),
                offset_start_ms=None if start < 0 else int(start),
                offset_end_ms=None if end < 0 else int(end),
                said_at=as_aware_utc(said_at),
                char_start=int(char_start),
                char_end=int(char_end),
                permalink=str(permalink),
                asr_confidence=None if math.isnan(score) else _score(score),
                recording_file=int(file),
                author_kind=kinds[n - 1],
            )
            for n, (
                speaker,
                ref,
                start,
                end,
                file,
                said_at,
                char_start,
                char_end,
                permalink,
                score,
            ) in enumerate(columns, 1)
        )
        spans = tuple((int(a), int(b), _score(s), int(o)) for a, b, s, o in row["low_confidence"])
    return TurnMap(
        kind=cast(Kind, str(row["kind"])),  # the table holds what a TurnMap wrote
        item_type=str(row["item_type"]),
        item_time=as_aware_utc(row.get("item_time")),
        time_precision=cast(TimePrecision, str(row["time_precision"])),
        recording_start=as_aware_utc(row.get("recording_start")),
        recording_link=str(row.get("recording_link") or ""),
        topic=str(row.get("topic") or ""),
        participants=people,
        turns=turns,
        low_confidence=spans,
        confidence_available=bool(row.get("confidence_available")),
        recording_files=int(row.get("recording_files") or 0),
    )


async def write_turn_maps(
    items: Sequence[tuple[MapOwner, TurnMap]], *, ch: _CHClient | None = None
) -> None:
    """Insert each map at its document row's key, in one statement. Each key is one no
    map holds: a new revision's, or one its writer read empty under sequential reads."""
    if not items:
        return
    version = time.time_ns()
    rows = [turn_row(doc, tm, version=version) for doc, tm in items]
    await (ch or _default_client()).insert(
        TABLE, cast(list[dict[str, Any]], rows), settings={"async_insert": 0}
    )


async def turn_maps(
    org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> dict[tuple[str, int], TurnMap]:
    """(source_uri, revision) -> the map of each of `pairs` in `namespace` that has one."""
    found = await turn_maps_many(org, [(namespace, uri, revision) for uri, revision in pairs])
    return {(uri, revision): tm for (_ns, uri, revision), tm in found.items()}


async def turn_maps_many(
    org: str, keys: Sequence[MapKey], *, with_turns: bool = True, ch: _CHClient | None = None
) -> dict[MapKey, TurnMap]:
    """The map of each of `keys` that has one, keyed reads of a form field's worth of keys
    each; without `with_turns` the turn arrays are not read. No key, no read."""
    wanted = sorted(set(keys))
    if not wanted:
        return {}
    columns = f"{_HEADER}, {_TURNS}" if with_turns else _HEADER
    # No LIMIT: the keys bound the answer at one row each, and with a LIMIT ClickHouse
    # reads the wide columns in a second pass over the same granules.
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT {columns} FROM {TABLE} FINAL WHERE org = {{org:String}} AND {_KEYS}",
        {"org": org, "keys": wanted},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"]), int(r["revision"])): turn_map_of(
            r, with_turns=with_turns
        )
        for r in rows
    }


# S-F1: the newest map's header of each document, no array of turns.
_ITEM_ROWS = f"""SELECT source_uri, revision, topic, recording_link, participant_emails,
  recording_files
FROM {TABLE} FINAL
WHERE org = {{org:String}} AND namespace = {{ns:String}} AND source_uri IN {{uris:Array(String)}}
ORDER BY source_uri, revision DESC
LIMIT 1 BY source_uri"""


async def item_rows(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Any]]:
    """source_uri -> the newest map's topic, recording link, participant emails and
    recording file count, for each of `uris` that has a map. No uri, no read."""
    params = {"org": org, "ns": namespace, "uris": sorted(set(uris))}
    rows = await query_all_sliced(ch or _default_client(), _ITEM_ROWS, params, "uris")
    return {str(r["source_uri"]): r for r in rows}


async def has_turn_map(
    org: str, namespace: str, uri: str, revision: int, *, ch: _CHClient | None = None
) -> bool:
    """Whether any version of a map is stored at the key. A caller that writes when there
    is none reads this under `sequential_reads()`: a lagging replica would answer none."""
    row = await (ch or _default_client()).query_one(
        f"SELECT 1 AS found FROM {TABLE} WHERE org = {{org:String}}"
        " AND namespace = {namespace:String} AND source_uri = {uri:String}"
        " AND revision = {revision:UInt64} LIMIT 1",
        {"org": org, "namespace": namespace, "uri": uri, "revision": revision},
    )
    return row is not None


# The live documents of a source in a namespace: its tag.
_TAGGED = (
    "SELECT source_uri FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {namespace:String} AND has(tags, {tag:String})"
)
_PAIRS = "(source_uri, revision) IN {keys:Array(Tuple(String, UInt64))}"
# A map's newest version whole, with its link replaced: the inner query filters on the
# stored columns, never on the replaced one.
_RELINK = (
    f"INSERT INTO {TABLE} "
    "SELECT * REPLACE ({link:String} AS recording_link, {version:UInt64} AS version) "
    f"FROM (SELECT * FROM {TABLE} FINAL "
    "WHERE org = {org:String} AND namespace = {namespace:String} AND "
)


class UnlinkedKey(NamedTuple):
    """A map of a live transcript that serves no recording link, and its recording."""

    source_uri: str
    revision: int
    version: int
    item_id: str  # the store's instance id the document was read from


async def linked_keys(
    org: str, namespace: str, tag: str, *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, int, int]]:
    """(source_uri, revision, version) of up to `limit` maps of the source's documents
    (`tag`) that hold a recording link, any revision."""
    rows = await (ch or _default_client()).query_all(
        f"SELECT t.source_uri AS source_uri, t.revision AS revision, t.version AS version "
        f"FROM {TABLE} AS t FINAL "
        "WHERE t.org = {org:String} AND t.namespace = {namespace:String} "
        f"AND t.recording_link != '' AND t.source_uri IN ({_TAGGED}) "
        "LIMIT {limit:UInt32}",
        {"org": org, "namespace": namespace, "tag": tag, "limit": limit},
    )
    return [(str(r["source_uri"]), int(r["revision"]), int(r["version"])) for r in rows]


async def linked_among(
    org: str, namespace: str, keys: Sequence[tuple[str, int]], *, ch: _CHClient | None = None
) -> set[tuple[str, int]]:
    """The (source_uri, revision) of `keys` whose newest map version still holds a link."""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT source_uri, revision FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND namespace = {{namespace:String}} AND {_PAIRS} "
        "AND recording_link != ''",
        {"org": org, "namespace": namespace, "keys": [tuple(k) for k in keys]},
        "keys",
    )
    return {(str(r["source_uri"]), int(r["revision"])) for r in rows}


async def blank_links(
    org: str,
    namespace: str,
    keys: Sequence[tuple[str, int]],
    *,
    version: int,
    ch: _CHClient | None = None,
) -> None:
    """A new version, past every one of them, of each map at `keys` with no link."""
    client = ch or _default_client()
    for part in ch_params.chunks([tuple(k) for k in keys]):
        await client.execute(
            f"{_RELINK}{_PAIRS})",
            {"org": org, "namespace": namespace, "keys": part, "link": "", "version": version},
        )


async def set_link(
    org: str,
    namespace: str,
    uri: str,
    revision: int,
    link: str,
    *,
    version: int,
    ch: _CHClient | None = None,
) -> None:
    """A new version, at `version`, of the map at (uri, revision) holding `link`."""
    await (ch or _default_client()).execute(
        f"{_RELINK}source_uri = {{uri:String}} AND revision = {{revision:UInt64}})",
        {
            "org": org,
            "namespace": namespace,
            "uri": uri,
            "revision": revision,
            "link": link,
            "version": version,
        },
    )


async def unlinked_keys(
    org: str,
    namespace: str,
    tag: str,
    *,
    after: str,
    limit: int,
    ch: _CHClient | None = None,
) -> list[UnlinkedKey]:
    """Up to `limit` maps of the source's live documents (`tag`) past `after` by address,
    in address order, that hold no link and place their turns; each with the instance id
    its document was read from."""
    rows = await (ch or _default_client()).query_all(
        "SELECT t.source_uri AS source_uri, t.revision AS revision, t.version AS version, "
        f"d.item_id AS item_id FROM {TABLE} AS t FINAL "
        "INNER JOIN (SELECT source_uri, revision, "
        "JSONExtractString(metadata, 'ingested_from') AS item_id FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND superseded_at IS NULL AND has(tags, {tag:String}) "
        "AND source_uri > {after:String}) AS d "
        "ON t.source_uri = d.source_uri AND t.revision = d.revision "
        "WHERE t.org = {org:String} AND t.namespace = {namespace:String} "
        "AND t.recording_link = '' AND t.time_precision != 'section' "
        "ORDER BY t.source_uri LIMIT {limit:UInt32}",
        {"org": org, "namespace": namespace, "tag": tag, "after": after, "limit": limit},
    )
    return [
        UnlinkedKey(str(r["source_uri"]), int(r["revision"]), int(r["version"]), str(r["item_id"]))
        for r in rows
    ]


async def source_document_count(
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> int:
    """How many live transcripts the source's documents (`tag`) hold."""
    row = await (ch or _default_client()).query_one(
        "SELECT count() AS n FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        "AND superseded_at IS NULL AND has(tags, {tag:String}) "
        "AND JSONExtractString(metadata, 'ingested_format') = 'transcript'",
        {"org": org, "namespace": namespace, "tag": tag},
    )
    return int((row or {}).get("n") or 0)


class PendingDoc(NamedTuple):
    """A live transcript of a source whose revision has no map: its key, identity tuple
    and metadata, read without its text."""

    org: str
    namespace: str
    source_uri: str
    revision: int
    doc_id: str
    agent: str
    user_id: str
    session_id: str
    metadata: str
    version: int


# The source's live transcripts (`tag`) past `after` whose revision no version of a map
# names: any version means a map, so the turn side reads no FINAL.
_PENDING = (
    "FROM (SELECT source_uri, revision, doc_id, agent, user_id, session_id, metadata, version "
    "FROM loom.documents FINAL "
    "WHERE org = {org:String} AND namespace = {namespace:String} "
    "AND superseded_at IS NULL AND has(tags, {tag:String}) "
    "AND JSONExtractString(metadata, 'ingested_format') = 'transcript' "
    "AND source_uri > {after:String}) AS d "
    f"LEFT ANTI JOIN (SELECT DISTINCT source_uri, revision FROM {TABLE} "
    "WHERE org = {org:String} AND namespace = {namespace:String}) AS t "
    "ON d.source_uri = t.source_uri AND d.revision = t.revision"
)


async def pending_documents(
    org: str, namespace: str, tag: str, *, after: str, limit: int, ch: _CHClient | None = None
) -> list[PendingDoc]:
    """Up to `limit` of the source's live transcripts (`tag`) past `after` by address, in
    address order, whose revision has no map. A writer that maps them reads this under
    `sequential_reads()`: a lagging replica would show a map just written as missing."""
    rows = await (ch or _default_client()).query_all(
        "SELECT d.source_uri AS source_uri, d.revision AS revision, d.doc_id AS doc_id, "
        "d.agent AS agent, d.user_id AS user_id, d.session_id AS session_id, "
        f"d.metadata AS metadata, d.version AS version {_PENDING} "
        "ORDER BY d.source_uri LIMIT {limit:UInt32}",
        {"org": org, "namespace": namespace, "tag": tag, "after": after, "limit": limit},
    )
    return [
        PendingDoc(
            org,
            namespace,
            str(r["source_uri"]),
            int(r["revision"]),
            str(r["doc_id"]),
            str(r["agent"]),
            str(r["user_id"]),
            str(r["session_id"]),
            str(r["metadata"]),
            int(r["version"]),
        )
        for r in rows
    ]


async def pending_count(org: str, namespace: str, tag: str, *, ch: _CHClient | None = None) -> int:
    """How many of the source's live transcripts (`tag`) have no map for their revision."""
    row = await (ch or _default_client()).query_one(
        f"SELECT count() AS n {_PENDING}",
        {"org": org, "namespace": namespace, "tag": tag, "after": ""},
    )
    return int((row or {}).get("n") or 0)


async def source_max_version(
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> int:
    """The highest version of any row of the source's documents (`tag`), 0 for none. No
    FINAL: a write, a delete and a restore each add a row at a higher version, so an
    unchanged answer says none of them happened."""
    row = await (ch or _default_client()).query_one(
        "SELECT max(version) AS v FROM loom.documents "
        "WHERE org = {org:String} AND namespace = {namespace:String} AND has(tags, {tag:String})",
        {"org": org, "namespace": namespace, "tag": tag},
    )
    return int((row or {}).get("v") or 0)


def _precision_join(docs: str, turns: str = "") -> str:
    """The live documents of `docs`, each revision beside its map's precision; ''
    (join_use_nulls 0) for a revision with no map. `turns` narrows the map side."""
    return (
        "FROM (SELECT source_uri, revision FROM loom.documents FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String} "
        f"AND superseded_at IS NULL AND {docs}) AS d "
        f"LEFT JOIN (SELECT source_uri, revision, time_precision FROM {TABLE} FINAL "
        "WHERE org = {org:String} AND namespace = {namespace:String}"
        f"{turns}) AS t "
        "ON d.source_uri = t.source_uri AND d.revision = t.revision "
        "SETTINGS join_use_nulls = 0"
    )


async def precision_counts(
    org: str, namespace: str, tag: str, *, ch: _CHClient | None = None
) -> dict[str, int]:
    """The source's live meeting and chat documents (`tag`) by their map's precision:
    `turn`, `marker`, `section`, and `pending` for a revision with no map."""
    row = await (ch or _default_client()).query_one(
        "SELECT countIf(t.time_precision = 'turn') AS turn, "
        "countIf(t.time_precision = 'marker') AS marker, "
        "countIf(t.time_precision = 'section') AS section, "
        "countIf(t.time_precision = '') AS pending "
        + _precision_join("has(tags, {tag:String}) AND " + DISCUSSION_DOC_SQL),
        {"org": org, "namespace": namespace, "tag": tag},
    )
    found = row or {}
    return {k: int(found.get(k) or 0) for k in ("turn", "marker", "section", "pending")}


async def precisions_of(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, str]:
    """source_uri -> the precision of the map at its live revision, '' for none, for each
    of `uris` (at most a form field's worth) with a live document. No uri, no read."""
    if not uris:
        return {}
    wanted = "source_uri IN {uris:Array(String)}"
    rows = await (ch or _default_client()).query_all(
        "SELECT d.source_uri AS source_uri, t.time_precision AS time_precision "
        + _precision_join(wanted, " AND " + wanted),
        {"org": org, "namespace": namespace, "uris": sorted(set(uris))},
    )
    return {str(r["source_uri"]): str(r["time_precision"] or "") for r in rows}


async def topics(
    org: str, keys: Sequence[MapKey], *, ch: _CHClient | None = None
) -> dict[MapKey, str]:
    """The topic of each map of `keys` that has one. No key, no read."""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"SELECT namespace, source_uri, revision, topic FROM {TABLE} FINAL "
        f"WHERE org = {{org:String}} AND {_KEYS}",
        {"org": org, "keys": sorted(set(keys))},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"]), int(r["revision"])): str(r["topic"])
        for r in rows
        if r.get("topic")
    }


async def revisions_of(
    ch: _CHClient, org: str, namespace: str, uris: Sequence[str]
) -> set[tuple[str, int]]:
    """The (source_uri, revision) of every map stored for these addresses, any version.
    `uris` fits one bound parameter (`ch_params.chunks`)."""
    rows = await ch.query_all(
        f"SELECT DISTINCT source_uri, revision FROM {TABLE}"
        " WHERE org = {org:String} AND namespace = {namespace:String}"
        " AND source_uri IN {uris:Array(String)}",
        {"org": org, "namespace": namespace, "uris": list(uris)},
    )
    return {(str(r["source_uri"]), int(r["revision"])) for r in rows}


async def delete_revisions(
    ch: _CHClient, org: str, namespace: str, pairs: Sequence[tuple[str, int]]
) -> None:
    """Delete every version of the maps at these (source_uri, revision) pairs. `pairs`
    fits one bound parameter."""
    await ch.execute(
        f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{namespace:String}}"
        " AND (source_uri, revision) IN {pairs:Array(Tuple(String, UInt64))}",
        {"org": org, "namespace": namespace, "pairs": [tuple(p) for p in pairs]},
        settings=_DELETE_SETTINGS,
    )


__all__ = [
    "TABLE",
    "MapKey",
    "MapOwner",
    "PendingDoc",
    "TurnRow",
    "UnlinkedKey",
    "blank_links",
    "delete_revisions",
    "has_turn_map",
    "item_rows",
    "linked_among",
    "linked_keys",
    "pending_count",
    "pending_documents",
    "precision_counts",
    "precisions_of",
    "revisions_of",
    "set_link",
    "source_document_count",
    "source_max_version",
    "topics",
    "turn_map_of",
    "turn_maps",
    "turn_maps_many",
    "turn_row",
    "unlinked_keys",
    "write_turn_maps",
]
