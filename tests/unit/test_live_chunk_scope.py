"""A statement that serves a request reads only its own scope's retired ingestions.

The live-chunk predicate excludes retired ingestions with a subquery over
`loom.chunk_supersessions`. A request's statement names the org and the namespaces it
reads there, a prefix of the table's sort key, so another tenant's retired ingestions
are neither read nor able to change what the statement returns. The tuple the
predicate compares names the columns that scope leaves free: a column it leaves out
is held to one value by the chunk read and by the subquery.
"""

from __future__ import annotations

import asyncio
import dataclasses
import re
from contextlib import AbstractAsyncContextManager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NamedTuple

import pytest
from clickhouse_connect.driver.exceptions import DatabaseError

from server.knowledge.app import bm25, source_search
from server.knowledge.app.search import (
    HybridSearchQuery,
    hybrid_search,
    keys_search,
    lexical_search,
)
from server.knowledge.domain.live_chunks import (
    LIVE_CHUNK_SQL_ALL,
    live_chunk_at_sql,
    live_chunk_sql,
)
from server.knowledge.domain.screen import HELD_UNEMBEDDED
from server.knowledge.store import chunk_terms, source_candidates, source_documents, sources
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store import inspect as inspect_repo
from server.knowledge.store import past_time as past_time_repo
from server.knowledge.store import restore as restore_repo
from server.knowledge.store import vector_index as vector_index_repo
from server.memory.store import term_freq
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

ROOT = Path(__file__).resolve().parents[2]
MODEL = "embed-a"
OTHER_MODEL = "embed-b"

# A retired ingestion's key in the side table, in its sort order.
_KEY = ("org", "namespace", "embedding_model", "source_uri", "doc_version")
_SUBQUERY_HEAD = re.compile(
    r"\(([\w, ]+)\) NOT IN \(SELECT ([\w, ]+) FROM loom\.chunk_supersessions"
)
_SCOPED = re.compile(
    r"^ WHERE org = \{org:String\} AND namespace (= \{\w+:String\}|IN \{\w+:Array\(String\)\})"
    r"( AND embedding_model = \{\w+:String\})?$"
)


class _Subquery(NamedTuple):
    """One liveness subquery of a statement."""

    # The columns of the tuple it compares.
    columns: tuple[str, ...]
    # What follows the side table's name, up to the subquery's closing parenthesis: ''
    # for one that names no scope.
    scope: str
    # The terms of the chunk read it filters: the statement from the `loom.chunks` it
    # reads to the tuple.
    chunk_read: str


def _subqueries(sql: str) -> list[_Subquery]:
    """Each liveness subquery of `sql`. Fails on one whose tuple and SELECT list
    differ: the comparison would be of other columns than the ones it reads."""
    found = []
    for head in _SUBQUERY_HEAD.finditer(sql):
        assert head[1] == head[2], f"the tuple ({head[1]}) is compared with ({head[2]})"
        rest = sql[head.end() :]
        depth, end = 0, 0
        for end, char in enumerate(rest):  # noqa: B007 — `end` is the closing parenthesis
            if char == ")" and depth == 0:
                break
            depth += {"(": 1, ")": -1}.get(char, 0)
        chunk_read = sql[sql.rfind("loom.chunks", 0, head.start()) : head.start()]
        found.append(_Subquery(tuple(head[1].split(", ")), rest[:end], chunk_read))
    return found


def _subquery_scopes(sql: str) -> list[str]:
    """The scope of each liveness subquery of `sql`."""
    return [subquery.scope for subquery in _subqueries(sql)]


def _held_to(column: str, terms: str, params: dict[str, Any] | None) -> Any:
    """The one value `terms` hold `column` to: the value bound to its equality or to its
    one-element list, None when they hold it to no one value. With no `params` (a
    statement not sent) the value is the parameter's name."""
    equal = re.search(rf"(?<![\w.]){column} = \{{(\w+):String\}}", terms)
    if equal:
        return equal[1] if params is None else params[equal[1]]
    listed = re.search(rf"(?<![\w.]){column} IN \{{(\w+):Array\(String\)\}}", terms)
    if listed and params is not None and len(params[listed[1]]) == 1:
        return params[listed[1]][0]
    return None


