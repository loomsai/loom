"""The withhold bound of a source assigned to a worker subject, against ClickHouse and
the server: search and the list of documents leave out the copies of a source nobody
verified within the bound, `knowledge.access.explain` counts them for no reader, nothing
is deleted, and they are served again when the worker's next turn ends without an error.

Each process of the server keeps a namespace's stamps for `STAMP_CACHE_SECONDS`, a test
back-dates a stamp behind their backs, and a worker's commit drops the stamp of the one
process that took it. So a case waits for the condition it expects, withheld or served
again, for at most that long (`within_cache_life`), and a case that reads a withheld
copy again afterwards first waits out the life of a kept stamp (`_withhold`): one answer
shows one process.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.core import pg
from tests.integration._eventually import overrides_adopted, within_cache_life
from tests.integration._resources import past_rate_limit
from tests.integration.test_knowledge_source_expiry import (
    _assign,
    _bound,
    _entry,
    _host,
    _imported,
    _left,
    _pass_over,
    connected,  # noqa: F401 — the fixture of a pass run in the test process
)
from tests.integration.test_knowledge_source_expiry import _listed as _source_list
from tests.integration.test_source_worker_turn_ch import HOME, _assigned, _claimed, _post

TWO_DAYS = timedelta(days=2)
QUERY = "kiln firing log shelves before dusk"
# An exact key: a query of this one identifier runs the exact-key leg.
KEY = "kiln_log"


def _searched(base: str, token: str, org: str, **more: Any) -> set[tuple[str, str]]:
    """The (namespace, address) of every hit of a search of the org's home."""
    body = {"org": org, "namespace": HOME, "query": QUERY, "top_k": 20, **more}
    found = _post(base, token, "knowledge.search", body)
    assert found.status_code == 200, found.text[:300]
    # A search of one namespace leaves a hit's namespace empty.
    return {(hit["namespace"] or HOME, hit["source_uri"]) for hit in found.json()["results"]}


def _found(base: str, token: str, org: str, **more: Any) -> set[str]:
    return {uri for _namespace, uri in _searched(base, token, org, **more)}


def _listed(base: str, token: str, org: str) -> set[str]:
    listed = _post(base, token, "knowledge.list", {"org": org, "namespace": HOME, "limit": 100})
    assert listed.status_code == 200, listed.text[:300]
    return {row["source_uri"] for row in listed.json()["rows"]}


def _stored(ch_client: Any, org: str, prefix: str) -> tuple[int, int, int, Any]:
    """What the store holds under an address prefix of the org's home: live documents,
    chunks, the newest chunk version and the newest chunk write."""
    at = {"org": org, "ns": HOME, "prefix": prefix}
    where = (
        "org = {org:String} AND namespace = {ns:String} AND startsWith(source_uri, {prefix:String})"
    )
    (documents,) = ch_client.query(
        f"SELECT count() FROM loom.documents FINAL WHERE {where} AND superseded_at IS NULL",
        parameters=at,
    ).result_rows
    (chunks,) = ch_client.query(
        f"SELECT count(), max(doc_version), max(ingested_at) FROM loom.chunks WHERE {where}",
        parameters=at,
    ).result_rows
    return int(documents[0]), int(chunks[0]), int(chunks[1]), chunks[2]


def _keyed(ch_client: Any, org: str) -> None:
    """Give every chunk of the org's home the exact key `KEY`, as an extractor gives the
    block that defines it: a worker uploads text, and a text chunk has no key."""
    ch_client.command(
        "ALTER TABLE loom.chunks UPDATE keys = [{key:String}] WHERE org = {org:String}"
        " AND namespace = {ns:String} SETTINGS mutations_sync = 2",
        parameters={"org": org, "ns": HOME, "key": KEY},
    )


def _stale_and_fresh(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, str]:
    """An org whose home holds one copy of a source nobody verified for two days and
    one of a source verified an hour ago, each with the key `KEY`, and of which the
    server has read no stamp: the org and the two copies' address prefixes, the
    withheld source's first."""
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, label)
    _assign(base, _host(mint_test_token, org), org, "fresh-notes")
    ids = _imported(base, worker, org, {"notes", "fresh-notes"})
    _keyed(ch_client, org)
    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    _left(ch_client, org, "fresh-notes", "ok", timedelta(hours=1))
    return org, f"source-doc:{ids['notes']}:", f"source-doc:{ids['fresh-notes']}:"


def _by_key(base: str, token: str, org: str) -> set[str]:
    """The addresses the exact-key leg found: the hits that say which key matched."""
    found = _post(
        base, token, "knowledge.search", {"org": org, "namespace": HOME, "query": KEY, "top_k": 20}
    )
    assert found.status_code == 200, found.text[:300]
    return {hit["source_uri"] for hit in found.json()["results"] if KEY in hit["keys_matched"]}


def _search_query(base: str, token: str, org: str) -> set[str]:
    """The addresses in the knowledge section of a `search.query`."""
    body = {"org": org, "namespace": HOME, "query": QUERY, "top_k": 20}
    found = _post(base, token, "search.query", body)
    assert found.status_code == 200, found.text[:300]
    return {hit["source_uri"] for hit in found.json()["knowledge"]["results"]}


def _stack(base: str, token: str, org: str) -> set[str]:
    """The addresses in the knowledge section of a `memory.stack`."""
    body = {"org": org, "namespace": HOME, "agent": "reader", "seed_query": QUERY}
    built = _post(
        base, token, "memory.stack", {**body, "include_knowledge": True, "knowledge_top_k": 20}
    )
    assert built.status_code == 200, built.text[:300]
    return {e["memory_key"] for e in built.json()["entries"] if e["section"] == "knowledge"}


# Each read that ranks chunks, by the leg it runs.
LEGS: dict[str, Any] = {
    "vector": lambda *at: _found(*at, search_mode="semantic"),
    "lexical": lambda *at: _found(*at, search_mode="lexical"),
    "keys": _by_key,
    "search.query": _search_query,
    "memory.stack": _stack,
}


async def _legs(ch_client: Any, org: str, *namespaces: str) -> dict[str, set[str]]:
    """The addresses each leg over `loom.chunks` returns for the org's home and
    `namespaces`, run in the test process: the vector leg asked with a stored chunk's
    own vector, the lexical leg and the exact-key leg."""
    from server.knowledge.app import search

    ((model, vector),) = ch_client.query(
        "SELECT embedding_model, embedding FROM loom.chunks WHERE org = {org:String}"
        " AND namespace = {ns:String} LIMIT 1",
        parameters={"org": org, "ns": HOME},
    ).result_rows
    q = search.HybridSearchQuery(
        org,
        (HOME, *namespaces),
        model,
        list(vector),
        20,
        keys=[KEY],
        tokens=["kiln", "firing"],
        idfs=[1.0, 1.0],
        avgdl=10.0,
    )
    return {
        "vector": {hit.source_uri for hit in await search.hybrid_search(q)},
        "lexical": {hit.source_uri for hit in await search.lexical_search(q)},
        "keys": {hit.source_uri for hit in await search.keys_search(q)},
    }


async def _listed_here(org: str, *namespaces: str) -> set[str]:
    """The addresses the list statement returns for the org's home and `namespaces`,
    run in the test process as `knowledge.list` runs it."""
    from server.knowledge.app import copy_freshness
    from server.knowledge.store import documents as documents_repo

    held = await copy_freshness.withheld(org, [HOME, *namespaces])
    rows = await documents_repo.list_with_chunk_counts(org, [HOME, *namespaces], exclude=held.sql)
    return {row["source_uri"] for row in rows}


def _reader(mint_test_token: Any, org: str, *namespaces: str) -> str:
    return str(
        mint_test_token(
            org=org, namespaces=list(namespaces) or [HOME], roles=["viewer"], subject="vera"
        )
    )


def _verified_again(base: str, worker: str, org: str) -> dict[str, Any]:
    """A turn of the org's one due source in which every document is unchanged: claimed
    and committed with nothing uploaded. The commit's answer."""
    turn = _claimed(base, worker, org)
    mine = {"org": org, "namespace": HOME, "name": turn["source"]["name"], "claim": turn["claim"]}
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200, done.text[:300]
    return dict(done.json())


@pytest.mark.asyncio
async def test_copies_unverified_for_two_days_are_not_found_by_search_or_list(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a copy of a source not verified within the withhold bound is found by
    `knowledge.search` in any mode or listed by `knowledge.list`, or when withholding
    deletes a document or a chunk."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-two-days"
    )
    reader = _reader(mint_test_token, org)
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    prefix = f"source-doc:{source_id}:"
    before = _stored(ch_client, org, prefix)
    assert before[0] == 1 and before[1] >= 1

    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    assert await within_cache_life(lambda: not _found(control_plane_url, reader, org))
    for more in (
        {"search_mode": "semantic"},
        {"search_mode": "lexical"},
        {"search_mode": "lexical", "order": "recent"},
        {"namespace_scope": "this"},
    ):
        assert not _found(control_plane_url, reader, org, **more), more
    assert not _listed(control_plane_url, reader, org)
    assert _stored(ch_client, org, prefix) == before


