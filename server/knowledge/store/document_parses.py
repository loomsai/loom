"""`loom.document_parses`: what Loom derived from one revision of a document's text.

One row per document: its sections with their keys and hashes, its repository scope, its
frontmatter properties and the warnings its anchors drew. A reader trusts a record only
while it is current for the live document: `is_current` on a record read, and
`current_semi_join` as a term of a statement over the documents. Rows are written by the
holder of the document's claim, after the publish (`knowledge.app.anchoring.write_plans`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, NamedTuple, NotRequired, TypedDict, cast

from server.core.key_range import after_key_params, after_key_sql
from server.core.repo_base import _CHClient, _default_client, query_all_sliced
from server.knowledge.domain.anchor_rows import version_after
from server.knowledge.domain.sections import SectionCol

TABLE = "loom.document_parses"
# not a setting: a record per document; one write or outline reads a handful
_RECORDS_MAX = 1_000
# The elements of an `md_links` tuple, in column order.
_LINK_FIELDS = ("section_key", "line", "raw", "target_namespace", "target_uri", "alt_uri")


class ParseRow(TypedDict):
    org: str
    namespace: str
    source_uri: str
    agent: str
    user_id: str
    session_id: str
    actor: str
    doc_version: int
    revision: int
    content_sha256: str
    parse_version: int
    rules_digest: str
    inputs_sha256: str
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    auto_anchors: int
    sections: list[SectionCol]
    properties: dict[str, str]
    properties_skipped: list[str]
    fm_links: list[tuple[str, str]]
    # The links the document check follows (`md_links.DocLink.as_column`), in text order.
    md_links: list[tuple[str, int, str, str, str, str]]
    md_links_cut: int  # 1 when the text holds more links than `md_links` keeps
    fm_auto_anchors: int
    fm_check: int
    # The UTF-8 bytes of the parsed text, and of each section's body, parallel to `sections`.
    content_bytes: int
    section_bytes: list[int]
    anchor_warnings: str
    link_warnings: str
    explicit_anchors: int
    parsed_at: datetime
    tombstoned_at: datetime | None
    version: int


class TextStamp(TypedDict):
    """The columns of a record that say which text it was parsed from (`is_current`)."""

    content_sha256: str
    doc_version: int
    tombstoned_at: datetime | None


def is_current(rec: TextStamp | None, *, content_sha256: str, version: int) -> bool:
    """Whether `rec` was parsed from the live document's text: not tombstoned, and the
    same `content_sha256` (or, for a record stored without one, the same version). Text
    identity only: a caller that needs a parse-version gate adds it."""
    if rec is None or rec["tombstoned_at"] is not None:
        return False
    if rec["content_sha256"]:
        return rec["content_sha256"] == content_sha256
    return rec["doc_version"] == version


def current_semi_join(
    params: dict[str, Any], *, org: str, namespaces: Sequence[str], where: str
) -> str:
    """`is_current` as a term of a statement over the documents: those of `org`'s
    `namespaces` whose current record also holds `where` (a predicate over the record's
    columns, its values already in `params`). It binds the org and namespaces it reads, so
    it needs no parameter of the statement it is nested in. Matching the text's hash keeps
    a document after a metadata-only write, which moves its version but leaves its hash; a
    document stored without a hash matches by version."""
    params["parsed_org"], params["parsed_ns"] = org, list(namespaces)
    records = (
        f"FROM {TABLE} FINAL WHERE org = {{parsed_org:String}}"
        " AND namespace IN {parsed_ns:Array(String)} AND tombstoned_at IS NULL"
        f" AND {where}"
    )
    return (
        "((namespace, source_uri, content_sha256) IN ("
        f"SELECT namespace, source_uri, content_sha256 {records} AND content_sha256 != '')"
        " OR (content_sha256 = '' AND (namespace, source_uri, version) IN ("
        f"SELECT namespace, source_uri, doc_version {records} AND content_sha256 = '')))"
    )


def property_terms(pairs: Mapping[str, str], params: dict[str, Any]) -> str:
    """A record predicate: its properties hold every pair of `pairs` exactly, a key it
    lacks never matching (not even an empty value); the pairs go into `params`."""
    terms = []
    for i, (key, value) in enumerate(sorted(pairs.items())):
        params[f"pk{i}"], params[f"pv{i}"] = key, value
        terms.append(
            f"mapContains(properties, {{pk{i}:String}})"
            f" AND properties[{{pk{i}:String}}] = {{pv{i}:String}}"
        )
    return " AND ".join(terms)


class Bounds(NamedTuple):
    """The `limit_exceeded` warnings of a record, each as stored (JSON), and the
    repository ids of its scope: some are served only to the scope's readers."""

    warnings: list[str]
    repo_ids: list[str]


