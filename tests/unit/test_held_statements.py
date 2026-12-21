"""The reads that say which documents a legal hold keeps from an erasure
(`server/erasure/store/steps_held.py`), against a recording client: a release page of
10,000 documents binds no list longer than one form field, bytes another head still names
stay, a user runner's chunk versions are the user's own, a filter past its parameters is
FilterOverflow, and a user's address set reaches the documents and drafts that name them
through columns other than `user_id`."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.domain.held_scope import FilterOverflow
from server.erasure.store import steps_held
from server.erasure.store.predicates import DOCUMENT_PERSON, DRAFT_PERSON

ORG, NS = "acme", "legal"
PAGE = 10_000


class _Recording:
    """Answers each read from `answer(sql, params)` and keeps every statement."""

    def __init__(self, answer: Callable[[str, dict[str, Any]], list[dict[str, Any]]]) -> None:
        self.answer = answer
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.statements.append((sql, dict(params or {})))
        return self.answer(sql, params or {})


def _sha(uri: str) -> str:
    return f"{abs(hash(uri)):064d}"[-64:]


def _page_world(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """A namespace where no document is held, each document has one chunk version and
    one original in ten, and every tenth of those originals another head names too."""
    if "cityHash64(p.1, p.2)" in sql:
        return [{"k": i} for i, _ in enumerate(params["pairs"])]
    if "FROM loom.chunk_terms" in sql:
        return [
            {"namespace": ns, "source_uri": uri, "version_id": 10**12 + i}
            for i, (ns, uri) in enumerate(params["pairs"])
        ]
    if "WHERE sha IN {shas:Array(String)}" in sql:
        rows = []
        for sha in params["shas"]:
            n = int(sha) % 10_000
            rows.append({"namespace": NS, "source_uri": f"doc://{n:05d}.md", "sha": sha})
            if n % 100 == 0:
                rows.append({"namespace": NS, "source_uri": "doc://other.md", "sha": sha})
        return rows
    if "AS sha FROM loom.documents FINAL" in sql:
        return [
            {"namespace": ns, "source_uri": uri, "sha": f"{int(uri[6:11]):064d}"}
            for ns, uri in params["pairs"]
            if int(uri[6:11]) % 10 == 0
        ]
    return []  # nothing held


def _release(**kw: Any) -> tuple[steps_held.ReleaseKeys, _Recording]:
    ch = _Recording(_page_world)
    docs = [f"doc://{i:05d}.md" for i in range(PAGE)]
    keys = asyncio.run(steps_held.release_keys(ORG, NS, docs, ch=ch, **kw))  # type: ignore[arg-type]
    return keys, ch


def test_a_release_page_binds_no_list_past_one_form_field() -> None:
    keys, ch = _release()
    assert len(keys.filter.docs) == PAGE
    lists = 0
    for sql, params in ch.statements:
        for name, value in params.items():
            if isinstance(value, list):
                lists += 1
                assert ch_params.fits(value), f"{name} of {sql[:80]}"
    assert lists > len(ch.statements)  # the page's lists went out a slice at a time


def test_bytes_another_head_names_stay_and_the_pages_own_go() -> None:
    keys, _ = _release()
    owned = {sha for _, sha in keys.originals}
    assert len(owned) == 900  # one original in ten, less the tenth another head names
    assert f"{0:064d}" not in owned and f"{10:064d}" in owned
    assert keys.originals[(NS, f"{10:064d}")] == ("doc://00010.md",)


def test_a_user_runner_reads_the_chunk_versions_of_the_user_alone() -> None:
    _, ch = _release(user_id="ana")
    (sql, params), *_ = [s for s in ch.statements if "FROM loom.chunk_terms" in s[0]]
    assert sql.endswith(" AND user_id = {uid:String}") and params["uid"] == "ana"
    _, ch = _release()
    (sql, _), *_ = [s for s in ch.statements if "FROM loom.chunk_terms" in s[0]]
    assert "user_id" not in sql


def test_a_page_past_one_filter_is_filter_overflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(steps_held, "chunks", lambda values: [[v] for v in values])
    with pytest.raises(FilterOverflow):
        asyncio.run(
            steps_held.release_keys(
                ORG,
                NS,
                [f"doc://{i:05d}.md" for i in range(5)],
                ch=_Recording(_page_world),  # type: ignore[arg-type]
            )
        )


def test_a_document_held_again_is_left_out_of_the_release() -> None:
    def world(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if "WHERE source_uri IN {uris:Array(String)}" in sql:
            return [{"source_uri": "doc://00002.md"}]
        return _page_world(sql, params)

    keys = asyncio.run(
        steps_held.release_keys(
            ORG,
            NS,
            ["doc://00001.md", "doc://00002.md"],
            ch=_Recording(world),  # type: ignore[arg-type]
        )
    )
    assert keys.filter.docs == ((NS, "doc://00001.md"),)


def test_a_users_addresses_reach_the_documents_and_drafts_that_name_them() -> None:
    """A document another writer wrote that names the user as publisher, protector or
    hidden-passage reviewer is the user's: the documents step blanks the name, so a held
    one is kept and waits, and an unheld one of a held namespace is in a page."""
    sql = steps_held.scope_addresses_sql(user=True)

    def branch(table: str) -> str:
        return next(b for b in sql.split(" UNION DISTINCT ") if f" FROM {table} WHERE " in b)

    assert DOCUMENT_PERSON in branch("loom.documents")
    assert DRAFT_PERSON in branch("loom.document_drafts")
    assert "target_user_id" in branch("loom.document_links")
    assert DOCUMENT_PERSON not in branch("loom.chunks")
    assert DOCUMENT_PERSON not in steps_held.scope_addresses_sql(user=False)
    params = steps_held._params(ORG, "user_id", [NS], ["Ana", "ana@acme.com"], {})
    assert params["uids"] == params["spellings"] == ["ana", "ana@acme.com"]
    assert "spellings" not in steps_held._params(ORG, "namespace", [NS], [], {})


MIRROR = "acl-" + "a1" * 12


def _holds_of_legal(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    """`legal` has an active hold."""
    return [{"namespace": NS}] if "FROM loom.legal_holds" in sql else []


def test_a_mirror_is_paired_with_its_namespace_from_the_postgres_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority the registry's ClickHouse rows are frozen, so the pair
    a statement binds comes from Postgres, and a name with no mirror's form reads none."""
    from server.core import pg

    fetched: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.knowledge_mirrors" in sql
        fetched.append(args)
        return [{"mirror": MIRROR, "namespace": NS}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Recording(_holds_of_legal)
    params = asyncio.run(steps_held.held_params_of(ORG, [MIRROR, NS], ch=ch))  # type: ignore[arg-type]
    assert params["held_mirrors"] == [(MIRROR, NS)] and params["held_ns"] == [MIRROR, NS]
    assert fetched == [(ORG, [NS])]
    assert not any("knowledge_mirrors" in sql for sql, _ in ch.statements)
    assert asyncio.run(steps_held.held_params_of(ORG, [NS], ch=ch))["held_mirrors"] == []  # type: ignore[arg-type]
    assert fetched == [(ORG, [NS])]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_an_unread_postgres_registry_is_unreadable_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        raise ConnectionError("pool closed")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    with pytest.raises(steps_held.HoldsUnreadable):
        asyncio.run(
            steps_held.held_namespaces(ORG, "user_id", "ana", ch=_Recording(_holds_of_legal))
        )  # type: ignore[arg-type]


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_a_scope_that_names_no_mirror_reads_its_holds_in_one_statement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A namespace scope with no mirror's name reads its held namespaces filtered by the
    scope and no registry, so an unread registry stops no erasure of it."""
    from server.core import pg

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        raise ConnectionError("pool closed")

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Recording(_holds_of_legal)
    held = asyncio.run(steps_held.held_namespaces(ORG, "namespace_list", [NS, "open"], ch=ch))  # type: ignore[arg-type]
    assert held == [NS]
    [(sql, params)] = ch.statements
    assert "namespace IN {held_ns:Array(String)}" in sql and params["held_ns"] == [NS, "open"]


@pytest.mark.legal_holds
def test_a_users_held_scope_reads_the_registry_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """The held namespaces of a user's scope and the pairs its statement binds come from
    one read of the holds and one of the registry."""
    from server.core import pg

    fetched: list[tuple[Any, ...]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        fetched.append(args)
        return [{"mirror": MIRROR, "namespace": NS}]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    ch = _Recording(_holds_of_legal)
    params: dict[str, Any] = {}
    asyncio.run(steps_held.bind_held(params, ORG, "user_id", "ana", ch=ch))  # type: ignore[arg-type]
    assert params["held_ns"] == [MIRROR, NS] and params["held_mirrors"] == [(MIRROR, NS)]
    assert len(fetched) == 1 and len(ch.statements) == 1


@pytest.mark.legal_holds
def test_a_held_scope_given_its_holders_reads_neither_the_holds_nor_the_registry_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A step reads the scope's held namespaces and its mirrors' namespaces once, and
    hands them to the held scope, so the two reads never disagree within a step."""
    from server.core import pg

    holds, registry = (
        "SELECT DISTINCT namespace FROM loom.legal_holds",
        "SELECT mirror, namespace FROM loom.knowledge_mirrors",
    )

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        if sql.startswith(holds):
            return [{"namespace": NS}]
        if sql.startswith(registry):
            return [{"mirror": MIRROR, "namespace": NS}]
        return []

    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = _Recording(answer)
    holders = asyncio.run(steps_held.scope_holders(ORG, "user_id", "ana", ch=ch))  # type: ignore[arg-type]
    held = asyncio.run(
        steps_held.held_scope(
            ORG, "user_id", "ana", user_id="ana", spellings=["ana"], holders=holders, ch=ch
        )  # type: ignore[arg-type]
    )
    assert held.namespaces == (MIRROR, NS) and held.mirrors == ((MIRROR, NS),)
    assert [sql.startswith((holds, registry)) for sql, _ in ch.statements].count(True) == 2


def test_an_unpublished_head_in_a_held_repositorys_document_set_is_held(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under the Postgres authority a namespace whose only hold names a repository reads
    the heads not published yet under the repository's address prefix, and keeps those
    the hold covers by their address: never a document that only carries its tag."""
    from server.core import pg
    from server.knowledge.domain.legal_holds import HeldSet

    rid = "0a1b2c3d4e"
    uri = f"repo-doc:{rid}:docs/a.md"
    sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        sent.append((sql, args))
        head = {"namespace": NS, "tags": [f"repo:{rid}"], "blob_path": "", "artifact_sha256": ""}
        return [{**head, "source_uri": uri}, {**head, "source_uri": "docs://links-it"}]

    async def held_sets(org: str, namespaces: Any, **_: Any) -> dict[str, HeldSet]:
        return {NS: HeldSet({}, {}, {rid: (3,)})}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(steps_held, "held_sets", held_sets)
    assert asyncio.run(steps_held._unpublished(ORG, [NS], [], owners={})) == [(NS, uri, "", "", "")]
    [(sql, args)] = sent
    assert "starts_with(h.source_uri, p)" in sql and args[2:5] == ([], [], [f"repo-doc:{rid}:"])
