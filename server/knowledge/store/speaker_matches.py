"""The statements a speaker preview reads meetings and chats by: which namespaces and
documents may hold one person's turns (by the speaker keys of their turn maps), what
cannot be checked, the labels people appear under, and the titles that name them
(docs/architecture/speaker-erasure.md, Statements).

Every bound key is a speaker key (`discussion.speaker_key`); a key's kind is read with
`startsWith`, never from its shape. Only `discussion_namespaces` runs without a namespace
list, so it alone carries `not_reserved_sql`: the caller has cleared every other list of
reserved names. `FINAL` only where a read needs a document's head; the turn-map reads that
fold versions themselves (DISTINCT, GROUP BY) go without it.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Any

from server.core.naming import not_reserved_sql
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.discussion import DISCUSSION_DOC_SQL

_DISCUSSION = DISCUSSION_DOC_SQL
_NOT_RESERVED = not_reserved_sql("namespace")
# not a setting: 500 namespaces x 200 sources, the most S3m answers
_COUNT_ROWS = 100_000

# S0: namespaces with a turn map, or with a discussion document live, deleted or not yet
# mapped. No FINAL on documents: any stored version names its namespace.
DISCUSSION_NAMESPACES = f"""SELECT namespace FROM (
    SELECT namespace FROM loom.discussion_turns
    WHERE org = {{org:String}} AND {_NOT_RESERVED} GROUP BY namespace
    UNION DISTINCT
    SELECT namespace FROM loom.documents
    WHERE org = {{org:String}} AND {_NOT_RESERVED} AND {_DISCUSSION} GROUP BY namespace
)
ORDER BY namespace LIMIT {{limit:UInt32}}"""

# S1 / S1d: heads, live or deleted, whose map at the head's revision names a person key.
# No FINAL on the maps (DISTINCT folds versions); the head join keeps a match at an older
# revision out of the cap.
_CANDIDATE_JOIN = f"""FROM (
    SELECT DISTINCT source_uri, revision FROM loom.discussion_turns
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND hasAny(speaker_keys, {{keys:Array(String)}})
) AS t
INNER JOIN (
    SELECT source_uri, revision FROM loom.documents FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND superseded_at IS {{head}} AND {_DISCUSSION}
) AS d ON d.source_uri = t.source_uri AND d.revision = t.revision"""
_CANDIDATES = f"""SELECT t.source_uri AS source_uri, t.revision AS revision
{_CANDIDATE_JOIN}
ORDER BY t.source_uri LIMIT {{limit:UInt32}}"""
CANDIDATE_URIS = _CANDIDATES.replace("{head}", "NULL")
DELETED_CANDIDATE_URIS = _CANDIDATES.replace("{head}", "NOT NULL")
# S1c / S1dc: how many heads S1 or S1d answers with no LIMIT, read only when its capped
# list is full, so the heads past the cap are counted, not guessed.
_CANDIDATE_COUNT = f"SELECT count() AS n\n{_CANDIDATE_JOIN}"
CANDIDATE_COUNT = _CANDIDATE_COUNT.replace("{head}", "NULL")
DELETED_CANDIDATE_COUNT = _CANDIDATE_COUNT.replace("{head}", "NOT NULL")

# S1m: the namespaces whose maps hold a person key, any revision.
NAMESPACES_MATCHING = """SELECT namespace FROM loom.discussion_turns
WHERE org = {org:String} AND namespace IN {nss:Array(String)}
  AND hasAny(speaker_keys, {keys:Array(String)})