@dataclass(frozen=True)
class PageParses:
    """What the parse records of a list page's live documents add to their rows, by
    (namespace, source_uri)."""

    # The anchor warning count of each document's live record, when counted.
    anchor_warnings: Mapping[tuple[str, str], int] = field(default_factory=dict)
    # The frontmatter properties of each document whose record is current for its text;
    # a document whose text is not parsed yet is absent.
    properties: Mapping[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    # The bounds each counted record met, when it met any.
    bounds: Mapping[tuple[str, str], Bounds] = field(default_factory=dict)
    # The `decisions:` entries each counted record could not link.
    decision_warnings: Mapping[tuple[str, str], int] = field(default_factory=dict)


async def page_parses(
    org: str,
    heads: Mapping[tuple[str, str], tuple[str, int]],
    *,
    warnings: bool,
    ch: _CHClient | None = None,
) -> PageParses:
    """What the live records of the documents of `heads`, each mapped to its
    `(content_sha256, version)`, add to their list rows, in one point read: the
    properties of a record current for the document (`is_current`), and the anchor
    warnings of any live one when `warnings`, counted, with the bounds among them and its
    `decisions` link warnings counted (else none, and their columns are not read)."""
    if not heads:
        return PageParses()
    ch = ch or _default_client()
    counted = (
        "length(JSONExtractArrayRaw(anchor_warnings)) AS warnings, repo_ids,"
        " arrayFilter(w -> JSONExtractString(w, 'code') = 'limit_exceeded',"
        " JSONExtractArrayRaw(anchor_warnings)) AS bounds,"
        " length(arrayFilter(w -> JSONExtractString(w, 'key') = 'decisions',"
        " JSONExtractArrayRaw(link_warnings))) AS decision_warnings"
        if warnings
        else "0 AS warnings"
    )
    rows = await ch.query_all(
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, tombstoned_at, properties,
               {counted}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "docs": sorted(heads), "n": len(heads)},
    )
    counts: dict[tuple[str, str], int] = {}
    decision_counts: dict[tuple[str, str], int] = {}
    current: dict[tuple[str, str], dict[str, str]] = {}
    bounds: dict[tuple[str, str], Bounds] = {}
    for r in rows:
        key = (str(r["namespace"]), str(r["source_uri"]))
        if warnings:
            counts[key] = int(r["warnings"])
            decision_counts[key] = int(r["decision_warnings"])
            if r["bounds"]:
                bounds[key] = Bounds(list(r["bounds"]), list(r["repo_ids"]))
        sha, version = heads[key]
        if is_current(cast(TextStamp, r), content_sha256=sha, version=version):
            current[key] = dict(r["properties"])
    return PageParses(counts, current, bounds, decision_counts)