def _left_out_unfixed(sql: str, params: dict[str, Any] | None = None) -> list[str]:
    """The faults of the tuples of `sql`: a column a tuple leaves out that the chunk
    read and the subquery do not hold to the same one value, so a retired ingestion
    that differs in it could hide a live chunk; a tuple that is not the key's columns
    in order. [] for a statement with none."""
    faults = []
    for columns, scope, chunk_read in _subqueries(sql):
        if columns != tuple(c for c in _KEY if c in columns) or columns[-2:] != _KEY[-2:]:
            faults.append(f"the tuple is {columns}")
        for column in set(_KEY) - set(columns):
            inside, outside = (_held_to(column, t, params) for t in (scope, chunk_read))
            if inside is None or inside != outside:
                faults.append(
                    f"{column} is left out: the subquery holds it to {inside!r}, "
                    f"the chunk read to {outside!r}"
                )
    return faults


def _search(*namespaces: str, model: str = MODEL, width: int = 8) -> HybridSearchQuery:
    """A search of `namespaces` that every leg answers."""
    return HybridSearchQuery(
        org="o",
        namespaces=namespaces,
        embedding_model=model,
        query_vec=[0.1] * width,
        top_k=20,
        tokens=["refund"],
        idfs=[1.0],
        avgdl=10.0,
        keys=["refund"],
    )


async def _legs(query: HybridSearchQuery, ch: Any) -> None:
    await hybrid_search(query, ch=ch)
    await lexical_search(query, ch=ch)
    await keys_search(query, ch=ch)


async def _drain(stream: AbstractAsyncContextManager[Any]) -> None:
    """Open a streamed read and read it to its end."""
    async with stream as rows:
        async for _ in rows:
            pass


