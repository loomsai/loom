"""Held credential-shaped values of documents (`loom.knowledge_held_items`): one row per
(document, detected value), keyed by the value's HMAC under the deployment's hold key.
The stored text holds a placeholder where the value was, and the row keeps the value
sealed (`knowledge.held_span`), a short preview with every value masked, and where its
placeholders stand in the revision it describes. A person's decision (`released`,
`purged`) stays on the row, and the next write of the same value follows it
(docs/features/knowledge.md#secret-screening)."""

from __future__ import annotations

import hashlib
from bisect import bisect_right
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime
from itertools import accumulate
from typing import Any, Final

from server.core import ch_params
from server.core.ch import decision_settings, query_tag, sequential_reads
from server.core.ch_writes import encodable_row
from server.core.invisible_chars import escape_invisible
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.screen import Decision, SecretSpan
from server.memory.domain.sensitivity import mask_high

TABLE: Final = "loom.knowledge_held_items"
PREVIEW_CHARS: Final = 300  # not a setting: the characters a preview keeps around a placeholder
# not a setting: the rows one statement of a read takes; a read pages past it (`_paged`)
_PAGE = 1_000
STATES: Final = ("held", "released", "purged")
# What a write that keeps an earlier placeholder carries of its row to the new revision.
_CARRIED_COLUMNS = (
    "match_hmac, placeholder_ref, kind, source_name, sealed_span, held_at, agent, user_id, "
    "session_id, actor, source_class"
)
# Each address's floor (`carry_decisions`); an address outside the bound array has none.
_FLOOR = "transform(source_uri, {uris:Array(String)}, {revs:Array(UInt64)}, toUInt64(0))"
# A version past the row it stores again, on ClickHouse's clock as `next_version` reads it.
_NEWER = "greatest(version + 1, toUInt64(toUnixTimestamp64Nano(now64(9))))"
# Every column but `version`: what a write that did not land puts back (`restore`).
_ROW_COLUMNS = (
    "org, namespace, source_uri, item_id, revision, chunk_idx, char_starts, preview, state, "
    f"decided_by, decided_at, removed, {_CARRIED_COLUMNS}"
)


def item_id(source_uri: str, match_hmac: str) -> str:
    """A held value's id: hex sha256 of its address and key, 24 characters. The key is an
    HMAC under the hold key, so the id names no value either."""
    return hashlib.sha256(f"{source_uri}\0{match_hmac}".encode()).hexdigest()[:24]


def preview(text: str, place: tuple[int, int]) -> str:
    """Up to PREVIEW_CHARS characters of stored `text` centred on the placeholder at
    `place`: placeholders stay as they are, anything else that reads as a credential is
    masked, and invisible characters are written as escapes."""
    start, end = place
    room = max(0, PREVIEW_CHARS - (end - start)) // 2
    lo, hi = max(0, start - room), min(len(text), end + room)
    return escape_invisible(mask_high(text[lo:hi]))


def held_rows(
    held: Sequence[SecretSpan],
    places: Sequence[tuple[int, int]],
    sealed: Sequence[str],
    *,
    text: str,
    org: str,
    namespace: str,
    source_uri: str,
    revision: int,
    chunk_of: Callable[[tuple[int, int]], int],
    author: Mapping[str, str],
    actor: str,
    source_name: str,
    at: datetime,
) -> list[dict[str, Any]]:
    """One row per distinct value among `held` (aligned with its placeholders `places` in
    the stored `text` and its `sealed` copies): every placeholder of the value in
    `char_starts`, the chunk that holds the first (`chunk_of` its place), a preview
    around it. The identity tuple is the document's author's."""
    starts: dict[str, list[int]] = {}
    first: dict[str, tuple[SecretSpan, tuple[int, int], str]] = {}
    for span, place, seal in zip(held, places, sealed, strict=True):
        starts.setdefault(span.match_hmac, []).append(place[0])
        first.setdefault(span.match_hmac, (span, place, seal))
    rows: list[dict[str, Any]] = []
    for key, (span, place, seal) in first.items():
        rows.append(
            encodable_row(
                {
                    "org": org,
                    "namespace": namespace,
                    "source_uri": source_uri,
                    "match_hmac": key,
                    "item_id": item_id(source_uri, key),
                    "placeholder_ref": span.ref,
                    "kind": span.kind,
                    "source_name": source_name,
                    "revision": revision,
                    "chunk_idx": chunk_of(place),
                    "char_starts": sorted(starts[key]),
                    "preview": preview(text, place),
                    "sealed_span": seal,
                    "state": "held",
                    "held_at": at,
                    "decided_by": "",
                    "decided_at": None,
                    "removed": 0,
                    "agent": author["agent"],
                    "user_id": author["user_id"],
                    "session_id": author["session_id"],
                    "actor": actor,
                    "source_class": author["source_class"],
                }
            )
        )
    return rows