GROUP BY namespace ORDER BY namespace LIMIT {limit:UInt32}"""

# S2: discussion heads, live or deleted, with no map at their revision or one with no
# speaker key. FINAL on the maps: a map rewritten at one revision reads as its last.
PENDING_URIS = f"""SELECT d.source_uri AS source_uri, d.revision AS revision, d.deleted AS deleted
FROM (
    SELECT source_uri, revision, superseded_at IS NOT NULL AS deleted FROM loom.documents FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND {_DISCUSSION}
) AS d
LEFT ANTI JOIN (
    SELECT source_uri, revision FROM loom.discussion_turns FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}} AND notEmpty(speaker_keys)
) AS m ON m.source_uri = d.source_uri AND m.revision = d.revision
ORDER BY d.source_uri LIMIT {{limit:UInt32}}"""

# S3m: per namespace and source tag, the head counts a preview cannot check by email or
# Slack id. The right side carries its join key and UInt8 flags only, and an unmatched
# row reads every flag 0 (`join_use_nulls = 0`), so `NOT m.mapped` is "no map at the
# head's revision".
UNCHECKED_COUNTS = f"""SELECT d.namespace AS namespace,
       arrayFirst(t -> startsWith(t, 'source:'), d.tags) AS source_tag,
       countIf(NOT m.mapped) AS no_map,
       countIf(m.mapped AND m.no_turns) AS no_turns,
       countIf(d.deleted) AS deleted,
       countIf(m.mapped AND m.timed_meeting AND m.no_parts) AS no_participants,
       countIf(m.mapped AND m.timed_meeting AND NOT m.no_parts AND m.no_emails) AS no_emails,
       countIf(m.mapped AND m.marker) AS names_only,
       countIf(m.mapped AND m.chat) AS chat
FROM (
    SELECT namespace, source_uri, revision, tags, superseded_at IS NOT NULL AS deleted
    FROM loom.documents FINAL
    WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}} AND {_DISCUSSION}
) AS d
LEFT JOIN (
    SELECT namespace, source_uri, revision, toUInt8(1) AS mapped,
           empty(speaker_keys) AS no_turns,
           kind = 'meeting' AND time_precision != 'marker' AS timed_meeting,
           participants = '[]' AS no_parts,
           empty(participant_emails) AS no_emails,
           time_precision = 'marker' AS marker,
           kind = 'chat' AS chat
    FROM loom.discussion_turns FINAL
    WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
) AS m ON m.namespace = d.namespace AND m.source_uri = d.source_uri AND m.revision = d.revision
GROUP BY namespace, source_tag ORDER BY namespace, source_tag LIMIT {_COUNT_ROWS}
SETTINGS join_use_nulls = 0"""

# S4t: the `per_source` most common `name:` keys of each listed source's live heads, the
# suggestions' candidates. It reads `speaker_keys` and the heads' tags only: S4 counts
# and samples the few candidates kept.
TOP_LABELS = """SELECT d.source_tag AS source_tag, label, uniqExact(t.source_uri) AS items
FROM (
    SELECT source_uri,
           groupUniqArrayArray(arrayFilter(k -> startsWith(k, 'name:'), speaker_keys)) AS keys
    FROM loom.discussion_turns
    WHERE org = {org:String} AND namespace = {ns:String}
    GROUP BY source_uri
) AS t
ARRAY JOIN t.keys AS label
INNER JOIN (
    SELECT source_uri, arrayFirst(x -> startsWith(x, 'source:'), tags) AS source_tag
    FROM loom.documents FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL
      AND has({tags:Array(String)}, source_tag)
) AS d ON d.source_uri = t.source_uri
GROUP BY source_tag, label
ORDER BY items DESC, label LIMIT {per_source:UInt32} BY source_tag"""

# S4: the item count of each label (a `name:` key) per source, and a sample document. A
# participant's name is a `name:` key too, so the sample is a document where the label
# speaks when one does: `spoken` holds the bound labels a map's turns speak under, its
# distinct turn labels lower-cased and trimmed, which matches the Python normalization
# for most names; a miss only costs the sample. Only bound labels are kept, so memory
# grows with the candidates, not with every label of the maps read. At most one row a
# label and source.
LABEL_COUNTS = """SELECT arrayFirst(x -> startsWith(x, 'source:'), d.tags) AS source_tag, label,
       uniqExact(t.source_uri) AS items,
       argMax(t.source_uri, has(t.spoken, label)) AS sample_uri