async def _drive(ch: RecordingCH, monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    """Issue the statements of each request path that reads live chunks; the number of
    statements recorded before each path, by its name."""
    monkeypatch.setattr(source_documents, "get_client", lambda: ch)
    monkeypatch.setattr(source_candidates, "get_client", lambda: ch)
    monkeypatch.setattr(source_documents.pg, "enabled", lambda: False)
    bm25.reset_cache()
    query = HybridSearchQuery(
        org="o",
        namespaces=("a", "b"),
        embedding_model=MODEL,
        query_vec=[0.1] * 8,
        top_k=5,
        tokens=["refund"],
        idfs=[1.0],
        avgdl=10.0,
        keys=["refund"],
    )
    key = ("a", "doc", 0, 1, 1)
    # A read plan whose one source mirrors namespace `a`; the fake answers no candidate,
    # so the plan checks none.
    plan: Any = SimpleNamespace(
        discovery_sources={("mirror", "s1"): "a"},
        discovery_reader=None,
        failed=False,
        unread=False,
    )
    paths: dict[str, Any] = {
        "search vector leg": lambda: hybrid_search(query, ch=ch),
        "search lexical leg": lambda: lexical_search(query, ch=ch),
        "search keys leg": lambda: keys_search(query, ch=ch),
        "list": lambda: documents_repo._live_chunk_counts("o", [("a", "doc"), ("b", "doc")], ch),
        "get": lambda: chunks_repo.list_for_doc("o", "a", "doc", embedding_model=MODEL, ch=ch),
        "document counts": lambda: chunks_repo.count_active_for_doc("o", "a", "doc", ch=ch),
        "revision counts": lambda: chunks_repo.count_revision(
            "o", "a", "doc", revision=1, upto_version=1, ch=ch
        ),
        "version counts": lambda: chunks_repo.count_version("o", "a", "doc", 1, ch=ch),
        "live versions": lambda: chunks_repo.live_versions_by_uri(
            "o", "a", ["doc"], embedding_model=MODEL, ch=ch
        ),
        "retire": lambda: chunks_repo.mark_doc_superseded(
            "o", "a", "doc", embedding_model=MODEL, ch=ch
        ),
        "inspect": lambda: inspect_repo.chunk_models("o", "a", ch=ch),
        "inspect documents": lambda: inspect_repo.document_chunks("o", "a", ["doc"], MODEL, ch=ch),
        "restore": lambda: restore_repo.live_versions("o", "a", "doc", 1, ch=ch),
        "BM25 corpus statistics": lambda: bm25.corpus_stats(
            ch, org="o", namespaces=["a", "b"], embedding_model=MODEL
        ),
        "BM25 term frequencies": lambda: term_freq.rebuild(
            ch, org="o", namespace="a", planes=("knowledge",)
        ),
        "source copy": lambda: sources.document_at("o", "a", "doc", ch=ch),
        "source copies": lambda: sources.assigned_stored_at("o", "a", "s1", ["doc"], ch=ch),
        "source chunk count": lambda: source_documents.list_chunk_count("o", "a", "doc", 1, None),
        "source chunks": lambda: source_candidates.chunks("o", MODEL, [key], ch=ch),
        "source chunk identities": lambda: _drain(
            source_documents.chunk_candidates("o", "a", "doc", MODEL)
        ),
        "source discovery vector leg": lambda: source_search.collect_leg(
            plan, query, "semantic", limit=5
        ),
        "source discovery lexical leg": lambda: source_search.collect_leg(
            plan, query, "lexical", limit=5
        ),
        "source discovery keys leg": lambda: source_search.collect_leg(
            plan, query, "keys", limit=5
        ),
    }
    starts = {}
    for name, issue in paths.items():
        starts[name] = len(ch.calls)
        try:
            await issue()
        except ValueError:
            # A read that requires a row raises on the fake's empty answer, after its
            # statement was recorded.
            pass
    bm25.reset_cache()
    return starts


def test_every_request_path_statement_scopes_the_subquery(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request path's liveness subquery lacks `org =` and its namespace term
    (it would read every tenant's retired ingestions), names a parameter the statement
    does not bind, or leaves out of its tuple a column the chunk read and the subquery
    do not hold to the same value."""
    ch = RecordingCH(strict=False)
    starts = asyncio.run(_drive(ch, monkeypatch))
    ends = [*list(starts.values())[1:], len(ch.calls)]
    for (name, start), end in zip(starts.items(), ends, strict=True):
        scopes = [
            (scope, statement.params)
            for statement in ch.calls[start:end]
            for scope in _subquery_scopes(statement.sql)
        ]
        assert scopes, f"{name}: no statement with the liveness subquery was issued"
        for scope, params in scopes:
            assert _SCOPED.match(scope), f"{name}: the subquery's scope is {scope!r}"
            unbound = set(re.findall(r"\{(\w+):", scope)) - set(params)
            assert not unbound, f"{name}: the subquery names unbound {sorted(unbound)}"
        for statement in ch.calls[start:end]:
            faults = _left_out_unfixed(statement.sql, statement.params)
            assert not faults, f"{name}: {faults}"


def test_the_search_legs_scope_the_subquery_by_model() -> None:
    """A search reads one embedding model, so its subquery reads that model's retired
    ingestions only: fails when a leg drops the model from the scope."""
    scoped = live_chunk_sql(namespaces="nss", model="model")
    assert scoped.endswith(
        " WHERE org = {org:String} AND namespace IN {nss:Array(String)}"
        " AND embedding_model = {model:String})"
    )
    ch = RecordingCH(strict=False)
    query = HybridSearchQuery(
        org="o",
        namespaces=("a",),
        embedding_model=MODEL,
        query_vec=[0.1] * 8,
        top_k=5,
        tokens=["refund"],
        idfs=[1.0],
        avgdl=10.0,
        keys=["refund"],
    )

    async def legs() -> None:
        await hybrid_search(query, ch=ch)
        await lexical_search(query, ch=ch)
        await keys_search(query, ch=ch)

    asyncio.run(legs())
    assert len(ch.calls) == 3
    for statement in ch.calls:
        assert scoped in statement.sql
        assert statement.params["nss"] == ["a"] and statement.params["model"] == MODEL


def test_the_search_legs_tuple_names_only_the_free_columns() -> None:
    """A search holds the org and the model to one value in its chunk read and in the
    subquery, and a statement of one namespace holds that too, so the tuple names what
    is left. Fails when a leg's tuple names a column both sides fix, which ClickHouse
    hashes for every chunk the scan reads, or leaves out one they do not."""
    retired = " FROM loom.chunk_supersessions WHERE org = {org:String} AND namespace"
    of_model = " AND embedding_model = {model:String}"
    assert live_chunk_sql(namespaces="nss", model="model") == (
        "doc_superseded_at IS NULL AND (namespace, source_uri, doc_version) NOT IN "
        f"(SELECT namespace, source_uri, doc_version{retired} IN {{nss:Array(String)}}{of_model})"
    )
    assert live_chunk_sql(namespace_set="cands", model="model") == (
        "doc_superseded_at IS NULL AND (namespace, source_uri, doc_version) NOT IN "
        "(SELECT namespace, source_uri, doc_version FROM loom.chunk_supersessions "
        f"WHERE org = {{org:String}} AND has(cands, namespace){of_model})"
    )
    assert live_chunk_sql(namespace="ns", model="model") == (
        "doc_superseded_at IS NULL AND (source_uri, doc_version) NOT IN "
        f"(SELECT source_uri, doc_version{retired} = {{ns:String}}{of_model})"
    )
    assert live_chunk_at_sql(namespace="ns", model="model") == (
        "doc_version <= {k:UInt64} AND doc_superseded_at IS NULL AND (source_uri, doc_version) "
        f"NOT IN (SELECT source_uri, doc_version{retired} = {{ns:String}}{of_model}"
        " AND superseded_at <= {k_s:DateTime})"
    )
    assert live_chunk_sql(namespace="ns", model="model", alias="c").startswith(
        "c.doc_superseded_at IS NULL AND (c.source_uri, c.doc_version) NOT IN (SELECT source_uri,"
    )

    def tuples(query: HybridSearchQuery) -> list[tuple[str, ...]]:
        ch = RecordingCH(strict=False)
        asyncio.run(_legs(query, ch))
        for statement in ch.calls:
            assert not _left_out_unfixed(statement.sql, statement.params), statement.sql
        return [s.columns for statement in ch.calls for s in _subqueries(statement.sql)]

    # A search of now names its namespaces as a list; one at a past time reads one.
    assert tuples(_search("a", "b")) == [("namespace", "source_uri", "doc_version")] * 3
    past = dataclasses.replace(_search("a"), record_ns=7)
    assert tuples(past) == [("source_uri", "doc_version")] * 3


def test_a_shape_that_does_not_fix_the_model_keeps_it_in_the_tuple() -> None:
    """A read across embedding models compares the model. Fails when a shape whose scope
    names no one model leaves it out of the tuple: a version retired under one model
    would hide the same address and version live under another. The form that names no
    scope compares the whole key."""
    across = "embedding_model, source_uri, doc_version"
    shapes = {
        live_chunk_sql(namespace="ns"): across,
        live_chunk_sql(namespaces="nss"): f"namespace, {across}",
        live_chunk_sql(namespace_set="cands"): f"namespace, {across}",
        live_chunk_at_sql(namespace="ns"): across,
        live_chunk_at_sql(namespace="ns", not_model="model"): across,
        live_chunk_at_sql(namespace="ns", source_uri="uri"): across,
        live_chunk_at_sql(namespace="ns", source_uris="uris"): across,
        LIVE_CHUNK_SQL_ALL: f"org, namespace, {across}",
    }
    for sql, columns in shapes.items():
        assert [", ".join(s.columns) for s in _subqueries(sql)] == [columns], sql


def test_a_statement_the_paths_above_do_not_send_fixes_what_its_tuple_leaves_out() -> None:
    """The index build, the postings report and the integrity census hold statements the
    request paths above do not send. Fails when one of them leaves out of its tuple a
    column its chunk read and its subquery do not hold to the same parameter."""
    from server.observability import integrity_census

    statements = {
        "index build count": vector_index_repo.MISSING,
        "index build fill": vector_index_repo.FILL,
        "index counts": vector_index_repo.COUNTS,
        "index counts past the last chunk": vector_index_repo.COUNTS_TAIL,
        "index live chunks": vector_index_repo.LIVE_CHUNKS,
        "index exact neighbours": vector_index_repo.EXACT_NEIGHBOURS,
        "postings": chunk_terms.POSTINGS,
        "postings of an org": chunk_terms.ORG_POSTINGS,
        "integrity census": integrity_census.graph_sql("namespace > {ns_lo:String}"),
    }
    for name, sql in statements.items():
        assert _subqueries(sql), f"{name}: no liveness subquery"
        assert not _left_out_unfixed(sql), f"{name}: {_left_out_unfixed(sql)}"


def test_only_the_named_readers_use_the_unscoped_form() -> None:
    """The erasure health statement reads every namespace in one statement. Fails when
    another module imports the unscoped form or builds it from the private helper."""
    importers, builders = set(), set()
    for path in (ROOT / "server").rglob("*.py"):
        text = path.read_text()
        rel = str(path.relative_to(ROOT))
        if "LIVE_CHUNK_SQL_ALL" in text:
            importers.add(rel)
        if "_live_chunk_sql(" in text:
            builders.add(rel)
    assert importers == {
        "server/knowledge/domain/live_chunks.py",
        "server/erasure/store/health.py",
    }
    assert builders == {"server/knowledge/domain/live_chunks.py"}
    assert " WHERE " not in LIVE_CHUNK_SQL_ALL


def test_the_integrity_census_reads_the_retired_ingestions_of_its_candidates() -> None:
    """The census's edge statement scopes the side table by the org and the namespaces
    it computes: fails when it reads every org's retired ingestions again."""
    from server.observability import integrity_census

    sql = integrity_census.graph_sql("namespace > {ns_lo:String}")
    assert _subquery_scopes(sql) == [" WHERE org = {org:String} AND has(candidates, namespace)"]


def _chunk(org: str, namespace: str, uri: str, *, model: str = MODEL) -> str:
    return (
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
        "doc_version, embedding_model, embedding_dim, embedding) VALUES "
        f"('{org}', '{namespace}', '{uri}', 0, 'deploy window', 'runbook', 1, '{model}', "
        "3072, arrayWithConstant(3072, toBFloat16(0.1)))"
    )


def _retired(org: str, namespace: str, uri: str, *, model: str = MODEL) -> str:
    return (
        "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model, source_uri, "
        f"doc_version, superseded_at) VALUES ('{org}', '{namespace}', '{model}', '{uri}', 1, "
        "now())"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_retired_version_in_another_namespace_does_not_hide_a_live_one() -> None:
    """The same address and version is live in namespace `a`, retired in namespace `b`,
    retired in another org's `a` and retired in `a` under another model. Each read
    returns its own scope's live chunks only: fails when a retired ingestion of another
    namespace, org or model hides a live chunk, and when the scope a statement names
    misses its own retired ingestions, which would serve them as live."""
    ch = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("o", "a", "doc"),
        _chunk("o", "b", "doc"),
        _retired("o", "b", "doc"),
        _chunk("p", "a", "doc"),
        _retired("p", "a", "doc"),
        _chunk("o", "a", "doc", model=OTHER_MODEL),
        _retired("o", "a", "doc", model=OTHER_MODEL),
        _chunk("o", "a", "old"),
        _retired("o", "a", "old"),
    )

    def found(org: str, *namespaces: str, model: str = MODEL) -> set[tuple[str, str]]:
        query = HybridSearchQuery(
            org=org,
            namespaces=namespaces,
            embedding_model=model,
            query_vec=[0.1] * 3072,
            top_k=20,
        )
        return {(h.namespace, h.source_uri) for h in asyncio.run(hybrid_search(query, ch=ch))}

    # The namespace list, with the model: the search legs.
    assert found("o", "a") == {("a", "doc")}
    assert found("o", "a", "b") == {("a", "doc")}
    assert found("o", "b") == set()
    assert found("p", "a") == set()
    assert found("o", "a", model=OTHER_MODEL) == set()
    # One namespace, across models: only the live model's chunk counts.
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "a", "doc", ch=ch)) == 1
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "a", "old", ch=ch)) == 0
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "b", "doc", ch=ch)) == 0
    # One namespace and one model.
    live = chunks_repo.live_versions_by_uri
    assert asyncio.run(live("o", "a", ["doc", "old"], embedding_model=MODEL, ch=ch)) == {"doc": {1}}
    assert asyncio.run(live("o", "a", ["doc"], embedding_model=OTHER_MODEL, ch=ch)) == {}
    # The namespaces of a page of documents, across models.
    counts = asyncio.run(
        documents_repo._live_chunk_counts("o", [("a", "doc"), ("a", "old"), ("b", "doc")], ch)
    )
    assert counts == {("a", "doc"): 1}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_retired_version_of_another_model_at_the_same_address_does_not_hide_a_live_one() -> None:
    """One address and version is live under one model and retired under another, in one
    namespace. Fails when a read across models leaves the model out of its tuple (the
    other model's retirement hides the live chunk), and when a read of one model reads
    another model's retirements or misses its own."""
    ch = LocalCH(
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        _chunk("o", "a", "doc"),
        _chunk("o", "a", "doc", model=OTHER_MODEL),
        _retired("o", "a", "doc", model=OTHER_MODEL),
    )

    def found(query: HybridSearchQuery) -> set[tuple[str, str]]:
        return {(h.namespace, h.source_uri) for h in asyncio.run(hybrid_search(query, ch=ch))}

    # The model fixed, the namespaces a list: the search legs.
    assert found(_search("a", width=3072)) == {("a", "doc")}
    assert found(_search("a", model=OTHER_MODEL, width=3072)) == set()
    # The model fixed, one namespace.
    live = chunks_repo.live_versions_by_uri
    assert asyncio.run(live("o", "a", ["doc"], embedding_model=MODEL, ch=ch)) == {"doc": {1}}
    assert asyncio.run(live("o", "a", ["doc"], embedding_model=OTHER_MODEL, ch=ch)) == {}
    # Across models, one namespace and a list of them.
    assert asyncio.run(chunks_repo.count_active_for_doc("o", "a", "doc", ch=ch)) == 1
    counts = asyncio.run(documents_repo._live_chunk_counts("o", [("a", "doc")], ch))
    assert counts == {("a", "doc"): 1}
    # At a time after the retirement: the vector leg under each model, and the reads
    # across models.
    after = datetime(2100, 1, 1)
    at = {"k": 7, "k_s": after}
    past = dataclasses.replace(_search("a", width=3072), record_ns=4_102_444_800 * 10**9)
    assert found(past) == {("a", "doc")}
    assert found(dataclasses.replace(past, embedding_model=OTHER_MODEL)) == set()
    passages = asyncio.run(past_time_repo.passages_at("o", "a", MODEL, "doc", **at, ch=ch))
    assert [p["doc_version"] for p in passages] == [1]
    ingestions = past_time_repo.ingestions_at("o", "a", OTHER_MODEL, ["doc"], **at, ch=ch)
    assert [(i["source_uri"], i["read_by_legs"]) for i in asyncio.run(ingestions)] == [("doc", 0)]