async def records(
    org: str, namespace: str, uris: Sequence[str], *, ch: _CHClient | None = None
) -> dict[str, ParseRow]:
    """source_uri -> the record of each of `uris` that has one, tombstones included (the
    write path carries section keys from it)."""
    wanted = sorted(set(uris))
    if not wanted:
        return {}
    ch = ch or _default_client()
    rows = await ch.query_all(
        f"""
        SELECT * FROM {TABLE} FINAL
        WHERE org = {{org:String}} AND namespace = {{ns:String}}
          AND source_uri IN {{uris:Array(String)}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "ns": namespace, "uris": wanted, "n": min(len(wanted), _RECORDS_MAX)},
    )
    return {str(r["source_uri"]): _record(r) for r in rows}


def _record(row: dict[str, Any]) -> ParseRow:
    """A row read back, its named tuples (which the driver reads as dicts) as tuples."""
    row["sections"] = [SectionCol(**s) for s in row["sections"]]
    row["fm_links"] = [(str(link["kind"]), str(link["address"])) for link in row["fm_links"]]
    row["md_links"] = [tuple(link[k] for k in _LINK_FIELDS) for link in row["md_links"]]
    return cast(ParseRow, row)


async def sections_of_many(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], list[SectionCol]]:
    """(namespace, source_uri) -> the sections of each live record of `keys`, over
    documents of any namespaces, the keys bound a slice at a time."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, sections FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): [SectionCol(**c) for c in r["sections"]]
        for r in rows
    }


class SectionIndexRow(TypedDict):
    """What a read of marks needs of one live record: what decides its currency, its
    repository scope and how the document names it, and its sections; with `links`, its
    frontmatter links and link warnings too (a get's Rests on list)."""

    content_sha256: str
    doc_version: int
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    sections: list[SectionCol]
    fm_links: NotRequired[list[tuple[str, str]]]  # (frontmatter key, address)
    link_warnings: NotRequired[str]  # JSON (`document_links.decode_link_warnings`)


async def section_index(
    org: str,
    docs: Sequence[tuple[str, str]],
    *,
    links: bool = False,
    ch: _CHClient | None = None,
) -> dict[tuple[str, str], SectionIndexRow]:
    """(namespace, source_uri) -> the live record of each of `docs` that has one, in point
    reads of a form field's worth of documents a statement; no properties or anchor
    warnings are read, and the frontmatter links and link warnings only with `links`."""
    wanted = sorted(set(docs))
    if not wanted:
        return {}
    linked = ", fm_links, link_warnings" if links else ""
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, repo_ids, scope_via,
               scope_ref, sections{linked}
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{docs:Array(Tuple(String, String))}}
          AND tombstoned_at IS NULL
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "docs": wanted, "n": len(wanted)},
        "docs",
    )
    return {(str(r["namespace"]), str(r["source_uri"])): _section_index(r) for r in rows}


def _section_index(r: dict[str, Any]) -> SectionIndexRow:
    out = SectionIndexRow(
        content_sha256=str(r["content_sha256"]),
        doc_version=int(r["doc_version"]),
        repo_ids=list(r["repo_ids"]),
        scope_via=str(r["scope_via"]),
        scope_ref=str(r["scope_ref"]),
        sections=[SectionCol(**c) for c in r["sections"]],
    )
    if "fm_links" in r:
        out["fm_links"] = [(str(link["kind"]), str(link["address"])) for link in r["fm_links"]]
        out["link_warnings"] = str(r["link_warnings"])
    return out


# Whether a record's frontmatter names decisions, as `anchor_grammar.names_decisions`
# reads a whole record: a `decisions` property or skipped one, or a `decisions` link
# warning.
_NAMES_DECISIONS = (
    "(mapContains(properties, 'decisions')"
    " OR arrayExists(s -> startsWith(s, 'decisions:'), properties_skipped)"
    " OR arrayExists(w -> JSONExtractString(w, 'key') = 'decisions',"
    " JSONExtractArrayRaw(link_warnings)))"
)


class Currency(TypedDict):
    """What decides whether a record is behind its document, read narrowly."""

    namespace: str
    source_uri: str
    content_sha256: str
    doc_version: int
    revision: int
    parse_version: int
    rules_digest: str
    inputs_sha256: str
    repo_ids: list[str]
    scope_via: str
    scope_ref: str
    tombstoned_at: datetime | None
    names_decisions: bool  # `_NAMES_DECISIONS`