FROM (
    SELECT source_uri,
           groupUniqArrayArray(arrayFilter(k -> has({labels:Array(String)}, k), speaker_keys))
               AS keys,
           groupUniqArrayArray(arrayFilter(k -> has({labels:Array(String)}, k), arrayMap(
               s -> concat('name:', lowerUTF8(trimBoth(replaceRegexpAll(s, '[[:space:]]+', ' ')))),
               arrayDistinct(turn_speaker)))) AS spoken
    FROM loom.discussion_turns
    WHERE org = {org:String} AND namespace = {ns:String}
      AND hasAny(speaker_keys, {labels:Array(String)})
    GROUP BY source_uri
) AS t
ARRAY JOIN t.keys AS label
INNER JOIN (
    SELECT source_uri, tags FROM loom.documents FINAL
    WHERE org = {org:String} AND namespace = {ns:String} AND superseded_at IS NULL
) AS d ON d.source_uri = t.source_uri
GROUP BY source_tag, label
ORDER BY items DESC, label LIMIT {per_source:UInt32} BY source_tag"""

# S5 / S5m: live discussion heads whose title or meeting topic holds a needle's words as
# consecutive words (`title_pattern`), so the LIMIT counts titles that name the person
# and never the ones that only hold a needle inside a longer word. The needles are
# `normalize_name` words (NFKC, casefolded) and `(?i)` folds case one letter at a time, so
# the text is read in NFKC with ß and ẞ as "ss", as casefold spells them. `toValidUTF8`
# first: NFKC refuses invalid UTF-8.
_TITLE_TEXT = (
    "replaceAll(replaceAll(normalizeUTF8NFKC(toValidUTF8(concat(d.title, ' ', m.topic))), "
    "'ß', 'ss'), 'ẞ', 'ss')"
)
TITLES_NAMING = f"""SELECT d.source_uri AS source_uri, d.title AS title, m.topic AS topic,
       d.tags AS tags, d.metadata AS metadata
FROM (
    SELECT source_uri, title, tags, metadata, revision FROM loom.documents FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
      AND superseded_at IS NULL AND {_DISCUSSION}
) AS d
LEFT JOIN (
    SELECT source_uri, revision, topic FROM loom.discussion_turns FINAL
    WHERE org = {{org:String}} AND namespace = {{ns:String}}
) AS m ON m.source_uri = d.source_uri AND m.revision = d.revision
WHERE match({_TITLE_TEXT}, {{pattern:String}})
ORDER BY d.source_uri LIMIT {{limit:UInt32}}"""
TITLES_NAMING_ORG = f"""SELECT d.namespace AS namespace, d.source_uri AS source_uri,
       d.title AS title, m.topic AS topic, d.tags AS tags, d.metadata AS metadata
FROM (
    SELECT namespace, source_uri, title, tags, metadata, revision FROM loom.documents FINAL
    WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
      AND superseded_at IS NULL AND {_DISCUSSION}
) AS d
LEFT JOIN (
    SELECT namespace, source_uri, revision, topic FROM loom.discussion_turns FINAL
    WHERE org = {{org:String}} AND namespace IN {{nss:Array(String)}}
) AS m ON m.namespace = d.namespace AND m.source_uri = d.source_uri AND m.revision = d.revision
WHERE match({_TITLE_TEXT}, {{pattern:String}})
ORDER BY d.namespace, d.source_uri LIMIT {{limit_by:UInt32}} BY d.namespace"""

# S7: the speaker keys of the map at each owed head's revision, the latest version of
# that revision as FINAL would read it; no other array column is read. At most one row a
# bound pair, so `limit` is the number of pairs.
OWED_MAP_KEYS = """SELECT source_uri, revision, argMax(speaker_keys, version) AS keys
FROM loom.discussion_turns
WHERE org = {org:String} AND namespace = {ns:String}
  AND (source_uri, revision) IN {pairs:Array(Tuple(String, UInt64))}