def test_the_predicate_at_a_time_bounds_the_stamp_and_the_retirement() -> None:
    """Fails when a read at a record time counts an ingestion written after it, counts
    one retired after it as retired, or reads another namespace's retirements."""
    sql = live_chunk_at_sql(namespace="ns", model="model")
    assert sql.startswith("doc_version <= {k:UInt64} AND doc_superseded_at IS NULL AND ")
    assert sql.endswith(
        "FROM loom.chunk_supersessions WHERE org = {org:String} AND namespace = {ns:String}"
        " AND embedding_model = {model:String} AND superseded_at <= {k_s:DateTime})"
    )
    assert "embedding_model" not in _subquery_scopes(live_chunk_at_sql(namespace="ns"))[0]
    # A statement that reads every model but one reads those models' retirements.
    assert live_chunk_at_sql(namespace="ns", not_model="model").endswith(
        " AND namespace = {ns:String} AND embedding_model != {model:String}"
        " AND superseded_at <= {k_s:DateTime})"
    )


@pytest.mark.parametrize(
    "pair",
    [
        {"source_uri": "uri", "source_uris": "uris"},
        {"model": "model", "not_model": "other"},
    ],
    ids=["the documents", "the models"],
)
def test_the_predicate_at_a_time_takes_one_of_each_pair(pair: dict[str, str]) -> None:
    """Fails when two terms that name the same bound of the subquery are both taken:
    the second would narrow the first without the caller seeing it."""
    with pytest.raises(ValueError, match="at most one of " + " and ".join(pair)):
        live_chunk_at_sql(namespace="ns", **pair)