@pytest.mark.asyncio
async def test_the_worker_verifies_and_they_are_found_again_with_no_embedder_call(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the copies of a withheld source are not served by search and the list
    within the cache's life after its worker's turn ends without an error, or when
    serving them again uploads, chunks or embeds anything: the source's chunk rows have
    not moved."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-verify"
    )
    reader = _reader(mint_test_token, org)
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    prefix = f"source-doc:{source_id}:"
    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    assert await within_cache_life(lambda: not _found(control_plane_url, reader, org))
    before = _stored(ch_client, org, prefix)

    answer = _verified_again(control_plane_url, worker, org)
    assert answer["status"] == "ok" and answer["retired"] == 0

    def served() -> bool:
        found = _found(control_plane_url, reader, org)
        return (
            len(found) == 1
            and all(uri.startswith(prefix) for uri in found)
            and _listed(control_plane_url, reader, org) == found
        )

    assert await within_cache_life(served)
    assert _stored(ch_client, org, prefix) == before


@pytest.mark.asyncio
async def test_copies_unverified_for_eight_days_are_deleted(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when the withhold bound keeps the retirement pass from deleting the copies
    of a source nobody verified within the copy age bound."""
    from server.knowledge.app import source_retirements as cleanup

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-eight-days"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    prefix = f"source-doc:{source_id}:"
    _left(ch_client, org, "notes", "ok", _bound() + timedelta(days=1))
    with _pass_over(_entry(org, "notes", source_id)):
        await cleanup.run_once()
    assert _stored(ch_client, org, prefix)[0] == 0
    assert not _found(control_plane_url, _reader(mint_test_token, org), org)


@pytest.mark.asyncio
async def test_a_fresh_source_and_a_persons_document_elsewhere_are_still_served(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a withheld source takes with it the copies of a source verified an
    hour ago, or a document at an ordinary address, in the same namespace."""
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-beside"
    )
    _assign(control_plane_url, _host(mint_test_token, org), org, "fresh-notes")
    ids = _imported(control_plane_url, worker, org, {"notes", "fresh-notes"})
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    own = {"source_uri": "ledgers/kiln.md", "content": "My own kiln firing log: shelves at dusk."}
    added = _post(
        control_plane_url, writer, "knowledge.add", {"org": org, "namespace": HOME, **own}
    )
    assert added.status_code == 200, added.text[:300]
    reader = _reader(mint_test_token, org)

    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    _left(ch_client, org, "fresh-notes", "ok", timedelta(hours=1))
    stale, fresh = f"source-doc:{ids['notes']}:", f"source-doc:{ids['fresh-notes']}:"

    def served() -> bool:
        return not any(uri.startswith(stale) for uri in _found(control_plane_url, reader, org))

    assert await within_cache_life(served)
    for read in (_found, _listed):
        uris = read(control_plane_url, reader, org)
        assert "ledgers/kiln.md" in uris and len(uris) == 2, uris
        assert any(uri.startswith(fresh) for uri in uris), uris


@pytest.mark.asyncio
async def test_a_members_document_under_a_withheld_prefix_is_withheld_with_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a document a member stored under a withheld source's address prefix is
    served while the source is withheld or deleted by it, when it is not served again
    once the worker verifies, or when the document at the same address in another
    namespace, searched in the same request, is ever left out."""
    from server.knowledge.domain.assigned_source import assigned_uri

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-member"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    inside = assigned_uri(source_id, "members-own")
    writer = mint_test_token(org=org, namespaces=[HOME, "annex"], roles=["writer"], subject="wes")
    for namespace in (HOME, "annex"):
        body = {"source_uri": inside, "content": "My own kiln firing log: shelves at dusk."}
        added = _post(
            control_plane_url, writer, "knowledge.add", {"org": org, "namespace": namespace, **body}
        )
        assert added.status_code == 200, added.text[:300]
    reader = _reader(mint_test_token, org, HOME, "annex")
    both = {"namespaces": [HOME, "annex"]}

    _left(ch_client, org, "notes", "ok", TWO_DAYS)

    def only_the_annex() -> bool:
        return _searched(control_plane_url, reader, org, **both) == {("annex", inside)}

    assert await within_cache_life(only_the_annex)
    assert inside not in _listed(control_plane_url, reader, org)
    assert _stored(ch_client, org, f"source-doc:{source_id}:")[0] == 2

    _verified_again(control_plane_url, worker, org)

    def served_again() -> bool:
        again = _searched(control_plane_url, reader, org, **both)
        return (
            {(HOME, inside), ("annex", inside)} <= again
            and len(again) == 3
            and inside in _listed(control_plane_url, reader, org)
        )

    assert await within_cache_life(served_again)


@pytest.mark.asyncio
async def test_explain_counts_a_withheld_copy_for_no_reader(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `knowledge.access.explain` answers that a person with a grant on the
    namespace reads a copy every read leaves out, or does not name it `copy_withheld`,
    or withholds it while its source is verified within the bound."""
    from server.knowledge.domain.assigned_source import assigned_uri

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-explain"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    admin = _host(mint_test_token, org)
    grant = {"org": org, "namespace": HOME, "subject": "vera", "role": "viewer"}
    granted = _post(control_plane_url, admin, "grants.create", grant)
    assert granted.status_code == 200, granted.text[:300]
    item = assigned_uri(source_id, "page-1")
    body = {"org": org, "namespace": HOME, "item": item, "principal": "vera"}

    def explained() -> dict[str, Any]:
        answer = _post(control_plane_url, admin, "knowledge.access.explain", body)
        assert answer.status_code == 200, answer.text[:300]
        return dict(answer.json())

    assert explained() == {"reads": True, "codes": ["namespace_grant"]}
    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    withheld = {"reads": False, "codes": ["namespace_grant", "copy_withheld"]}
    assert await within_cache_life(lambda: explained() == withheld)
    assert item not in _listed(control_plane_url, _reader(mint_test_token, org), org)


@pytest.mark.parametrize("leg", sorted(LEGS))
def test_every_leg_that_ranks_chunks_leaves_withheld_copies_out(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, leg: str
) -> None:
    """Fails when the vector leg, the lexical leg, the exact-key leg, the knowledge leg
    of `search.query` or the knowledge leg of `memory.stack` returns a copy of a source
    not verified within the withhold bound. Each returns the copy of a source verified
    an hour ago in the same namespace, so the leg ran and ranks a copy of that form."""
    org, stale, fresh = _stale_and_fresh(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-legs"
    )
    uris = LEGS[leg](control_plane_url, _reader(mint_test_token, org), org)
    assert any(uri.startswith(fresh) for uri in uris), uris
    assert not any(uri.startswith(stale) for uri in uris), uris


@pytest.mark.asyncio
@pytest.mark.parametrize("caller", ["reserved_namespace", "answer_token"])
async def test_auth_off_a_reserved_namespace_and_an_answer_token_that_does_not_mirror_are_withheld_too(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
    caller: str,
) -> None:
    """Fails when a withheld copy is served to a caller for whom no mirror plan is made:
    with authentication off, for a request that also names a reserved namespace, or
    for an answer token that does not mirror. The reserved-name case runs the legs and
    the list statement in the test process. The token's request goes to the server: on
    the integration parts and the Postgres job, which serve with auth off, it is the
    auth-off caller; on a server with auth on it is the answer token that does not
    mirror. Each serves the copy of a source verified an hour ago."""
    from server.auth.jwt import mint_token
    from server.knowledge.app import copy_freshness

    org, stale, fresh = _stale_and_fresh(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-callers"
    )
    if caller == "answer_token":
        answer = mint_token(
            "vera",
            org,
            [HOME],
            ["viewer"],
            ttl_seconds=600,
            is_service_account=False,
            session_id=str(uuid.uuid4()),
            consumer="loom-assistant",
            jti="assistant-answer-" + str(uuid.uuid4()),
            session_protection=False,
            answer_mirrors=False,
        )
        reads = {
            "search": _found(control_plane_url, answer, org),
            "list": _listed(control_plane_url, answer, org),
        }
    else:
        beside = "acl-" + "0" * 24
        copy_freshness.reset()
        try:
            reads = await _legs(ch_client, org, beside)
            reads["list"] = await _listed_here(org, beside)
        finally:
            copy_freshness.reset()
    for read, uris in reads.items():
        assert any(uri.startswith(fresh) for uri in uris), (read, uris)
        assert not any(uri.startswith(stale) for uri in uris), (read, uris)