GROUP BY source_uri, revision
ORDER BY source_uri LIMIT {limit:UInt32}"""

# Not a word character, as `person_hash.text_names_person` splits words (`\w`: letters,
# digits and `_`), in re2's syntax.
_NOT_WORD = r"[^\pL\pN_]"


@dataclass(frozen=True, slots=True)
class Pending:
    source_uri: str
    revision: int
    deleted: bool


@dataclass(frozen=True, slots=True)
class LabelCount:
    source_tag: str
    label: str  # a `name:` key
    items: int
    sample_uri: str


@dataclass(frozen=True, slots=True)
class TitleHit:
    source_uri: str
    title: str
    topic: str
    tags: tuple[str, ...]
    metadata: str


def _client(ch: _CHClient | None) -> _CHClient:
    return ch or _default_client()


async def discussion_namespaces(org: str, *, limit: int, ch: _CHClient | None = None) -> list[str]:
    """S0: the org's namespaces with a turn map or a discussion document, by name, never a
    mirror's or a code store's."""
    rows = await _client(ch).query_all(DISCUSSION_NAMESPACES, {"org": org, "limit": limit})
    return [str(r["namespace"]) for r in rows]


async def _candidates(
    sql: str, org: str, ns: str, keys: Sequence[str], limit: int, ch: _CHClient | None
) -> list[tuple[str, int]]:
    if not keys:
        return []
    params = {"org": org, "ns": ns, "keys": list(keys), "limit": limit}
    rows = await _client(ch).query_all(sql, params)
    return [(str(r["source_uri"]), int(r["revision"])) for r in rows]


async def candidate_count(
    org: str, ns: str, keys: Sequence[str], *, deleted: bool, ch: _CHClient | None = None
) -> int:
    """S1c (S1dc with `deleted`): how many heads S1 (S1d) answers with no LIMIT."""
    if not keys:
        return 0
    sql = DELETED_CANDIDATE_COUNT if deleted else CANDIDATE_COUNT
    rows = await _client(ch).query_all(sql, {"org": org, "ns": ns, "keys": list(keys)})
    return int(rows[0]["n"]) if rows else 0


async def candidate_uris(
    org: str, ns: str, keys: Sequence[str], *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """S1: (source_uri, revision) of the live heads whose map names one of `keys`."""
    return await _candidates(CANDIDATE_URIS, org, ns, keys, limit, ch)


async def deleted_candidate_uris(
    org: str, ns: str, keys: Sequence[str], *, limit: int, ch: _CHClient | None = None
) -> list[tuple[str, int]]:
    """S1d: S1 for tombstone heads, which carry the deleted version's revision."""
    return await _candidates(DELETED_CANDIDATE_URIS, org, ns, keys, limit, ch)