def test_a_read_of_named_documents_at_a_time_reads_their_retirements_alone() -> None:
    """Fails when the passages of one document, or the ingestions of the documents a
    search judges, are read with a liveness subquery that names no address (it would
    read every retirement row of the namespace), or one the statement does not bind."""
    ch = RecordingCH(strict=False)
    at = datetime(2031, 5, 1, 12, 0, 0)

    async def reads() -> None:
        await past_time_repo.passages_at("o", "a", MODEL, "doc", 7, at, ch=ch)
        await past_time_repo.ingestions_at("o", "a", MODEL, ["doc", "old"], 7, at, ch=ch)

    asyncio.run(reads())
    passages, ingestions = ch.calls
    for statement, address in (
        (passages, "source_uri = {uri:String}"),
        (ingestions, "source_uri IN {uris:Array(String)}"),
    ):
        (scope,) = _subquery_scopes(statement.sql)
        assert scope == (
            " WHERE org = {org:String} AND namespace = {ns:String}"
            f" AND {address} AND superseded_at <= {{k_s:DateTime}}"
        )
        assert not set(re.findall(r"\{(\w+):", scope)) - set(statement.params)
        assert not _left_out_unfixed(statement.sql, statement.params)
    assert (passages.params["uri"], ingestions.params["uris"]) == ("doc", ["doc", "old"])