def test_the_list_under_the_postgres_authority_leaves_them_out(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `knowledge.list` of a server of the Postgres authority lists a copy of
    a source not verified within the withhold bound, or leaves out the copy of a source
    verified an hour ago. The list statement is the ClickHouse one under both
    authorities; the Postgres authority then keeps the rows its heads serve."""
    health = httpx.get(f"{control_plane_url}/v1/health", timeout=30).json()
    if health.get("storage_authority") != "postgres":
        pytest.skip("the server under test is not of the Postgres authority")
    org, stale, fresh = _stale_and_fresh(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-postgres"
    )
    uris = _listed(control_plane_url, _reader(mint_test_token, org), org)
    assert any(uri.startswith(fresh) for uri in uris), uris
    assert not any(uri.startswith(stale) for uri in uris), uris


def test_the_statement_and_the_read_of_one_document_agree_on_every_address(ch_client: Any) -> None:
    """Fails when the WHERE term a statement takes and `Withheld.hides`, which a read of
    one document asks, disagree on an address: ClickHouse evaluates the term over the
    addresses the unit table lists."""
    from server.knowledge.app.copy_freshness import Withheld
    from server.knowledge.domain.assigned_source import assigned_uri

    one = "11111111-1111-4111-8111-111111111111"
    two = "22222222-2222-4222-8222-222222222222"
    rows = [
        ("docs", assigned_uri(one, "page")),
        ("docs", f"source-doc:{one}:a-members-own"),
        ("wiki", assigned_uri(one, "page")),
        ("docs", assigned_uri(two, "page")),
        ("down", assigned_uri(two, "page")),
        ("down", "source-doc:short"),
        ("down", "ledgers/ballast.md"),
        ("docs", "ledgers/ballast.md"),
        ("docs", f"notes/source-doc:{one}:page"),
        ("docs", f"source-doc:{one[:20]}"),
        ("docs", ""),
        ("wiki", f"source-doc:00002999{two[8:]}:page"),
    ]
    for held in (
        Withheld(frozenset({("docs", one)}), frozenset({"down"})),
        Withheld(pairs=frozenset({("docs", one), ("wiki", two)})),
        Withheld(unread=frozenset({"down", "wiki"})),
        # More pairs than one parameter carries: the term binds them in several.
        Withheld(
            pairs=frozenset({("docs", one)} | {("wiki", f"{n:08d}{two[8:]}") for n in range(3000)})
        ),
    ):
        params: dict[str, Any] = {"rows": rows}
        served = ch_client.query(
            "SELECT namespace, source_uri FROM (SELECT arrayJoin({rows:Array(Tuple(String, String))}) "
            f"AS row, row.1 AS namespace, row.2 AS source_uri) WHERE {held.sql(params)}",
            parameters=params,
        ).result_rows
        assert {tuple(row) for row in served} == {row for row in rows if not held.hides(*row)}


@pytest.mark.asyncio
async def test_stamps_that_cannot_be_read_withhold_every_assigned_copy(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request whose stamps cannot be read finds or lists a copy address, a
    fresh source's included, leaves out a document at an ordinary address, is not noted
    `copy_stamps_unread`, or keeps the failure so that the next request does not read
    again. The legs and the list statement run in the test process, where the registry
    read fails."""
    from server.knowledge.app import copy_freshness
    from server.knowledge.domain.assigned_source import assigned_uri
    from server.observability import degradations

    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-unread"
    )
    source_id = _imported(control_plane_url, worker, org, {"notes"})["notes"]
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    own = {"source_uri": "ledgers/kiln.md", "content": "My own kiln firing log: shelves at dusk."}
    added = _post(
        control_plane_url, writer, "knowledge.add", {"org": org, "namespace": HOME, **own}
    )
    assert added.status_code == 200, added.text[:300]
    _keyed(ch_client, org)
    reads = ("vector", "lexical", "keys", "list")

    async def read() -> dict[str, set[str]]:
        return {**await _legs(ch_client, org), "list": await _listed_here(org)}

    async def refused(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("registry down")

    own_only = {"ledgers/kiln.md"}
    copy_freshness.reset()
    degradations.begin()
    with monkeypatch.context() as patched:
        patched.setattr(copy_freshness.store, "assigned_in", refused)
        assert await read() == dict.fromkeys(reads, own_only)
        assert degradations.current() == ["knowledge: copy_stamps_unread"]
    # The failure was not kept: the next request reads the stamps and serves the copy.
    degradations.begin()
    served = own_only | {assigned_uri(source_id, "page-1")}
    assert await read() == dict.fromkeys(reads, served)
    assert degradations.current() == []
    copy_freshness.reset()


@pytest.mark.asyncio
async def test_the_smaller_of_the_two_bounds_applies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a withhold bound set above the copy age bound withholds a copy that
    is inside the copy age bound: the copy age bound is then the one that applies."""
    name = "knowledge_source_worker_copy_withhold_seconds"
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    org, worker = _assigned(
        control_plane_url, mint_test_token, ch_client, worker_source_org, "withhold-smaller"
    )
    reader = _reader(mint_test_token, org)
    _imported(control_plane_url, worker, org, {"notes"})
    above = int(_bound().total_seconds()) * 2
    async with httpx.AsyncClient(base_url=control_plane_url, headers=headers, timeout=30) as admin:
        try:
            made = await admin.post("/v1/admin/settings.set", json={"name": name, "value": above})
            assert made.status_code == 200, made.text[:300]
            await overrides_adopted()
            _left(ch_client, org, "notes", "ok", TWO_DAYS)
            # The stamp the server reads now, or the newer one it kept: both are served.
            assert len(_found(control_plane_url, reader, org)) == 1
        finally:
            cleared = await admin.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert cleared.status_code == 200, cleared.text[:300]
            await overrides_adopted()
    # Under the default bound again the same copy is withheld, with no new stamp.
    assert await within_cache_life(lambda: not _found(control_plane_url, reader, org))


# ---- every read of one document, and the reads of many that hold a statement ----

ABSENT = "source-doc:00000000-0000-4000-8000-000000000000:" + "0" * 64
QUOTE = "Stack the shelves before dusk."


def _op(base: str, token: str, op: str, org: str, **body: Any) -> tuple[int, Any]:
    answer = _post(base, token, op, {"org": org, "namespace": HOME, **body})
    return answer.status_code, answer.json()


def _download(base: str, token: str, org: str, uri: str) -> tuple[int, Any]:
    answer = httpx.get(
        f"{base}/v1/knowledge.download",
        params={"org": org, "namespace": HOME, "source_uri": uri},
        headers={"Authorization": f"Bearer {token}"},
        timeout=30,
    )
    return answer.status_code, answer.json() if answer.status_code != 200 else answer.text


def _cited(base: str, token: str, org: str, uri: str, revision: int) -> tuple[int, Any]:
    ref = {"kind": "document", "key": uri, "version": revision}
    code, out = _op(
        base, token, "knowledge.citations.check", org, citations=[{"ref": ref, "quote": QUOTE}]
    )
    return code, out["citations"] if code == 200 else out


def _point_reads(base: str, token: str, org: str, uri: str, revision: int) -> dict[str, Any]:
    """Each read of one document at `uri`: its status and its answer."""
    at = {"source_uri": uri}
    section = {"section_path": ["Page page-1"], "include_children": True}
    return {
        "get": _op(base, token, "knowledge.get", org, **at),
        "outline": _op(base, token, "knowledge.outline", org, **at),
        "section": _op(base, token, "knowledge.outline", org, **at, **section),
        "download": _download(base, token, org, uri),
        "citation": _cited(base, token, org, uri, revision),
        "dataset_get": _op(base, token, "knowledge.dataset_get", org, **at, sample_rows=0),
    }


def _as(answers: dict[str, Any], uri: str, other: str) -> dict[str, Any]:
    """`answers` with every mention of `uri` replaced by `other`: two answers that
    differ only in the address asked compare equal."""
    return dict(json.loads(json.dumps(answers).replace(uri, other)))


def _plain(answers: dict[str, Any]) -> dict[str, Any]:
    """`answers` as JSON holds them, for a comparison with `_as`."""
    return _as(answers, ABSENT, ABSENT)


def _revision(base: str, token: str, org: str, uri: str) -> int:
    code, got = _op(base, token, "knowledge.get", org, source_uri=uri)
    assert code == 200 and got["found"], got
    return int(got["revision"])


def _withheld_copy(
    base: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any, label: str
) -> tuple[str, str, str, str]:
    """An org whose home holds one copy of the source `notes`, served: the org, the
    worker subject's token, the copy's address and the source's id."""
    from server.knowledge.domain.assigned_source import assigned_uri

    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, label)
    source_id = _imported(base, worker, org, {"notes"})["notes"]
    return org, worker, assigned_uri(source_id, "page-1"), source_id


async def _withhold(ch_client: Any, base: str, reader: str, org: str, uri: str) -> None:
    """Leave the source `notes` two days unverified and wait until every process of the
    server withholds its copies. A process that read the namespace's stamps before this
    call serves from them for `STAMP_CACHE_SECONDS`, and an answer does not name the
    process that gave it: one withheld answer shows that one process read the stamps
    again, not that each did. So the wait lasts the life of a kept stamp, after which
    no process holds one it read before the source was left."""
    from server.knowledge.app.copy_freshness import STAMP_CACHE_SECONDS

    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    left_at = time.monotonic()

    def withheld() -> bool:
        return not _op(base, reader, "knowledge.get", org, source_uri=uri)[1]["found"]

    assert await within_cache_life(withheld)
    await asyncio.sleep(max(0.0, STAMP_CACHE_SECONDS + 1 - (time.monotonic() - left_at)))
    assert withheld()