async def currency(
    org: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], Currency]:
    """(namespace, source_uri) -> the currency of each record of `keys` that has one,
    tombstones included: no sections, properties or warnings. The keys are bound a slice
    at a time: a reconcile page of them is wider than one form field."""
    wanted = sorted(set(keys))
    rows = await query_all_sliced(
        ch or _default_client(),
        f"""
        SELECT namespace, source_uri, content_sha256, doc_version, revision, parse_version,
               rules_digest, inputs_sha256, repo_ids, scope_via, scope_ref, tombstoned_at,
               {_NAMES_DECISIONS} AS names_decisions
        FROM {TABLE} FINAL
        WHERE org = {{org:String}}
          AND (namespace, source_uri) IN {{keys:Array(Tuple(String, String))}}
        LIMIT {{n:UInt32}}
        """,
        {"org": org, "keys": wanted, "n": len(wanted)},
        "keys",
    )
    return {
        (str(r["namespace"]), str(r["source_uri"])): cast(
            Currency, {**r, "names_decisions": bool(r["names_decisions"])}
        )
        for r in rows
    }


async def scoped_page(
    org: str,
    repo_id: str,
    after: tuple[str, str] | None,
    *,
    batch: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """Up to `batch` (namespace, source_uri) keys after `after` whose live record has
    `repo_id` in its scope, in key order."""
    since = (
        f" AND {after_key_sql(('namespace', 'source_uri'), ('String', 'String'))}" if after else ""
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri FROM {TABLE} FINAL WHERE org = {{org:String}}{since}"
        " AND has(repo_ids, {rid:String}) AND tombstoned_at IS NULL"
        " ORDER BY namespace, source_uri LIMIT {batch:UInt32}",
        {"org": org, "rid": repo_id, "batch": int(batch), **after_key_params(after or ())},
    )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]