def test_an_address_term_narrows_only_the_retired_ingestions_read() -> None:
    """Fails when the address term reaches the chunk read, which the statement narrows
    itself, or when the form without one changes."""
    listed = "source_uri IN (SELECT source_uri FROM listed)"
    plain = live_chunk_sql(namespace="ns", model="em")
    narrowed = live_chunk_sql(namespace="ns", model="em", addresses=listed)
    assert narrowed == plain[:-1] + f" AND {listed})"
    assert live_chunk_sql(namespace="ns", model="em", addresses="") == plain
    (scope,) = _subquery_scopes(narrowed)
    assert scope.endswith(f" AND embedding_model = {{em:String}} AND {listed}")


def _reuse_lookup(**kw: Any) -> list[Any]:
    """The statements one stored-vector lookup of namespace `a` sends."""
    ch = RecordingCH(strict=False)
    asyncio.run(chunks_repo.vectors_by_input("o", "a", MODEL, 8, ["d1", "d2"], ch=ch, **kw))
    return ch.calls


def test_the_stored_vector_lookup_reads_live_chunks_at_the_writes_addresses() -> None:
    """Fails when the lookup reads a retired, erased or held chunk's vector, reads the
    namespace's whole range or its every retired ingestion for addresses it was given, or
    writes an address or a digest into the statement's text or parameters, where the
    query log keeps them."""
    uris = ["doc/one", 'doc/"two"']
    (statement,) = _reuse_lookup(source_uris=uris)
    sql = statement.sql
    assert "doc_superseded_at IS NULL" in sql
    # A held chunk keeps a zero vector of the full width under a width of 0.
    assert " AND embedding_dim = {dim:UInt16} AND length(embedding) = {dim:UInt16} " in sql
    assert (
        " AND source_uri IN (SELECT source_uri FROM listed)"
        " AND embed_input_sha256 IN (SELECT sha FROM wanted)"
    ) in sql
    (scope,) = _subquery_scopes(sql)
    assert scope.endswith(" AND source_uri IN (SELECT source_uri FROM listed)")
    assert not _left_out_unfixed(sql, statement.params)
    assert statement.params == {"org": "o", "ns": "a", "em": MODEL, "dim": 8}
    assert not any(u in sql for u in uris) and "d1" not in sql
    files = {f.name: (f.structure, f.fmt, f.data) for f in statement.external_data.files}
    assert files == {
        "listed": (
            "source_uri String",
            "JSONEachRow",
            b'{"source_uri": "doc/one"}\n{"source_uri": "doc/\\"two\\""}',
        ),
        "wanted": ("sha String", "JSONEachRow", b'{"sha": "d1"}\n{"sha": "d2"}'),
    }