@pytest.mark.asyncio
async def test_a_withheld_copy_is_missing_from_get_outline_chunk_read_and_download(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `knowledge.get`, `knowledge.outline`, its read of one section or
    `GET /v1/knowledge.download` answers a withheld copy with a status or a field that
    differs from its answer for an address that never held a document, or when the
    copy was not served by each of them before its source passed the bound."""
    base = control_plane_url
    org, _worker, uri, _source = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-point"
    )
    reader = _reader(mint_test_token, org)
    revision = _revision(base, reader, org, uri)
    absent = _point_reads(base, reader, org, ABSENT, revision)
    served = _point_reads(base, reader, org, uri, revision)
    assert served["get"][1]["found"] and QUOTE in served["get"][1]["content"]
    assert served["outline"][1]["found"] and served["outline"][1]["chunk_count"] >= 1
    assert served["download"][0] == 200 and QUOTE in served["download"][1]
    assert absent["download"][0] == 404 and absent["download"][1]["detail"]["code"] == "NOT_FOUND"

    await _withhold(ch_client, base, reader, org, uri)
    withheld = _point_reads(base, reader, org, uri, revision)
    for read in ("get", "outline", "section", "download"):
        assert _as({read: withheld[read]}, uri, ABSENT) == _plain({read: absent[read]}), read


@pytest.mark.asyncio
async def test_a_citation_check_of_a_withheld_copy_answers_missing(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a quote that is in a withheld copy's text is answered `found`, or
    anything but the `missing` of an address that holds nothing."""
    base = control_plane_url
    org, _worker, uri, _source = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-cited"
    )
    reader = _reader(mint_test_token, org)
    revision = _revision(base, reader, org, uri)
    code, (answer,) = _cited(base, reader, org, uri, revision)
    assert (code, answer["verdict"]) == (200, "found")
    absent = _cited(base, reader, org, ABSENT, revision)
    assert absent[1] == [{**absent[1][0], "verdict": "unchecked", "reason": "missing"}]

    await _withhold(ch_client, base, reader, org, uri)
    assert _cited(base, reader, org, uri, revision) == absent


def _dataset_of(ch_client: Any, org: str, uri: str) -> str:
    """Give the document at `uri` one published dataset with no column and no row, as
    the store's row builder writes a catalog row: its id."""
    from server.knowledge.store import datasets as datasets_repo

    ((version, revision),) = ch_client.query(
        "SELECT version, revision FROM loom.documents FINAL WHERE org = {org:String}"
        " AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": org, "ns": HOME, "uri": uri},
    ).result_rows
    row = datasets_repo.dataset_row(
        org=org,
        namespace=HOME,
        source_uri=uri,
        dataset_id="kiln-log",
        doc_version=int(version),
        snapshot_id=int(version),
        revision=int(revision),
        table_id="t1",
        position=0,
        name="kiln log",
        sheet="",
        row_start=1,
        row_end=1,
        schema="[]",
        schema_state="inferred",
        clarifications="[]",
        row_count=0,
        rejected_rows=0,
        rejected="[]",
        complete=True,
        artifact_sha256="",
        agent="-",
        user_id="-",
        session_id="-",
        actor="user:wes",
        source_class="imported",
    )
    ch_client.insert("loom.datasets", [list(row.values())], column_names=list(row))
    return str(row["dataset_id"])


@pytest.mark.asyncio
async def test_dataset_get_query_and_dedup_list_leave_it_out(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `knowledge.dataset_get` or `knowledge.query` reads the dataset a
    withheld copy carries, or `knowledge.dedup_list` puts two withheld copies of one
    text in a cluster or a count. Each served them before the source passed the bound."""
    from server.knowledge.domain.assigned_source import assigned_uri

    base = control_plane_url
    org, _worker, uri, source_id = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-many"
    )
    twin = assigned_uri(source_id, "a-members-twin")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    code, got = _op(base, writer, "knowledge.get", org, source_uri=uri)
    assert code == 200 and got["found"]
    same = {"source_uri": twin, "title": got["title"], "content": got["content"]}
    assert _op(base, writer, "knowledge.add", org, **same)[0] == 200
    dataset = {"alias": "k", "source_uri": uri, "dataset_id": _dataset_of(ch_client, org, uri)}
    reader, host = _reader(mint_test_token, org), _host(mint_test_token, org)

    def reads(source_uri: str) -> dict[str, Any]:
        plan = {"datasets": [{**dataset, "source_uri": source_uri}]}
        count = {"aggregates": [{"fn": "count", "name": "n"}]}
        return {
            "dataset_get": _op(
                base, reader, "knowledge.dataset_get", org, source_uri=source_uri, sample_rows=0
            ),
            "query": _op(base, reader, "knowledge.query", org, **plan, **count),
        }

    def clustered() -> set[str]:
        code, out = _op(base, host, "knowledge.dedup_list", org, include_chunk_clusters=True)
        assert code == 200, out
        return {doc["source_uri"] for c in out["doc_clusters"] for doc in c["docs"]} | {
            sample["source_uri"] for c in out["chunk_clusters"] for sample in c["samples"]
        }

    served, absent = reads(uri), reads(ABSENT)
    assert served["dataset_get"][1]["found"] and len(served["dataset_get"][1]["datasets"]) == 1
    assert served["query"][0] == 200 and served["query"][1]["rows"] == [[0]], served["query"]
    assert absent["query"][0] == 404 and not absent["dataset_get"][1]["found"]
    assert clustered() == {uri, twin}

    await _withhold(ch_client, base, reader, org, uri)
    assert _as(reads(uri), uri, ABSENT) == _plain(absent)
    assert clustered() == set()


@pytest.mark.asyncio
async def test_the_inspection_names_no_withheld_copy_and_reads_counts_its_address_as_an_absent_one(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `knowledge.inspect` names a withheld copy among its listed documents
    or its samples, when the inspection's totals stop counting the copy, which is still
    stored, or when `knowledge.reads` reports the `knowledge.get` calls at the withheld
    address otherwise than it reports those at an address that never held a document:
    it counts the calls of the event log, whatever the address holds."""
    from tests.integration._eventually import eventually

    base = control_plane_url
    org, _worker, uri, _source = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-named"
    )
    reader = _reader(mint_test_token, org)

    async def opened() -> bool:
        assert _op(base, reader, "knowledge.get", org, source_uri=uri)[1]["found"]
        code, out = _op(base, reader, "knowledge.reads", org, days=1)
        assert code == 200, out
        return uri in {row["source_uri"] for row in out["reads"]}

    assert await eventually(opened)
    code, before = _op(base, reader, "knowledge.inspect", org, sample_limit=10)
    assert code == 200 and uri in {doc["source_uri"] for doc in before["listed"]}, before

    await _withhold(ch_client, base, reader, org, uri)

    async def counted() -> bool:
        # One call at each address; a call that finds nothing is counted too.
        for address in (uri, ABSENT):
            assert not _op(base, reader, "knowledge.get", org, source_uri=address)[1]["found"]
        code, out = _op(base, reader, "knowledge.reads", org, days=1, source_uris=[uri, ABSENT])
        assert code == 200, out
        return {row["source_uri"] for row in out["reads"]} == {uri, ABSENT}

    assert await eventually(counted)
    code, after = _op(base, reader, "knowledge.inspect", org, sample_limit=10)
    assert code == 200 and uri not in json.dumps(after), after
    assert after["documents"] == before["documents"] and after["documents"]["live"] == 1
    assert after["chunks"] == before["chunks"]


def _packed(base: str, token: str, org: str) -> str:
    """The context pack an agent is handed for the kiln question, document chunks
    included: the op's whole answer as text."""
    code, answer = _op(
        base,
        token,
        "context.pack",
        org,
        query=QUERY,
        agent="reader",
        include_knowledge=True,
        include_chunks=True,
    )
    assert code == 200, answer
    return json.dumps(answer)


async def _asked(base: str, mint_test_token: Any, org: str) -> list[str]:
    """What `memory.ask` hands the suite's fake model for the kiln question, asked in
    this process of a home that holds one memory: the user prompt of each call."""
    from unittest.mock import patch

    from server.knowledge.app import copy_freshness
    from server.llm.fake import FakeLLMClient
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.app.ask.handler import handle_memory_ask

    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    fact = {"agent": "reader", "memory_key": "kiln/shelves", "value": "The kiln cools overnight."}
    code, stored = _op(base, writer, "memory.set", org, **fact)
    assert code == 200, stored
    handed: list[str] = []
    complete = FakeLLMClient.complete

    async def recorded(client: Any, system: str, user: str, **more: Any) -> Any:
        handed.append(user)
        return await complete(client, system, user, **more)

    ask = MemoryAskInput(
        org=org,
        namespace=HOME,
        agent="reader",
        query=QUERY,
        namespace_scope="this",
        reinforce=False,
        precedents=False,
        llm_cache=False,
    )
    copy_freshness.reset()
    try:
        with patch.object(FakeLLMClient, "complete", recorded):
            answer = await handle_memory_ask(ask)
    finally:
        copy_freshness.reset()
    assert answer.source == "synthesized" and handed, answer
    return handed