def placed_again(
    rows: Sequence[Mapping[str, Any]],
    places: Mapping[str, Sequence[tuple[int, int]]],
    *,
    text: str,
    revision: int,
    chunk_of: Callable[[tuple[int, int]], int],
) -> list[dict[str, Any]]:
    """Held rows an earlier write stored (`held_by_ref`), each at `revision` of stored
    `text`, where its placeholders stand at `places` (by reference): its chunk, its
    placeholders and a preview cut from this text, so no preview keeps words the text
    lost. The value, its decision and who held it stay."""
    out: list[dict[str, Any]] = []
    for row in rows:
        at = sorted(places[str(row["placeholder_ref"])])
        out.append(
            encodable_row(
                {
                    **row,
                    "revision": revision,
                    "chunk_idx": chunk_of(at[0]),
                    "char_starts": [start for start, _ in at],
                    "preview": preview(text, at[0]),
                    "state": "held",
                    "decided_by": "",
                    "decided_at": None,
                    "removed": 0,
                }
            )
        )
    return out


def chunk_in(chunks: Sequence[Chunk]) -> Callable[[tuple[int, int]], int]:
    """`chunk_of` for a text's windows: the index of the first, by where it starts, whose
    text overlaps the place; 0 when none does (a draft has none). Built once per text, so
    a place costs a bisect: the first window whose end, or that of one before it, passes
    the place's start is the first that ends past it, and it overlaps the place unless it
    starts at or past the place's end, as every window after it then does."""
    ordered = sorted(chunks, key=lambda c: c.char_start)
    reach = list(accumulate((c.char_start + len(c.text) for c in ordered), max))

    def of(place: tuple[int, int]) -> int:
        start, end = place
        i = bisect_right(reach, start)
        return ordered[i].idx if i < len(ordered) and ordered[i].char_start < end else 0

    return of


def decided(
    row: Mapping[str, Any], state: Decision, *, at: datetime, **changed: Any
) -> dict[str, Any]:
    """`row` (every column but `version`) as a person's decision leaves it: `state`, when,
    and `changed` columns (a purge empties the sealed value and the preview). Who decided
    is not stored (`decided_by` ''): the op's audit row names them, so no row here holds a
    person for a user erasure to find."""
    return encodable_row(
        {**row, **changed, "state": state, "decided_by": "", "decided_at": at, "removed": 0}
    )


async def insert_held(rows: Sequence[dict[str, Any]], *, ch: _CHClient | None = None) -> int:
    """The held rows of one write (one namespace's documents), each a new version of its
    key past every row of the namespace, in one insert; the version they took, 0 for
    none."""
    if not rows:
        return 0
    client = ch or _default_client()
    key = {c: rows[0][c] for c in ("org", "namespace")}
    version = await next_version(client, TABLE, key)
    await client.insert(
        TABLE, [{**r, "version": version} for r in rows], settings={"async_insert": 0}
    )
    return version