def test_the_namespace_wide_probe_reads_the_retired_ingestions_of_its_candidates() -> None:
    """Fails when the probe's liveness subquery reads every retired ingestion of the
    namespace instead of those of the addresses whose chunks hold a probed digest."""
    (statement,) = _reuse_lookup()
    assert statement.external_data is None
    assert statement.params["shas"] == ["d1", "d2"]
    assert " AND embed_input_sha256 IN {shas:Array(String)} AND " in statement.sql
    (scope,) = _subquery_scopes(statement.sql)
    assert scope.endswith(
        " AND embedding_model = {em:String} AND source_uri IN (SELECT source_uri FROM loom.chunks"
        " WHERE org = {org:String} AND namespace = {ns:String} AND embedding_model = {em:String}"
        " AND embed_input_sha256 IN {shas:Array(String)})"
    )
    assert not _left_out_unfixed(statement.sql, statement.params)


@dataclasses.dataclass
class _BoundCH:
    """Records each read's settings, and raises `error` when one is set."""

    error: Exception | None = None
    settings: list[dict[str, Any] | None] = dataclasses.field(default_factory=list)

    async def query_all(
        self, sql: str, params: Any = None, *, settings: Any = None, **_: Any
    ) -> list[Any]:
        self.settings.append(settings)
        if self.error is not None:
            raise self.error
        return []