@pytest.mark.asyncio
async def test_synthesis_the_context_pack_the_stack_ask_and_the_documentation_leg_leave_it_out(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when a withheld copy reaches the passages of `knowledge.synthesize` over
    named documents, `context.pack`, `memory.stack`, `memory.ask` or the documentation
    leg of a code scope. Each is given the copy of a source verified an hour ago in the
    same namespace, so the reader ran and reads a copy of that form."""
    from server.knowledge.api.models_knowledge import KnowledgeSearchInput
    from server.knowledge.app import copy_freshness, repo_docs
    from server.knowledge.domain.assigned_source import assigned_uri

    base = control_plane_url
    org, stale, fresh = _stale_and_fresh(
        base, mint_test_token, ch_client, worker_source_org, "withhold-passages"
    )
    reader = _reader(mint_test_token, org)
    # Synthesis over named documents: the passes read the fresh copy's chunks alone.
    named = [assigned_uri(prefix.split(":")[1], "page-1") for prefix in (stale, fresh)]
    code, one = _op(base, reader, "knowledge.synthesize", org, task=QUERY, source_uris=named[1:])
    assert code == 200 and one["documents"] == 1 and one["chunks_read"] >= 1, one
    code, both = _op(base, reader, "knowledge.synthesize", org, task=QUERY, source_uris=named)
    assert code == 200, both
    assert (both["documents"], both["chunks_read"]) == (1, one["chunks_read"]), both
    code, none = _op(base, reader, "knowledge.synthesize", org, task=QUERY, source_uris=named[:1])
    assert code == 200 and (none["documents"], none["chunks_read"]) == (0, 0), none

    packed = _packed(base, reader, org)
    assert fresh in packed and stale not in packed, packed[:600]
    assert _stack(base, reader, org) and not any(
        uri.startswith(stale) for uri in _stack(base, reader, org)
    )

    # The ask, run here so that the passages its model is handed can be read.
    passages = "\n".join(await _asked(base, mint_test_token, org))
    assert f"[knowledge:{fresh}" in passages and stale not in passages, passages[:600]

    # The documentation leg of a code scope, run here over the home as its repository
    # namespace: an ordinary search of that namespace merged into the caller's.
    copy_freshness.reset()
    try:
        docs = await repo_docs.knowledge_with_repo_docs(
            KnowledgeSearchInput(org=org, namespace="annex", query=QUERY, top_k=20),
            repo_namespace=HOME,
        )
    finally:
        copy_freshness.reset()
    uris = {hit.source_uri for hit in docs.results}
    assert any(uri.startswith(fresh) for uri in uris), uris
    assert not any(uri.startswith(stale) for uri in uris), uris


@pytest.mark.asyncio
async def test_the_workers_own_stored_page_and_its_turn_still_see_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the worker subject's page of stored copies leaves out a withheld copy,
    or its upload of the unchanged document is stored again: a worker that verifies
    again would upload and embed every copy."""
    from tests.integration.test_source_worker_turn_ch import _upload

    base = control_plane_url
    org, worker, uri, source_id = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-worker"
    )
    reader = _reader(mint_test_token, org)
    await _withhold(ch_client, base, reader, org, uri)
    before = _stored(ch_client, org, f"source-doc:{source_id}:")

    turn = _claimed(base, worker, org)
    mine = {"org": org, "namespace": HOME, "name": "notes", "claim": turn["claim"]}
    page = _post(base, worker, "knowledge.source.worker.stored", mine)
    assert page.status_code == 200, page.text[:300]
    assert [item["document_id"] for item in page.json()["items"]] == ["page-1"]
    text = "Kiln firing log of notes. " + "Stack the shelves before dusk. " * 6
    put = _post(base, worker, "knowledge.source.worker.put", {**mine, **_upload("page-1", text)})
    assert put.status_code == 200, put.text[:300]
    assert put.json() == {"status": "unchanged", "source_uri": uri}
    done = _post(
        base,
        worker,
        "knowledge.source.worker.commit",
        {**mine, "seq": 1, "done": True, "listing": "complete"},
    )
    assert done.status_code == 200 and done.json()["retired"] == 0, done.text[:300]
    assert _stored(ch_client, org, f"source-doc:{source_id}:") == before


@pytest.mark.asyncio
async def test_a_write_at_a_withheld_address_sees_the_stored_head(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a member's write of the same text at a withheld address is answered
    otherwise than the same write at a served address, or leaves two live documents
    there: a write that did not see the stored head would not retire it and its
    chunks."""
    from server.knowledge.domain.assigned_source import assigned_uri

    base = control_plane_url
    org, _worker, uri, source_id = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-write"
    )
    own = assigned_uri(source_id, "a-members-own")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    body = {"source_uri": own, "content": "My own kiln firing log: shelves at dusk."}
    first = _op(base, writer, "knowledge.upsert", org, **body)
    assert first[0] == 200, first
    served = _op(base, writer, "knowledge.upsert", org, **body)
    assert served[1]["chunks_superseded"] == 1, served
    # The newest version the address's chunks were written as.
    newest = _stored(ch_client, org, own)[2]
    reader = _reader(mint_test_token, org)

    await _withhold(ch_client, base, reader, org, uri)
    assert not _op(base, reader, "knowledge.get", org, source_uri=own)[1]["found"]
    again = _op(base, writer, "knowledge.upsert", org, **body)
    # A fresh id and the next revision a write; every other field as over the served head.
    assert again[0] == 200 and again[1].pop("doc_id") != served[1].pop("doc_id")
    assert again[1].pop("revision") == served[1].pop("revision") + 1
    assert again == served
    after = _stored(ch_client, org, own)
    assert after[0] == 1 and after[2] > newest, (after, newest)


@pytest.mark.asyncio
async def test_erasing_the_namespace_removes_withheld_copies(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when an erasure of the namespace leaves a withheld copy's document or one
    of its chunks live: the saga retires them as it retires any other document's."""
    base = control_plane_url
    org, _worker, uri, source_id = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-erased"
    )
    prefix = f"source-doc:{source_id}:"
    reader = _reader(mint_test_token, org)
    await _withhold(ch_client, base, reader, org, uri)
    code, before = _op(base, reader, "knowledge.inspect", org, sample_limit=0)
    assert code == 200 and before["documents"]["live"] == 1, before["documents"]
    assert before["chunks"]["live"] >= 1, before["chunks"]
    admin = mint_test_token(org=org, namespaces=["*"], roles=["admin"], subject="olga")
    asked = {
        "org": org,
        "scope_type": "namespace",
        "scope_value": HOME,
        "requester": "ops@example.com",
    }
    async with httpx.AsyncClient(base_url=base, timeout=180) as client:
        erased = await client.post(
            "/v1/erasure.request", json=asked, headers={"Authorization": f"Bearer {admin}"}
        )
    assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text[:400]

    steps = {step["step"]: step["rows_affected"] for step in erased.json()["steps"]}
    assert steps["documents.tombstone"] == 1 and steps["chunks.supersede"] >= 1, steps
    # The inspection's totals count stored rows whatever is withheld: before the
    # erasure they counted the copy and its chunks, and now nothing is live.
    assert _stored(ch_client, org, prefix)[0] == 0
    code, after = _op(base, reader, "knowledge.inspect", org, sample_limit=0)
    assert code == 200 and after["documents"]["live"] == 0, after["documents"]
    assert after["chunks"]["live"] == 0, after["chunks"]


@pytest.mark.asyncio
async def test_the_point_reads_follow_the_address_rule(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a document a member stored under a withheld source's address prefix
    is served by a read of one document while the source is withheld, or is not served
    by each of them again once the worker verifies."""
    from server.knowledge.domain.assigned_source import assigned_uri

    base = control_plane_url
    org, worker, uri, source_id = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-rule"
    )
    own = assigned_uri(source_id, "a-members-own")
    writer = mint_test_token(org=org, namespaces=[HOME], roles=["writer"], subject="wes")
    text = "# Page page-1\n\nMy own kiln firing log. Stack the shelves before dusk. Then rest."
    assert _op(base, writer, "knowledge.add", org, source_uri=own, content=text)[0] == 200
    reader = _reader(mint_test_token, org)
    revision = _revision(base, reader, org, own)
    served = _point_reads(base, reader, org, own, revision)
    absent = _point_reads(base, reader, org, ABSENT, revision)
    assert served["get"][1]["found"] and served["citation"][1][0]["verdict"] == "found"

    await _withhold(ch_client, base, reader, org, uri)
    assert _as(_point_reads(base, reader, org, own, revision), own, ABSENT) == _plain(absent)

    _verified_again(base, worker, org)

    def served_again() -> bool:
        return _point_reads(base, reader, org, own, revision) == served

    assert await within_cache_life(served_again)


@pytest.mark.asyncio
async def test_verified_again_every_reader_serves_it(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a read of one document does not answer a copy as it did before its
    source was withheld, once a turn of the worker ended without an error, or when
    serving it again moved a chunk row."""
    base = control_plane_url
    org, worker, uri, source_id = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-again"
    )
    reader = _reader(mint_test_token, org)
    revision = _revision(base, reader, org, uri)
    served = _point_reads(base, reader, org, uri, revision)
    assert served["get"][1]["found"] and served["citation"][1][0]["verdict"] == "found"
    before = _stored(ch_client, org, f"source-doc:{source_id}:")

    await _withhold(ch_client, base, reader, org, uri)
    assert not _point_reads(base, reader, org, uri, revision)["outline"][1]["found"]
    assert _verified_again(base, worker, org)["status"] == "ok"

    def served_again() -> bool:
        return _point_reads(base, reader, org, uri, revision) == served

    assert await within_cache_life(served_again)
    assert _stored(ch_client, org, f"source-doc:{source_id}:") == before