async def stored_rows(
    org: str,
    namespace: str,
    keys: Collection[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The stored rows of `keys` ((source_uri, match_hmac) pairs), every column but
    `version`: the rows a write's held rows replace, which `restore` puts back when its
    document row does not land; one statement for each list of keys a parameter carries.
    A decision statement: a row it misses is lost to a write that fails."""
    client = ch or _default_client()
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(set(keys))):
        with query_tag("knowledge.screen.replaced"):
            rows = await client.query_all(
                f"SELECT {_ROW_COLUMNS} FROM {TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND (source_uri, match_hmac) IN {keys:Array(Tuple(String, String))} "
                "AND removed = 0 LIMIT {limit:UInt32}",
                params={"org": org, "ns": namespace, "keys": part, "limit": len(part)},
                settings=decision_settings(),
            )
        out += [dict(r) for r in rows]
    return out


async def _paged(
    client: _CHClient, columns: str, where: str, params: Mapping[str, Any], tag: str
) -> list[dict[str, Any]]:
    """Every row of the namespace `params` names that `where` matches, `columns` (with
    `source_uri` and `match_hmac`) of each, read `_PAGE` rows a statement in key order,
    each page after the last row of the one before: no read stops at a bound, however
    many values a document holds. A decision statement each."""
    out: list[dict[str, Any]] = []
    after = ("", "")
    while True:
        with query_tag(tag):
            rows = await client.query_all(
                f"SELECT {columns} FROM {TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                f"AND {where} AND removed = 0 "
                "AND (source_uri, match_hmac) > ({after_uri:String}, {after_key:String}) "
                "ORDER BY source_uri, match_hmac LIMIT {limit:UInt32}",
                params={**params, "after_uri": after[0], "after_key": after[1], "limit": _PAGE},
                settings=decision_settings(),
            )
        out += [dict(r) for r in rows]
        if len(rows) < _PAGE:
            return out
        after = (str(rows[-1]["source_uri"]), str(rows[-1]["match_hmac"]))


async def rows_of(
    org: str, namespace: str, source_uri: str, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """Every row of the document, every column but `version`: what a move copies to where
    the document goes. A decision statement: a row it misses leaves a placeholder with no
    value, or drops a person's decision."""
    return await _paged(
        ch or _default_client(),
        _ROW_COLUMNS,
        "source_uri = {uri:String}",
        {"org": org, "ns": namespace, "uri": source_uri},
        "knowledge.screen.moved",
    )


async def restore(
    inserted: Sequence[Mapping[str, Any]],
    replaced: Sequence[Mapping[str, Any]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Take back `inserted`, the held rows of one namespace's writes whose document rows
    did not land: `replaced`, the stored rows they replaced (`stored_rows`), inserted
    again past them, and the rows of values none replaced deleted at the revision they
    were inserted at."""
    if not inserted:
        return
    client = ch or _default_client()
    org, namespace = inserted[0]["org"], inserted[0]["namespace"]
    await insert_held([encodable_row(dict(r)) for r in replaced], ch=client)
    back = {(r["source_uri"], r["match_hmac"]) for r in replaced}
    gone = sorted(
        {
            (str(r["source_uri"]), str(r["match_hmac"]), int(r["revision"]))
            for r in inserted
            if (r["source_uri"], r["match_hmac"]) not in back
        }
    )
    for part in ch_params.chunks(gone):
        with query_tag("knowledge.screen.restore"):
            await client.execute(
                f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
                "AND (source_uri, match_hmac, revision) IN "
                "{gone:Array(Tuple(String, String, UInt64))}",
                params={"org": org, "ns": namespace, "gone": part},
            )


async def decisions_for(
    org: str, namespace: str, source_uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, Decision]]:
    """{source_uri: {match_hmac: state}} of the documents' values: what a person decided
    on each, or `held`; one statement for each list of addresses a parameter carries. A
    decision statement: what it answers lets a value back into the text."""
    client = ch or _default_client()
    out: dict[str, dict[str, Decision]] = {}
    for part in ch_params.chunks(sorted(set(source_uris))):
        rows = await _paged(
            client,
            "source_uri, match_hmac, state",
            "source_uri IN {uris:Array(String)}",
            {"org": org, "ns": namespace, "uris": part},
            "knowledge.screen.decisions",
        )
        for r in rows:
            if r["state"] in STATES:
                out.setdefault(str(r["source_uri"]), {})[str(r["match_hmac"])] = r["state"]
    return out


async def held_by_ref(
    org: str,
    namespace: str,
    source_uri: str,
    refs: Collection[str],
    *,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """The document's held rows whose placeholder reference (`screen.ref`) is among
    `refs`: the values an earlier write held that a later text of the document keeps; one
    read for each list of references a parameter carries. A decision statement: a row it
    misses keeps a preview of words the text lost, and its value goes with the revision
    that last placed it."""
    client = ch or _default_client()
    out: list[dict[str, Any]] = []
    for part in ch_params.chunks(sorted(refs)):
        out += await _paged(
            client,
            f"org, namespace, source_uri, item_id, {_CARRIED_COLUMNS}",
            "source_uri = {uri:String} AND state = 'held' "
            "AND placeholder_ref IN {refs:Array(String)}",
            {"org": org, "ns": namespace, "uri": source_uri, "refs": part},
            "knowledge.screen.carried",
        )
    return out


async def retire_absent(
    org: str,
    namespace: str,
    kept: Mapping[str, Collection[str]],
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the documents' held rows whose value their new text no longer holds a
    placeholder of (`kept`: by source_uri, the placeholder references the text holds),
    so the sealed copy and the preview of a value a document dropped go with it; one
    statement for each list of pairs a parameter carries. A released or purged row stays:
    its decision applies to the next copy of the value."""
    client = ch or _default_client()
    pairs = {uri: [(uri, ref) for ref in sorted(refs)] for uri, refs in kept.items()}

    def widths(uri: str) -> tuple[int, int]:  # the bytes a document adds to each parameter
        return ch_params.rendered_width(uri), sum(map(ch_params.rendered_width, pairs[uri]))

    for part in ch_params.chunks_multi(sorted(kept), widths=widths):
        with query_tag("knowledge.screen.retire"):
            await client.execute(
                f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
                "AND source_uri IN {uris:Array(String)} AND state = 'held' "
                "AND (source_uri, placeholder_ref) NOT IN {kept:Array(Tuple(String, String))}",
                params={
                    "org": org,
                    "ns": namespace,
                    "uris": part,
                    "kept": [p for uri in part for p in pairs[uri]],
                },
            )


async def listed(
    org: str,
    namespace: str,
    source_name: str,
    after: tuple[str, str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[dict[str, Any]]:
    """Up to `limit` held rows of the source's documents in key order after `after`, a
    (source_uri, match_hmac) position: what the held list shows of each, never the sealed
    value."""
    client = ch or _default_client()
    with query_tag("knowledge.held.list"):
        rows = await client.query_all(
            "SELECT item_id, source_uri, match_hmac, kind, revision, chunk_idx, preview, held_at "
            f"FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND source_name = {name:String} "
            "AND state = 'held' AND removed = 0 "
            "AND (source_uri, match_hmac) > ({after_uri:String}, {after_key:String}) "
            "ORDER BY source_uri, match_hmac LIMIT {limit:UInt32}",
            params={
                "org": org,
                "ns": namespace,
                "name": source_name,
                "after_uri": after[0],
                "after_key": after[1],
                "limit": limit,
            },
        )
    return [dict(r) for r in rows]


async def item(
    org: str, namespace: str, source_name: str, item_id: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    """The source's held row `item_id` names, in any state, every column; None when there
    is none. It reads the namespace's rows by their key prefix: rows exist
    only for held values, and a document that drops one deletes its row. A decision
    statement: what it answers is released or purged."""
    client = ch or _default_client()
    with query_tag("knowledge.held.item"):
        rows = await client.query_all(
            f"SELECT {_ROW_COLUMNS}, version FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND item_id = {id:String} "
            "AND source_name = {name:String} AND removed = 0 LIMIT 1",
            params={"org": org, "ns": namespace, "id": item_id, "name": source_name},
            settings=decision_settings(),
        )
    return dict(rows[0]) if rows else None


async def carry_decisions(
    org: str, namespace: str, floors: Mapping[str, int], *, ch: _CHClient | None = None
) -> None:
    """Each released or purged row of the documents at a revision below its address's
    floor (`floors`: source_uri -> revision), stored again at the floor with no
    placeholders, sealed value or preview: a purge of the versions below keeps every
    person's decision, and none of the purged revisions' text. One statement, run in
    ClickHouse; the addresses and floors fit one parameter each (`document_purge`'s
    slices). A decision statement: a row it misses loses a person's decision."""
    uris = sorted(floors)
    client = ch or _default_client()
    # Sequential: a decision inserted just before, on another replica, is read too.
    with query_tag("knowledge.held.carry"), sequential_reads():
        await client.execute(
            f"INSERT INTO {TABLE} SELECT * REPLACE ({_FLOOR} AS revision, "
            "CAST([], 'Array(UInt32)') AS char_starts, '' AS preview, '' AS sealed_span, "
            f"{_NEWER} AS version) FROM (SELECT * FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} "
            "AND source_uri IN {uris:Array(String)} AND state != 'held' AND removed = 0 "
            f"AND revision < {_FLOOR})",
            params={"org": org, "ns": namespace, "uris": uris, "revs": [floors[u] for u in uris]},
            settings=decision_settings(),
        )


async def drop_superseded(
    org: str,
    namespace: str,
    source_uri: str,
    match_hmac: str,
    version: int,
    *,
    ch: _CHClient | None = None,
) -> None:
    """Delete the versions of one value's row older than `version`, its purge's decision:
    they still hold the sealed value until a merge would drop them."""
    client = ch or _default_client()
    with query_tag("knowledge.held.purge"):
        await client.execute(
            f"DELETE FROM {TABLE} WHERE org = {{org:String}} AND namespace = {{ns:String}} "
            "AND source_uri = {uri:String} AND match_hmac = {key:String} "
            "AND version < {v:UInt64}",
            params={
                "org": org,
                "ns": namespace,
                "uri": source_uri,
                "key": match_hmac,
                "v": version,
            },
        )


async def held_counts(
    org: str,
    namespace: str,
    source_names: Collection[str],
    *,
    cap: int,
    ch: _CHClient | None = None,
) -> dict[str, int]:
    """{source_name: held rows, at most `cap`} of the sources whose documents hold a held
    value; one grouped statement for each list of names a parameter carries."""
    client = ch or _default_client()
    out: dict[str, int] = {}
    for part in ch_params.chunks(sorted(set(source_names))):
        with query_tag("knowledge.held.count"):
            rows = await client.query_all(
                f"SELECT source_name, least(count(), {{cap:UInt32}}) AS n FROM {TABLE} FINAL "
                "WHERE org = {org:String} AND namespace = {ns:String} "
                "AND source_name IN {names:Array(String)} AND state = 'held' AND removed = 0 "
                "GROUP BY source_name LIMIT {limit:UInt32}",
                params={"org": org, "ns": namespace, "names": part, "cap": cap, "limit": len(part)},
            )
        out |= {str(r["source_name"]): int(r["n"]) for r in rows}
    return out