def test_the_probe_reads_at_most_its_row_bound_and_finds_nothing_past_it() -> None:
    """Fails when the namespace-wide probe reads with no row bound, or when a namespace
    too large for it fails the write or hides another error."""
    ch = _BoundCH()

    def probe(**kw: Any) -> dict[str, list[float]]:
        return asyncio.run(chunks_repo.vectors_by_input("o", "a", MODEL, 8, ["d1"], ch=ch, **kw))

    probe()
    probe(source_uris=["doc"])
    bound = {"max_rows_to_read": chunks_repo.PROBE_ROWS_READ, "read_overflow_mode": "throw"}
    assert ch.settings == [bound, None]
    ch.error = server_error("Limit for rows exceeded, max rows: 100.00 thousand", code=158)
    assert probe() == {}
    with pytest.raises(DatabaseError):
        probe(source_uris=["doc"])
    ch.error = server_error("Memory limit exceeded", code=241)
    with pytest.raises(DatabaseError):
        probe()


def test_the_live_inputs_read_names_digests_in_chunk_order_at_its_addresses() -> None:
    """Fails when the read of a re-chunk's live inputs takes a retired, erased, other
    model's or unembedded chunk, orders them otherwise than by chunk, reads the
    namespace's every retired ingestion, or writes an address into the statement's text
    or parameters."""
    uris = ["doc/one", 'doc/"two"']
    ch = RecordingCH().on("embed_input_sha256", [{"source_uri": "doc/one", "inputs": ["a", "b"]}])
    got = asyncio.run(chunks_repo.live_inputs("o", "a", MODEL, 8, uris, ch=ch))
    assert got == {"doc/one": ["a", "b"]}
    (statement,) = ch.calls
    sql = statement.sql
    assert "doc_superseded_at IS NULL" in sql
    assert "arrayMap(c -> c.2, arraySort(groupUniqArray((chunk_idx, embed_input_sha256))))" in sql
    # A held value's placeholder chunk has no vector on purpose and counts as embedded.
    assert (
        " AND embedding_model = {em:String} AND source_uri IN (SELECT source_uri FROM listed)"
        " AND (embedding_dim = {dim:UInt16} OR startsWith(embed_last_error, {held:String}))" in sql
    )
    assert sql.endswith(" GROUP BY source_uri LIMIT {n:UInt32}")
    (scope,) = _subquery_scopes(sql)
    assert scope.endswith(" AND source_uri IN (SELECT source_uri FROM listed)")
    assert not _left_out_unfixed(sql, statement.params)
    assert statement.params == {
        "org": "o",
        "ns": "a",
        "em": MODEL,
        "dim": 8,
        "held": HELD_UNEMBEDDED,
        "n": 2,
    }
    assert not any(u in sql for u in uris)
    files = {f.name: (f.structure, f.data) for f in statement.external_data.files}
    assert files == {
        "listed": (
            "source_uri String",
            b'{"source_uri": "doc/one"}\n{"source_uri": "doc/\\"two\\""}',
        )
    }
    assert asyncio.run(chunks_repo.live_inputs("o", "a", MODEL, 8, [], ch=ch)) == {}
    assert len(ch.calls) == 1


def test_a_lookup_of_nothing_or_at_no_address_sends_no_statement() -> None:
    assert _reuse_lookup(source_uris=[]) == []
    ch = RecordingCH(strict=False)
    asyncio.run(chunks_repo.vectors_by_input("o", "a", MODEL, 8, [], source_uris=["doc"], ch=ch))
    assert ch.calls == []