def _reported(base: str, admin: str, org: str, report_id: str) -> tuple[tuple[str, str], str]:
    """What `namespace.worklist` names as the target of the open report `report_id`, and
    the whole response as text."""
    code, out = _op(base, admin, "namespace.worklist", org, kinds=["report"])
    assert code == 200, out
    (entry,) = [e for e in out["entries"] if e["ref"] == report_id]
    return (entry["target_kind"], entry["target_key"]), json.dumps(out)


@pytest.mark.asyncio
async def test_the_worklist_names_no_address_of_a_withheld_copy_with_an_open_report(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when `namespace.worklist` names a withheld copy's address anywhere in its
    answer while a report about the copy is open, when the report leaves the list with
    the address, when the address was not named before the source passed the bound, or
    when it is not named again once a turn of the worker ended without an error."""
    base = control_plane_url
    org, worker, uri, _source = _withheld_copy(
        base, mint_test_token, ch_client, worker_source_org, "withhold-worklist"
    )
    reader = _reader(mint_test_token, org)
    admin = mint_test_token(org=org, namespaces=[HOME], roles=["admin"], subject="ada")
    code, got = _op(base, admin, "knowledge.get", org, source_uri=uri)
    assert code == 200 and got["found"], got
    code, filed = _op(
        base,
        admin,
        "knowledge.reports.submit",
        org,
        kind="incorrect",
        target_kind="document",
        target_key=uri,
        target_version=got["revision"],
        target_doc_id=got["doc_id"],
        problem="The shelves are stacked at dawn.",
    )
    assert code == 200, filed
    report_id = filed["report_id"]
    assert _reported(base, admin, org, report_id)[0] == ("document", uri)

    await _withhold(ch_client, base, reader, org, uri)
    target, answer = _reported(base, admin, org, report_id)
    assert target == ("document", "") and uri not in answer

    assert _verified_again(base, worker, org)["status"] == "ok"

    def named_again() -> bool:
        return _reported(base, admin, org, report_id)[0] == ("document", uri)

    assert await within_cache_life(named_again)


STAMP_NAMESPACES = 20
# The `knowledge.get` calls of each namespace's copy: many within one life of a process's
# kept stamps, so a build that reads a stamp for each call is told from one that keeps it.
STAMP_GETS = 20
# The calls in flight at once.
STAMP_IN_FLIGHT = 8
# How often one call is asked of a process that refuses it for its load or its rate
# before the case fails.
STAMP_ASKS = 8


def _stamp_source(org: str, namespace: str) -> Any:
    """The registry row of a source assigned in `namespace`, as the assign op writes it."""
    from server.knowledge.domain import assigned_source
    from server.knowledge.domain.sources import NAMESPACE_ACCESS

    return assigned_source.encode_assigned_source(
        org=org,
        namespace=namespace,
        name="notes",
        source_id=str(uuid.uuid4()),
        worker_subject="sa:stamp-worker",
        registrant="sa:stamp-host",
        access=NAMESPACE_ACCESS,
        config=assigned_source.AssignedSourceConfig(
            version=1,
            reader="pages",
            ref="notes-1",
            generation=1,
            profile_digest="0" * 64,
            selection="selected",
            changed_since=False,
            max_documents=assigned_source.DEFAULT_MAX_DOCUMENTS,
            paused=False,
        ),
        items=(assigned_source.AssignedItem(id="page-1"),),
    )


async def _each(calls: list[Any], at_once: int = STAMP_IN_FLIGHT) -> list[Any]:
    """The answers of `calls`, awaited `at_once` at a time."""
    gate = asyncio.Semaphore(at_once)

    async def one(call: Any) -> Any:
        async with gate:
            return await call()

    return list(await asyncio.gather(*(one(call) for call in calls)))


async def _stamp_run(
    control_plane_url: str, mint_test_token: Any, worker_source_org: Any, ch: Any
) -> tuple[list[dict[str, Any]], float, list[str], str]:
    """Concurrent `knowledge.get` calls of the copies of 20 namespaces, half of their
    sources two days unverified, with gets of addresses that are no copy address in one
    more namespace that holds a withheld source. Fails when a withheld copy is answered
    or a served one is not. Returns the stamp statements `system.query_log` holds of the
    run, counted by the org their text names and the process that sent them, so another
    test's reads count for nothing; how long the run took; the 20 namespaces; and the
    one more."""
    from functools import partial

    from server.knowledge.domain.assigned_source import assigned_uri
    from server.knowledge.store import sources as sources_store
    from tests.integration._resources import unique_org

    org, plain = (worker_source_org(unique_org(label)) for label in ("stamps", "plain"))
    names = [f"stamp-ns-{n:02d}" for n in range(STAMP_NAMESPACES)]
    sources = {name: _stamp_source(org, name) for name in names}
    # One more org, whose one namespace holds a withheld source and is asked only for
    # addresses of another form.
    aside = _stamp_source(plain, "stamp-ns-plain")
    old = (datetime.now(UTC) - TWO_DAYS).replace(microsecond=0).isoformat()
    new = (datetime.now(UTC) - timedelta(hours=1)).replace(microsecond=0).isoformat()

    def state(source: Any, verified: str) -> Any:
        detail = {"status": "ok", "verified_at": verified, "turn_ended_at": verified}
        return partial(
            sources_store.write_state,
            source.org,
            source.namespace,
            source.name,
            source_id=source.source_id,
            state_value="",
            detail=detail,
        )

    # Every second namespace's source is two days unverified. The rows go in before a
    # process reads a namespace, which would keep that it holds no assigned source.
    withheld = set(names[::2])
    await _each(
        [state(sources[name], old if name in withheld else new) for name in names]
        + [state(aside, old)]
    )
    await _each(
        [partial(sources_store.insert_assigned_source, s) for s in (*sources.values(), aside)]
    )
    uris = {name: assigned_uri(sources[name].source_id, "page-1") for name in names}
    tokens = {
        o: mint_test_token(org=o, namespaces=["*"], roles=["writer"], subject="wes")
        for o in (org, plain)
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as client:

        async def call(source: Any, op: str, **body: Any) -> Any:
            """The op's answer in the source's namespace. A process refuses a call for
            its load with a 503 and for its rate with a 429, and says when to ask again:
            the case judges what is answered, not how much a process takes."""
            for _ in range(STAMP_ASKS):
                answer = await client.post(
                    f"/v1/{op}",
                    json={"org": source.org, "namespace": source.namespace, **body},
                    headers={"Authorization": f"Bearer {tokens[source.org]}"},
                )
                if answer.status_code not in (429, 503):
                    break
                await asyncio.sleep(float(answer.json()["detail"].get("retry_after_s") or 1))
            assert answer.status_code == 200, answer.text[:300]
            return answer.json()

        text = "Kiln firing log. " + "Stack the shelves before dusk. " * 6
        await _each(
            [
                partial(call, sources[name], "knowledge.add", source_uri=uris[name], content=text)
                for name in names
            ]
        )
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        began_at = (await ch.query_one("SELECT toString(now64(6)) AS at"))["at"]
        began = time.monotonic()

        async def get(n: int) -> tuple[str, bool]:
            name = names[n % STAMP_NAMESPACES]
            got = await call(sources[name], "knowledge.get", source_uri=uris[name])
            if n % STAMP_GETS == 0:
                await call(aside, "knowledge.get", source_uri=f"notes/{n}.md")
            return name, bool(got["found"])

        # Round after round over the namespaces, so the calls of one are spread over the run.
        answers = await _each([partial(get, n) for n in range(STAMP_NAMESPACES * STAMP_GETS)])
        took = time.monotonic() - began

    served = {name for name, found in answers if found}
    refused = {name for name, found in answers if not found}
    assert served == set(names) - withheld and refused == withheld, (served, refused)

    await ch.execute("SYSTEM FLUSH LOGS query_log")
    logged = await ch.query_all(
        "SELECT http_user_agent AS process, tables[1] AS read, "
        "position(query, 'startsWith(state_key') > 0 AS switches, "
        "extract(query, '(stamp-ns-[0-9a-z]+)') AS namespace, count() AS statements "
        "FROM system.query_log WHERE type = 'QueryFinish' AND event_date >= yesterday() "
        "AND event_time_microseconds >= toDateTime64({began:String}, 6) "
        "AND startsWith(log_comment, 'knowledge.copy_stamps') "
        "AND multiSearchAny(query, {orgs:Array(String)}) "
        "GROUP BY process, read, switches, namespace",
        params={"orgs": [org, plain], "began": began_at},
    )
    return logged, took, names, aside.namespace


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.skipif(pg.enabled(), reason="the ClickHouse authority's stamp reads; Postgres's below")
async def test_gets_of_copy_addresses_read_a_namespaces_stamps_once_in_a_cache_life(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when the calls of `_stamp_run` answer wrongly; when a process of the server
    reads a namespace's stamps more often than its cache allows, one registry statement,
    one state statement and one statement of the switches still retiring copies in each
    30 seconds, however many calls name the namespace; or when a get of an address that
    is no copy address reads a stamp at all."""
    from server.knowledge.app.copy_freshness import STAMP_CACHE_SECONDS

    logged, took, names, aside = await _stamp_run(
        control_plane_url, mint_test_token, worker_source_org, connected
    )
    read = {str(row["namespace"]) for row in logged}
    assert aside not in read, "a stamp was read for an address that is no copy address"
    # Every namespace's stamps were read in the run, by the three statements of the read.
    assert read == set(names), sorted(read ^ set(names))[:5]
    assert {(str(row["read"]), bool(row["switches"])) for row in logged} == {
        ("loom.knowledge_sources", False),
        ("loom.code_index_state", False),
        ("loom.code_index_state", True),
    }
    # One read when the run begins, and one more each time the kept stamps run out.
    allowed = int(took // STAMP_CACHE_SECONDS) + 1
    over = [row for row in logged if int(row["statements"]) > allowed]
    assert not over, (allowed, took, over[:5])


@pytest.mark.slow
@pytest.mark.asyncio
@pytest.mark.skipif(not pg.enabled(), reason="the Postgres authority's stamp reads")
async def test_under_postgres_gets_of_copy_addresses_read_no_stamp_from_clickhouse(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when the calls of `_stamp_run` answer wrongly, or when a stamp statement
    reaches ClickHouse: under the Postgres authority the registry and the states are both
    Postgres rows. The ClickHouse case above counts the reads against the cache."""
    logged, *_ = await _stamp_run(control_plane_url, mint_test_token, worker_source_org, connected)
    assert not logged, logged[:5]


# ---- what the source list and the inspection say of a withheld source ----

COPY_FIELDS = ("copies_withheld", "copies_withheld_at", "copies_delete_at")


def _copies(
    ch_client: Any, org: str, source_id: str, copies: int, *, actor: str = "", first: int = 0
) -> None:
    """`copies` live documents at the source's addresses in the org's home, written by
    the sync worker's actor, or by `actor`."""
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR

    ch_client.insert(
        "loom.documents",
        [
            [
                org,
                HOME,
                f"source-doc:{source_id}:{n:064x}",
                "Kiln firing log.",
                actor or SYNC_WORKER_ACTOR,
            ]
            for n in range(first, first + copies)
        ],
        column_names=["org", "namespace", "source_uri", "content", "actor"],
    )


def _sources(base: str, token: str, org: str) -> tuple[dict[str, dict[str, Any]], dict[str, int]]:
    """The sync block of each source of the org's home by name, with the id its copy
    addresses name under `source_id`, and the list's counts."""
    listed = _source_list(base, token, org)
    shown = {
        s["name"]: {**s["sync"], "source_id": s["uri_prefix"].removeprefix("source-doc:")[:-1]}
        for s in listed["sources"]
    }
    return shown, listed["copy_counts"]


def _at(sync: dict[str, Any], field: str) -> datetime:
    return datetime.fromisoformat(sync[field])


def _inspected(base: str, token: str, org: str, name: str = "notes") -> dict[str, Any]:
    body = {"org": org, "namespace": HOME, "name": name}
    answer = _post(base, token, "knowledge.source.inspect", body)
    assert answer.status_code == 200, answer.text[:300]
    return dict(answer.json()["sync"])


def test_the_list_shows_a_withheld_source_its_time_and_its_deletion_time(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source two days unverified that holds three copies does not answer
    `copies_withheld` 3, a withhold time in the past at its verified time plus the
    bound, a deletion time in the future at its verified time plus the copy age bound
    and `copy_counts.withheld_sources` 1; when a member's document at its addresses is
    in the number; or when `knowledge.source.inspect` answers other values."""
    from server.knowledge.app import copy_freshness

    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-shown")
    reader = _reader(mint_test_token, org)
    source_id = _imported(base, worker, org, {"notes"})["notes"]
    _copies(ch_client, org, source_id, 2)
    _copies(ch_client, org, source_id, 1, actor="vera", first=10)
    _left(ch_client, org, "notes", "ok", TWO_DAYS)

    shown, counts = _sources(base, reader, org)
    sync, now = shown["notes"], datetime.now(UTC)
    verified = _at(sync, "verified_at")
    assert sync["copies_withheld"] == 3
    assert _at(sync, "copies_withheld_at") == verified + timedelta(
        seconds=copy_freshness.bound_seconds()
    )
    assert _at(sync, "copies_delete_at") == verified + _bound()
    assert _at(sync, "copies_withheld_at") < now < _at(sync, "copies_delete_at")
    assert counts["withheld_sources"] == 1
    inspected = _inspected(base, reader, org)
    assert {f: inspected[f] for f in COPY_FIELDS} == {f: sync[f] for f in COPY_FIELDS}


def test_a_verified_source_shows_both_times_in_the_future_and_no_count(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source verified an hour ago carries a copy count or is counted as
    withheld, in the list or the inspection, or when one of its two times is not ahead."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-fresh")
    _left(ch_client, org, "notes", "ok", timedelta(hours=1))
    shown, counts = _sources(base, worker, org)
    _copies(ch_client, org, shown["notes"]["source_id"], 2)

    shown, counts = _sources(base, worker, org)
    now = datetime.now(UTC)
    for sync in (shown["notes"], _inspected(base, worker, org)):
        assert sync["copies_withheld"] is None
        assert now < _at(sync, "copies_withheld_at") < _at(sync, "copies_delete_at")
    assert counts["withheld_sources"] == 0


def test_a_source_past_its_deletion_time_shows_no_count_and_is_not_counted(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a source unverified for longer than the copy age bound, whose copies
    no pass has retired yet, still carries a copy count or counts as withheld: its
    deletion time has passed."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-gone")
    _left(ch_client, org, "notes", "ok", _bound() + timedelta(days=1))
    shown, _counts = _sources(base, worker, org)
    _copies(ch_client, org, shown["notes"]["source_id"], 2)

    shown, counts = _sources(base, worker, org)
    now = datetime.now(UTC)
    for sync in (shown["notes"], _inspected(base, worker, org)):
        assert sync["copies_withheld"] is None
        assert _at(sync, "copies_withheld_at") < _at(sync, "copies_delete_at") < now
    assert counts["withheld_sources"] == 0


def test_a_paused_source_is_judged_the_same_way(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a paused source two days unverified shows no times, no copy count or
    is not counted: pausing stops its turns, not the bound on its copies."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-paused")
    _assign(base, _host(mint_test_token, org), org, "parked", paused=True)
    _left(ch_client, org, "parked", "ok", TWO_DAYS)
    _left(ch_client, org, "notes", "ok", timedelta(hours=1))
    shown, _counts = _sources(base, worker, org)
    _copies(ch_client, org, shown["parked"]["source_id"], 2)

    shown, counts = _sources(base, worker, org)
    parked, now = shown["parked"], datetime.now(UTC)
    assert parked["next_due_at"] == "" and parked["copies_withheld"] == 2
    assert _at(parked, "copies_withheld_at") < now < _at(parked, "copies_delete_at")
    assert counts["withheld_sources"] == 1
    assert _inspected(base, worker, org, "parked")["copies_withheld"] == 2


def test_every_withheld_source_carries_its_own_count(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when the list gives a withheld source another source's copies, counts the
    copies of a served source, answers no 0 for a withheld source that holds no copy,
    or leaves that source out of `withheld_sources`."""
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-each")
    host = _host(mint_test_token, org)
    held = {"notes": 3, "bare": 0, "more": 1}
    for name in ("bare", "more", "fresh"):
        _assign(base, host, org, name)
    for name in held:
        _left(ch_client, org, name, "ok", TWO_DAYS)
    _left(ch_client, org, "fresh", "ok", timedelta(hours=1))
    shown, _counts = _sources(base, worker, org)
    for name, copies in {**held, "fresh": 4}.items():
        if copies:
            _copies(ch_client, org, shown[name]["source_id"], copies)

    shown, counts = _sources(base, worker, org)
    assert {name: sync["copies_withheld"] for name, sync in shown.items()} == {
        **held,
        "fresh": None,
    }
    assert counts["withheld_sources"] == 3


@pytest.mark.asyncio
async def test_a_bound_changed_live_moves_the_times_on_the_next_call(
    control_plane_url: str, mint_test_token: Any, ch_client: Any, worker_source_org: Any
) -> None:
    """Fails when a withhold bound lowered through the live settings does not move the
    withhold time of the next list to the verified time plus the new bound, or leaves a
    source that is now past it without a count."""
    name = "knowledge_source_worker_copy_withhold_seconds"
    key = os.environ.get("LOOM_API_KEY")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-live")
    _left(ch_client, org, "notes", "ok", timedelta(hours=2))
    shown, counts = _sources(base, worker, org)
    _copies(ch_client, org, shown["notes"]["source_id"], 1)
    before = shown["notes"]
    assert before["copies_withheld"] is None and counts["withheld_sources"] == 0

    async with httpx.AsyncClient(base_url=base, headers=headers, timeout=30) as admin:
        try:
            made = await admin.post("/v1/admin/settings.set", json={"name": name, "value": 3600})
            assert made.status_code == 200, made.text[:300]
            await overrides_adopted()
            shown, counts = _sources(base, worker, org)
        finally:
            cleared = await admin.post("/v1/admin/settings.set", json={"name": name, "clear": True})
            assert cleared.status_code == 200, cleared.text[:300]
            await overrides_adopted()
    after = shown["notes"]
    assert _at(after, "copies_withheld_at") == _at(after, "verified_at") + timedelta(hours=1)
    assert _at(after, "copies_withheld_at") < _at(before, "copies_withheld_at")
    assert after["copies_delete_at"] == before["copies_delete_at"]
    assert after["copies_withheld"] == 1 and counts["withheld_sources"] == 1


@pytest.mark.asyncio
async def test_a_reader_of_another_namespace_sees_none_of_the_fields(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when a reader of another namespace of the org is answered the list or the
    inspection of a namespace that holds a withheld source, or counts it in their own
    namespace's list; or when a worker source that is no assignment or a shared source
    beside the withheld one carries one of the three fields or is counted."""
    import dataclasses

    from server.knowledge.domain.sources import KnowledgeSource
    from server.knowledge.store import sources as store
    from tests.integration.test_assigned_source_ch import _row

    base = control_plane_url
    org, worker = _assigned(base, mint_test_token, ch_client, worker_source_org, "withheld-other")
    _left(ch_client, org, "notes", "ok", TWO_DAYS)
    shown, _counts = _sources(base, worker, org)
    _copies(ch_client, org, shown["notes"]["source_id"], 2)
    # An access this build does not write: a worker row it reads as no assignment.
    private = dataclasses.replace(_row(org, str(uuid.uuid4())), name="owned", access="team")
    assert private.worker_history is not None
    await store._insert(private, store._history_columns(private, private.worker_history), ch=None)
    await store.insert_source(
        KnowledgeSource(
            org=org, namespace=HOME, name="decks", kind="gdrive", source_id=str(uuid.uuid4())
        )
    )
    for name in ("owned", "decks"):
        _left(ch_client, org, name, "ok", TWO_DAYS)

    other = mint_test_token(org=org, namespaces=["other-team"], roles=["viewer"], subject="omar")
    elsewhere = _source_list(base, other, org, "other-team")
    assert elsewhere["sources"] == [] and elsewhere["copy_counts"]["withheld_sources"] == 0
    for op, more in (
        ("knowledge.source.list", {}),
        ("knowledge.source.inspect", {"name": "notes"}),
    ):
        refused = _post(base, other, op, {"org": org, "namespace": HOME, **more})
        assert refused.status_code in (403, 404), refused.text[:300]
        assert "copies_withheld" not in refused.text

    # The sentinel: the namespace's own reader is shown the withheld source, and it alone.
    shown, counts = _sources(base, _reader(mint_test_token, org), org)
    assert set(shown) == {"notes", "owned", "decks"}
    assert shown["notes"]["copies_withheld"] == 2 and counts["withheld_sources"] == 1
    for name in ("owned", "decks"):
        assert {f: shown[name][f] for f in COPY_FIELDS} == {
            "copies_withheld": None,
            "copies_withheld_at": "",
            "copies_delete_at": "",
        }, name


# The assigned sources of the list the stress case reads, and how often it reads it.
WITHHELD_SOURCES = 200
WITHHELD_LISTS = 3
# The copies of the one served source beside them: more than ten granules of the
# documents' sort key, which a count of the withheld sources has no reason to read.
SERVED_COPIES = 1000


@pytest.mark.asyncio
async def test_a_list_of_two_hundred_withheld_sources_runs_one_count_statement(
    control_plane_url: str,
    mint_test_token: Any,
    ch_client: Any,
    worker_source_org: Any,
    connected: Any,  # noqa: F811
) -> None:
    """Fails when the list of a namespace of 200 withheld sources reads their copies
    with more than one statement over the documents a call, when that statement reads
    as many rows as the served source beside them holds copies (it read the served
    copies, not the withheld sources' own key ranges), when a source lacks its count or
    its two times, when the served source carries a count, when the count of sources is
    not 200, or when the fastest of three calls takes a second. The statements that
    group the copies by their source are read from `system.query_log` by the op's query
    tag and the org their text names."""
    import dataclasses
    from functools import partial

    from server.knowledge.store import sources as store
    from tests.integration._resources import unique_org

    base = control_plane_url
    org = worker_source_org(unique_org("withheld-many"))
    rows = [
        dataclasses.replace(_stamp_source(org, HOME), name=f"source-{n:03d}")
        for n in range(WITHHELD_SOURCES)
    ]
    old = (datetime.now(UTC) - TWO_DAYS).replace(microsecond=0).isoformat()
    detail = {"status": "ok", "verified_at": old, "turn_ended_at": old}
    await _each(
        [
            partial(
                store.write_state,
                org,
                HOME,
                r.name,
                source_id=r.source_id,
                state_value="",
                detail=detail,
            )
            for r in rows
        ]
    )
    await _each([partial(store.insert_assigned_source, row) for row in rows])
    held = {rows[0].name: 2, rows[100].name: 1, rows[-1].name: 3}
    for row in rows:
        if row.name in held:
            _copies(ch_client, org, row.source_id, held[row.name])
    served = dataclasses.replace(_stamp_source(org, HOME), name="served")
    fresh = datetime.now(UTC).replace(microsecond=0).isoformat()
    verified = {"status": "ok", "verified_at": fresh, "turn_ended_at": fresh}
    await store.write_state(
        org, HOME, served.name, source_id=served.source_id, state_value="", detail=verified
    )
    await store.insert_assigned_source(served)
    _copies(ch_client, org, served.source_id, SERVED_COPIES)
    reader = mint_test_token(org=org, namespaces=[HOME], roles=["viewer"], subject="vera")

    async with httpx.AsyncClient(base_url=base, timeout=60) as client:

        async def listed() -> tuple[float, dict[str, Any]]:
            began = time.monotonic()
            answer = await past_rate_limit(
                lambda: client.post(
                    "/v1/knowledge.source.list",
                    json={"org": org, "namespace": HOME},
                    headers={"Authorization": f"Bearer {reader}"},
                )
            )
            took = time.monotonic() - began
            assert answer.status_code == 200, answer.text[:300]
            return took, dict(answer.json())

        await listed()  # every process has read the list once before a call is timed
        await connected.execute("SYSTEM FLUSH LOGS query_log")
        began_at = (await connected.query_one("SELECT toString(now64(6)) AS at"))["at"]
        answers = [await listed() for _ in range(WITHHELD_LISTS)]

    assert min(took for took, _answer in answers) < 1.0, [took for took, _answer in answers]
    _took, answer = answers[-1]
    assert answer["copy_counts"]["withheld_sources"] == WITHHELD_SOURCES
    assert [s["name"] for s in answer["sources"]] == [served.name, *(row.name for row in rows)]
    assert {s["name"]: s["sync"]["copies_withheld"] for s in answer["sources"]} == {
        served.name: None,
        **{row.name: held.get(row.name, 0) for row in rows},
    }
    assert all(
        s["sync"]["copies_withheld_at"] and s["sync"]["copies_delete_at"] for s in answer["sources"]
    )

    await connected.execute("SYSTEM FLUSH LOGS query_log")
    logged = await connected.query_one(
        "SELECT count() AS statements, max(read_rows) AS read_rows FROM system.query_log "
        "WHERE type = 'QueryFinish' AND event_date >= yesterday() "
        "AND event_time_microseconds >= toDateTime64({began:String}, 6) "
        "AND startsWith(log_comment, 'knowledge.source.list') "
        "AND has(tables, 'loom.documents') AND position(query, 'copy_source') > 0 "
        "AND position(query, {org:String}) > 0",
        params={"org": org, "began": began_at},
    )
    assert int(logged["statements"]) == WITHHELD_LISTS, logged
    assert int(logged["read_rows"]) < SERVED_COPIES, logged