async def decisions_behind_page(
    org: str,
    after: tuple[str, str] | None,
    *,
    batch: int,
    version: int,
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """Up to `batch` (namespace, source_uri) keys after `after`, in key order, whose live
    record has `parse_version = version` and names decisions (`_NAMES_DECISIONS`): the
    records the opening of the decision links gate re-parses. The PREWHERE is explicit, as
    ClickHouse does not move a FINAL read's conditions there: `org` and `parse_version`
    are read first, the other columns only for the rows at `version`. A key whose newest
    version is later but an older one matches may come back; the caller re-reads it."""
    since = (
        f" AND {after_key_sql(('namespace', 'source_uri'), ('String', 'String'))}" if after else ""
    )
    rows = await (ch or _default_client()).query_all(
        f"SELECT namespace, source_uri FROM {TABLE} FINAL"
        " PREWHERE org = {org:String} AND parse_version = {v:UInt16}"
        f" WHERE tombstoned_at IS NULL{since} AND {_NAMES_DECISIONS}"
        " ORDER BY namespace, source_uri LIMIT {batch:UInt32}",
        {"org": org, "v": int(version), "batch": int(batch), **after_key_params(after or ())},
    )
    return [(str(r["namespace"]), str(r["source_uri"])) for r in rows]


REPOS_OF_NAMESPACES_MAX = 200  # not a setting: the repositories an inspect or list names


async def repos_of_namespaces(
    org: str,
    namespaces: Sequence[str],
    *,
    limit: int = REPOS_OF_NAMESPACES_MAX,
    ch: _CHClient | None = None,
) -> list[str]:
    """The repositories (ids) the live records of `namespaces` are scoped to, readable or
    not: the first `limit` by id, so a cut list is the same at every read."""
    if not namespaces:
        return []
    rows = await (ch or _default_client()).query_all(
        f"SELECT DISTINCT arrayJoin(repo_ids) AS repo_id FROM {TABLE} FINAL"
        " WHERE org = {org:String} AND namespace IN {ns:Array(String)}"
        " AND tombstoned_at IS NULL ORDER BY repo_id LIMIT {limit:UInt32}",
        {"org": org, "ns": list(namespaces), "limit": int(limit)},
    )
    return [str(r["repo_id"]) for r in rows if r["repo_id"]]


def tombstone(row: ParseRow, at: datetime, *, actor: str) -> ParseRow:
    """A tombstone version of `row` written by `actor`: the document is gone; its next
    write parses again."""
    version = version_after(row["version"], at)
    return cast(ParseRow, {**row, "actor": actor, "tombstoned_at": at, "version": version})


async def insert(rows: Sequence[ParseRow], *, ch: _CHClient | None = None) -> None:
    """Write `rows` in one insert, visible to the next FINAL read."""
    if not rows:
        return
    ch = ch or _default_client()
    await ch.insert(TABLE, cast(list[dict[str, Any]], list(rows)), settings={"async_insert": 0})


# A record is current for the live document when it holds the same text: the same
# content_sha256, or for a record stored without one the same version (`is_current`).
# `p` is the record, `d` the document row.
CURRENT_SQL = (
    "if(p.content_sha256 != '', p.content_sha256 = d.content_sha256, p.doc_version = d.version)"
)
_LIVE_DOCUMENTS = (
    "SELECT source_uri, {cols} FROM loom.documents FINAL WHERE org = {{org:String}}"
    " AND namespace = {{ns:String}}{one} AND superseded_at IS NULL{checked}"
)


def _one(column: str, source_uri: str) -> str:
    """The predicate that narrows a read to the one document a report names; '' for all."""
    return f" AND {column} = {{uri:String}}" if source_uri else ""


def _current_of_live(source_uri: str, *, checked: bool = False) -> str:
    """CURRENT_SQL as a semi-join on `p`, the records current for the namespace's live
    documents or for the one at `source_uri` (with `checked`, only those the content
    checks measure: `check_off` unset): two key-prefix reads of light columns, never
    `content`, point reads for one document."""
    kw = {"one": _one("source_uri", source_uri), "checked": " AND check_off = 0" if checked else ""}
    return (
        "((p.content_sha256 != '' AND (p.source_uri, p.content_sha256) IN ("
        + _LIVE_DOCUMENTS.format(cols="content_sha256", **kw)
        + ")) OR (p.content_sha256 = '' AND (p.source_uri, p.doc_version) IN ("
        + _LIVE_DOCUMENTS.format(cols="version", **kw)
        + f"))){_one('p.source_uri', source_uri)}"
    )


class ParseCoverage(TypedDict):
    live: int  # live documents
    unparsed: int  # with no record current for their text
    before_links: int  # current, at a parse version before the links were stored
    links_cut: int  # current, at the links' parse version, holding more links than it keeps
    before_bytes: int  # current, at a parse version before the sizes were stored


async def parse_coverage(
    org: str,
    namespace: str,
    *,
    links_since: int,
    bytes_since: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> ParseCoverage:
    """The namespace's live documents (or the one at `source_uri`), how many have no
    record current for their text, how many have one older than `links_since`, how many
    have one at `links_since` or later that holds fewer links than their text, and how
    many have one older than `bytes_since`."""
    current = f"p.source_uri != '' AND {CURRENT_SQL}"
    row = await (ch or _default_client()).query_one(
        f"""
        SELECT count() AS live,
               countIf(p.source_uri = '' OR NOT {CURRENT_SQL}) AS unparsed,
               countIf({current} AND p.parse_version < {{since:UInt16}}) AS before_links,
               countIf({current} AND p.parse_version >= {{since:UInt16}}
                       AND p.md_links_cut = 1) AS links_cut,
               countIf({current} AND p.parse_version < {{bytes_since:UInt16}}) AS before_bytes
        FROM (SELECT source_uri, version, content_sha256 FROM loom.documents FINAL
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND superseded_at IS NULL{_one("source_uri", source_uri)}) AS d
        LEFT JOIN (SELECT source_uri, doc_version, content_sha256, parse_version, md_links_cut
                   FROM {TABLE} FINAL
                   WHERE org = {{org:String}} AND namespace = {{ns:String}}
                     AND tombstoned_at IS NULL{_one("source_uri", source_uri)}) AS p
        ON p.source_uri = d.source_uri
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": int(links_since),
            "bytes_since": int(bytes_since),
        },
    )
    return ParseCoverage(
        live=int(row["live"]) if row else 0,
        unparsed=int(row["unparsed"]) if row else 0,
        before_links=int(row["before_links"]) if row else 0,
        links_cut=int(row["links_cut"]) if row else 0,
        before_bytes=int(row["before_bytes"]) if row else 0,
    )


async def warned(
    org: str,
    namespace: str,
    *,
    after_uri: str,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[tuple[str, str]]:
    """(source_uri, anchor_warnings) of each document whose current record holds a
    warning, from `after_uri` on, in order, at most `limit`."""
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT p.source_uri AS uri, p.anchor_warnings AS warnings
        FROM {TABLE} AS p FINAL
        WHERE p.org = {{org:String}} AND p.namespace = {{ns:String}} AND p.tombstoned_at IS NULL
          AND p.anchor_warnings != '[]' AND {_current_of_live(source_uri)}
          AND p.source_uri >= {{after:String}}
        ORDER BY p.source_uri
        LIMIT {{limit:UInt32}}
        """,
        {"org": org, "ns": namespace, "uri": source_uri, "after": after_uri, "limit": int(limit)},
    )
    return [(str(r["uri"]), str(r["warnings"])) for r in rows]


class MdLinkRow(TypedDict):
    source_uri: str
    ordinal: int  # 1-based in the record's `md_links`, which are in text order
    section_key: str
    line: int
    raw: str
    target_namespace: str  # '' the namespace the document is in
    target_uri: str


def _link_rows(rows: Sequence[dict[str, Any]]) -> list[MdLinkRow]:
    return [
        MdLinkRow(
            source_uri=str(r["uri"]),
            ordinal=int(r["ordinal"]),
            section_key=str(r["section_key"]),
            line=int(r["line"]),
            raw=str(r["raw"]),
            target_namespace=str(r["target_namespace"]),
            target_uri=str(r["target_uri"]),
        )
        for r in rows
    ]


# A link into the namespace the document is in: a relative one, or one naming it.
_OWN_NAMESPACE = "l.target_namespace IN ('', {ns:String})"


def _links_of_live(source_uri: str, where: str) -> str:
    """The links holding `where` of the records current for live documents (or the one at
    `source_uri`) at `since` or later. The records are chosen in a subquery: a filter beside
    the ARRAY JOIN moves to PREWHERE, where ClickHouse refuses the statement whose sets of
    live documents are empty (a report of a deleted document)."""
    return f"""
        SELECT p.source_uri AS uri, i AS ordinal, l.section_key AS section_key, l.line AS line,
               l.raw AS raw, l.target_namespace AS target_namespace, l.target_uri AS target_uri
        FROM (SELECT source_uri, md_links FROM {TABLE} AS p FINAL
              WHERE p.org = {{org:String}} AND p.namespace = {{ns:String}}
                AND p.tombstoned_at IS NULL AND p.parse_version >= {{since:UInt16}}
                AND {_current_of_live(source_uri)}) AS p
        ARRAY JOIN p.md_links AS l, arrayEnumerate(p.md_links) AS i
        WHERE {where}"""


async def unresolved_links(
    org: str,
    namespace: str,
    *,
    links_since: int,
    after: tuple[str, int] | None,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[MdLinkRow]:
    """The links of current records (at `links_since` or later) into their own namespace
    whose address and second address are both no live document, after `after` (source_uri,
    ordinal) in that order, at most `limit`. The anti-join runs in ClickHouse; a one-user
    document exists for every reader of the namespace, as knowledge.get serves it."""
    since = f" AND {after_key_sql(('p.source_uri', 'i'), ('String', 'UInt32'))}" if after else ""
    live = (
        "SELECT source_uri FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND superseded_at IS NULL"
    )
    rows = await (ch or _default_client()).query_all(
        f"""{_links_of_live(source_uri, _OWN_NAMESPACE)} AND l.target_uri NOT IN ({live})
          AND (l.alt_uri = '' OR l.alt_uri NOT IN ({live})){since}
        ORDER BY uri, ordinal
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": int(links_since),
            "limit": int(limit),
            **after_key_params(after or ()),
        },
    )
    return _link_rows(rows)


async def cross_links(
    org: str,
    namespace: str,
    *,
    links_since: int,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[MdLinkRow]:
    """The links of current records (at `links_since` or later) into other namespaces, in
    (source_uri, ordinal) order, at most `limit`: whether each target exists for the caller
    is decided by its reader."""
    rows = await (ch or _default_client()).query_all(
        f"""{_links_of_live(source_uri, f"NOT ({_OWN_NAMESPACE})")}
        ORDER BY uri, ordinal
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "since": int(links_since),
            "limit": int(limit),
        },
    )
    return _link_rows(rows)


class OverBudgetRow(TypedDict):
    """A document whose current record is over a budget: its size, its sections over the
    section budget (their keys, heading paths, sizes and 0-based indexes), and what says
    where its text is owned."""

    source_uri: str
    content_bytes: int
    big_keys: list[str]
    big_paths: list[list[str]]
    big_bytes: list[int]
    big_index: list[int]
    tags: list[str]
    metadata: str
    actor: str
    format: str
    ingestion_id: str


async def over_budget(
    org: str,
    namespace: str,
    *,
    bytes_since: int,
    document_bytes: int,
    section_bytes: int,
    after_uri: str,
    limit: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> list[OverBudgetRow]:
    """The live documents, from `after_uri` on in order and at most `limit`, whose current
    record (at `bytes_since` or later) holds more than `document_bytes`, or a section of
    more than `section_bytes`. A document with `check_off` or `loom-check: false` is left
    out, and so is one ingested from a file or converted by a sync (`format`): neither is
    written as text, and a repository's document is neither (the caller decides the owner
    of the rest)."""
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT p.source_uri AS source_uri, p.content_bytes AS content_bytes,
               arrayFilter((k, b) -> b > {{sec:UInt32}}, p.sections.key, p.section_bytes)
                   AS big_keys,
               arrayFilter((s, b) -> b > {{sec:UInt32}}, p.sections.path, p.section_bytes)
                   AS big_paths,
               arrayFilter(b -> b > {{sec:UInt32}}, p.section_bytes) AS big_bytes,
               arrayFilter((i, b) -> b > {{sec:UInt32}}, arrayEnumerate(p.section_bytes),
                           p.section_bytes) AS big_index,
               d.tags AS tags, d.metadata AS metadata, d.actor AS actor,
               toString(d.format) AS format, d.ingestion_id AS ingestion_id
        FROM {TABLE} AS p FINAL
        INNER JOIN (
            SELECT source_uri, version, content_sha256, tags, metadata, actor, format,
                   ingestion_id
            FROM loom.documents FINAL
            WHERE org = {{org:String}} AND namespace = {{ns:String}}{_one("source_uri", source_uri)}
              AND superseded_at IS NULL AND check_off = 0 AND ingestion_id = '' AND format = ''
        ) AS d ON d.source_uri = p.source_uri
        WHERE p.org = {{org:String}} AND p.namespace = {{ns:String}} AND p.tombstoned_at IS NULL
          AND {CURRENT_SQL} AND p.parse_version >= {{bytes_since:UInt16}} AND p.fm_check != 0
          AND (p.content_bytes > {{doc:UInt32}} OR arrayExists(b -> b > {{sec:UInt32}},
                                                               p.section_bytes))
          AND p.source_uri >= {{after:String}}{_one("p.source_uri", source_uri)}
        ORDER BY p.source_uri
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "bytes_since": int(bytes_since),
            "doc": int(document_bytes),
            "sec": int(section_bytes),
            "after": after_uri,
            "limit": int(limit),
        },
    )
    return [
        OverBudgetRow(
            source_uri=str(r["source_uri"]),
            content_bytes=int(r["content_bytes"]),
            big_keys=[str(k) for k in r["big_keys"]],
            big_paths=[list(p) for p in r["big_paths"]],
            big_bytes=[int(b) for b in r["big_bytes"]],
            big_index=[int(i) - 1 for i in r["big_index"]],
            tags=list(r["tags"]),
            metadata=str(r["metadata"]),
            actor=str(r["actor"]),
            format=str(r["format"]),
            ingestion_id=str(r["ingestion_id"]),
        )
        for r in rows
    ]


IDENTICAL_PLACES = 50  # not a setting: the places one shared text lists, in order
IDENTICAL_BODIES_MAX = 10_000  # not a setting: the shared texts one report reads


class IdenticalBody(TypedDict):
    """A section text held by two or more documents: how many, and its first places."""

    body_sha256: str
    documents: int
    places: list[tuple[str, str]]  # (source_uri, section key), in order


async def identical_bodies(
    org: str,
    namespace: str,
    *,
    min_chars: int,
    source_uri: str = "",
    ch: _CHClient | None = None,
) -> tuple[list[IdenticalBody], bool]:
    """The section texts of at least `min_chars` characters that the current records of
    two or more of the namespace's live documents hold, by text hash, each with its first
    IDENTICAL_PLACES places: documents with `check_off` or `loom-check: false` left out.
    With `source_uri`, only the texts that document holds, its own places first. True
    when texts past the first IDENTICAL_BODIES_MAX were left."""
    # one document's report: the texts of its record alone, kept where its current record
    # holds them (its places sort first)
    own, held = (
        (
            f"""
          AND tupleElement(s, 'body_sha256') IN (
              SELECT arrayJoin(sections.body_sha256) FROM {TABLE} FINAL
              WHERE org = {{org:String}} AND namespace = {{ns:String}}
                AND source_uri = {{uri:String}} AND tombstoned_at IS NULL)""",
            " AND tupleElement(places[1], 1) = {uri:String}",
        )
        if source_uri
        else ("", "")
    )
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT tupleElement(s, 'body_sha256') AS body, uniqExact(p.source_uri) AS documents,
               arraySlice(arraySort(x -> (tupleElement(x, 1) != {{uri:String}}, x),
                                    groupArray((p.source_uri, tupleElement(s, 'key')))),
                          1, {{places:UInt32}}) AS places
        FROM {TABLE} AS p FINAL
        ARRAY JOIN p.sections AS s
        WHERE p.org = {{org:String}} AND p.namespace = {{ns:String}} AND p.tombstoned_at IS NULL
          AND p.fm_check != 0 AND tupleElement(s, 'body_sha256') != ''
          AND tupleElement(s, 'end') - tupleElement(s, 'start') >= {{min_chars:UInt32}}
          AND {_current_of_live("", checked=True)}{own}
        GROUP BY body
        HAVING documents >= 2{held}
        ORDER BY body
        LIMIT {{limit:UInt32}}
        """,
        {
            "org": org,
            "ns": namespace,
            "uri": source_uri,
            "min_chars": int(min_chars),
            "places": IDENTICAL_PLACES,
            "limit": IDENTICAL_BODIES_MAX + 1,
        },
    )
    bodies = [
        IdenticalBody(
            body_sha256=str(r["body"]),
            documents=int(r["documents"]),
            places=[(str(u), str(k)) for u, k in r["places"]],
        )
        for r in rows[:IDENTICAL_BODIES_MAX]
    ]
    return bodies, len(rows) > IDENTICAL_BODIES_MAX