async def namespaces_matching(
    org: str,
    namespaces: Sequence[str],
    keys: Sequence[str],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> set[str]:
    """S1m: the namespaces among `namespaces` whose maps name one of `keys`."""
    if not namespaces or not keys:
        return set()
    params = {"org": org, "nss": list(namespaces), "keys": list(keys), "limit": limit}
    rows = await _client(ch).query_all(NAMESPACES_MATCHING, params)
    return {str(r["namespace"]) for r in rows}


async def pending_uris(
    org: str, ns: str, *, limit: int, ch: _CHClient | None = None
) -> list[Pending]:
    """S2: discussion heads with no map at their revision, or one with no speaker key."""
    rows = await _client(ch).query_all(PENDING_URIS, {"org": org, "ns": ns, "limit": limit})
    return [Pending(str(r["source_uri"]), int(r["revision"]), bool(r["deleted"])) for r in rows]


async def unchecked_counts(
    org: str, namespaces: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, dict[str, dict[str, int]]]:
    """S3m: namespace -> source tag -> its counts, one statement for every namespace."""
    if not namespaces:
        return {}
    rows = await _client(ch).query_all(UNCHECKED_COUNTS, {"org": org, "nss": list(namespaces)})
    out: dict[str, dict[str, dict[str, int]]] = {}
    for r in rows:
        counts = {k: int(v) for k, v in r.items() if k not in ("namespace", "source_tag")}
        out.setdefault(str(r["namespace"]), {})[str(r["source_tag"])] = counts
    return out


async def top_labels(
    org: str,
    ns: str,
    *,
    source_tags: Sequence[str],
    per_source: int,
    ch: _CHClient | None = None,
) -> set[str]:
    """S4t: the `per_source` most common `name:` keys of each of `source_tags`."""
    if not source_tags:
        return set()
    params = {"org": org, "ns": ns, "tags": list(source_tags), "per_source": per_source}
    return {str(r["label"]) for r in await _client(ch).query_all(TOP_LABELS, params)}


async def label_counts(
    org: str, ns: str, labels: Sequence[str], *, ch: _CHClient | None = None
) -> list[LabelCount]:
    """S4: per source tag, the item count of each of `labels` (`name:` keys) and a
    document where it speaks."""
    if not labels:
        return []
    params = {"org": org, "ns": ns, "labels": list(labels), "per_source": len(labels)}
    rows = await _client(ch).query_all(LABEL_COUNTS, params)
    return [
        LabelCount(str(r["source_tag"]), str(r["label"]), int(r["items"]), str(r["sample_uri"]))
        for r in rows
    ]


def _hit(r: dict[str, Any]) -> TitleHit:
    return TitleHit(
        str(r["source_uri"]),
        str(r.get("title") or ""),
        str(r.get("topic") or ""),
        tuple(str(t) for t in r.get("tags") or ()),
        str(r.get("metadata") or "{}"),
    )


def title_pattern(needles: Collection[tuple[str, ...]]) -> str:
    """One re2 pattern that holds when a text has a needle's words as consecutive words,
    case ignored: what `text_names_person` then finds, never a needle inside a longer
    word ("ana" in "Management")."""
    runs = sorted({f"{_NOT_WORD}+".join(map(re.escape, words)) for words in needles})
    return f"(?i)(?:^|{_NOT_WORD})(?:{'|'.join(runs)})(?:{_NOT_WORD}|$)"


async def titles_naming(
    org: str,
    ns: str,
    needles: Collection[tuple[str, ...]],
    *,
    limit: int,
    ch: _CHClient | None = None,
) -> list[TitleHit]:
    """S5: live discussion heads whose title or topic names one of `needles` (token
    sequences)."""
    if not needles:
        return []
    params = {"org": org, "ns": ns, "pattern": title_pattern(needles), "limit": limit}
    return [_hit(r) for r in await _client(ch).query_all(TITLES_NAMING, params)]


async def titles_naming_org(
    org: str,
    namespaces: Sequence[str],
    needles: Collection[tuple[str, ...]],
    *,
    limit_by: int,
    ch: _CHClient | None = None,
) -> dict[str, list[TitleHit]]:
    """S5m: S5 over every namespace of `namespaces`, at most `limit_by` a namespace."""
    if not needles or not namespaces:
        return {}
    pattern = title_pattern(needles)
    params = {"org": org, "nss": list(namespaces), "pattern": pattern, "limit_by": limit_by}
    out: dict[str, list[TitleHit]] = {}
    for r in await _client(ch).query_all(TITLES_NAMING_ORG, params):
        out.setdefault(str(r["namespace"]), []).append(_hit(r))
    return out


async def owed_map_keys(
    org: str, ns: str, pairs: Sequence[tuple[str, int]], *, ch: _CHClient | None = None
) -> dict[tuple[str, int], tuple[str, ...]]:
    """S7: (source_uri, revision) -> the speaker keys of the map at that revision, for the
    pairs that have a map."""
    if not pairs:
        return {}
    bound = sorted({(u, int(r)) for u, r in pairs})
    params = {"org": org, "ns": ns, "pairs": bound, "limit": len(bound)}
    rows = await query_all_sliced(_client(ch), OWED_MAP_KEYS, params, "pairs")
    return {
        (str(r["source_uri"]), int(r["revision"])): tuple(str(k) for k in r["keys"]) for r in rows
    }


__all__ = [
    "CANDIDATE_COUNT",
    "CANDIDATE_URIS",
    "DELETED_CANDIDATE_COUNT",
    "DELETED_CANDIDATE_URIS",
    "DISCUSSION_NAMESPACES",
    "LABEL_COUNTS",
    "NAMESPACES_MATCHING",
    "OWED_MAP_KEYS",
    "PENDING_URIS",
    "TITLES_NAMING",
    "TITLES_NAMING_ORG",
    "TOP_LABELS",
    "UNCHECKED_COUNTS",
    "LabelCount",
    "Pending",
    "TitleHit",
    "candidate_count",
    "candidate_uris",
    "deleted_candidate_uris",
    "discussion_namespaces",
    "label_counts",
    "namespaces_matching",
    "owed_map_keys",
    "pending_uris",
    "title_pattern",
    "titles_naming",
    "titles_naming_org",
    "top_labels",
    "unchecked_counts",
]
