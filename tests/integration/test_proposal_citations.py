"""A proposal written with `citations` keeps a reference to each cited document revision
and no quoted text, and `memory.proposals` and an acceptance count the citations'
verdicts under the caller's own token.

The rows are written and read through a live server, and what a row stores is read from
ClickHouse. Skips without LOOM_BASE_URL and LOOM_CH_HOST (tests/integration/conftest.py).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from server.knowledge.domain import citation_pointer
from server.knowledge.domain.citations import compared_text, text_sha256
from tests.integration._eventually import eventually
from tests.integration._resources import letters_id, past_rate_limit, unique_org

NO_COUNTS = {"found": 0, "not_in_cited_revision": 0, "unchecked": 0}


def _nonce() -> str:
    return f"zqprop{uuid.uuid4().hex[:10]}"


def _handbook(nonce: str) -> str:
    return (
        f"Returns handbook of {nonce}.\n\n"
        f"Returns are accepted within thirty days of delivery by {nonce}.\n"
        "Refunds   reach the card within five working days.\n"
    )


def _cite(key: str, quote: str, *, version: int = 1, namespace: str = "") -> dict[str, Any]:
    named = {"namespace": namespace} if namespace else {}
    return {"ref": {**named, "key": key, "version": version}, "quote": quote}


def _value() -> str:
    """A fact unlike every other: no conflict check reads two of them as one.

    The server grades it no sensitivity: it holds no digit, none of `-_:=@` and no
    capital but its first letter, and every shape `detect_sensitivity` reads holds one
    of those. Written from hexadecimal ids, about one value in 6,000 holds a run of 15
    or 16 digits that reads as a card number and is graded `high`, and a listing
    answers a null `citation_check` for a `high` proposal."""
    return f"Fact {letters_id()} holds for {letters_id()} and {letters_id()}"


class Space:
    """One namespace of a fresh org: a service token that writes every namespace of it,
    and a person who administers this namespace alone."""

    def __init__(
        self, http: httpx.AsyncClient, mint: Callable[..., str], ch: Any, authority: str
    ) -> None:
        self.http, self.mint, self.ch = http, mint, ch
        # The storage authority of the server under test.
        self.postgres = authority == "postgres"
        self.org = unique_org("prop-cite")
        self.ns = f"kb-{uuid.uuid4().hex[:8]}"
        self.writer = mint(org=self.org, namespaces=["*"], roles=["writer"], subject="cite-bot")
        self.reviewer = self.person("reviewer", [self.ns])

    def person(self, subject: str, namespaces: list[str], role: str = "admin") -> str:
        return self.mint(
            org=self.org,
            namespaces=namespaces,
            roles=[role],
            subject=subject,
            is_service_account=False,
        )

    async def post(
        self, op: str, body: dict[str, Any], *, token: str = "", namespace: str = ""
    ) -> httpx.Response:
        """The answer to one call, sent again after any 429 for the time it names."""
        return await past_rate_limit(
            lambda: self.http.post(
                f"/v1/{op}",
                json={"org": self.org, "namespace": namespace or self.ns, **body},
                headers={"Authorization": f"Bearer {token or self.writer}"},
            )
        )

    async def ok(self, op: str, body: dict[str, Any], **kw: str) -> dict[str, Any]:
        r = await self.post(op, body, **kw)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:600]}"
        answer: dict[str, Any] = r.json()
        return answer

    async def refused(self, op: str, body: dict[str, Any], **kw: str) -> dict[str, Any]:
        """The detail of a 422 `VALIDATION_FAILED`."""
        r = await self.post(op, body, **kw)
        assert r.status_code == 422, f"{op}: {r.status_code} {r.text[:600]}"
        detail: dict[str, Any] = r.json()["detail"]
        assert detail["code"] == "VALIDATION_FAILED", detail
        return detail

    async def add(self, content: str, uri: str = "", **kw: str) -> str:
        uri = uri or f"handbook/{uuid.uuid4().hex[:8]}.md"
        await self.ok("knowledge.add", {"source_uri": uri, "content": content, "title": "T"}, **kw)
        return uri

    async def propose(
        self, key: str, citations: list[dict[str, Any]], **more: Any
    ) -> dict[str, Any]:
        body = {"agent": "cite-bot", "memory_key": key, "value": _value(), "proposed": True}
        wrote = await self.ok("memory.set", {**body, "citations": citations, **more})
        assert wrote["status"] == "proposed", wrote
        return wrote

    async def listed(self, token: str = "", **asked: Any) -> dict[str, dict[str, Any]]:
        """The listing's proposals by key, read as `token` (the reviewer by default)."""
        answer = await self.ok("memory.proposals", asked, token=token or self.reviewer)
        return {p["memory_key"]: p for p in answer["proposals"]}

    async def accept(self, wrote: dict[str, Any]) -> dict[str, Any]:
        key = wrote["memory_key"]
        body = {"memory_keys": [key], "decision": "accept"}
        hashes = {"approved_sha256": {key: wrote["content_sha256"]}}
        answer = await self.ok("memory.proposal_decide", {**body, **hashes}, token=self.reviewer)
        [result] = answer["results"]
        assert result["decided"], result
        return result

    def oldest_first(self) -> list[str]:
        """The keys of the pending proposals in the order `order="oldest"` lists them: by
        first write, to the second, then by id, which is random."""
        rows = self.ch.query(
            "SELECT memory_key FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND status = 'proposed'"
            " AND tombstoned_at IS NULL ORDER BY created_at, memory_id",
            parameters={"org": self.org, "ns": self.ns},
        ).result_rows
        return [str(r[0]) for r in rows]

    def stored(self, key: str) -> list[tuple[str, str, str, str, str]]:
        """`(status, grounding, evidence, actor, source_class)` of the live row of `key`."""
        rows = self.ch.query(
            "SELECT status, grounding, evidence, actor, source_class FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}"
            " AND tombstoned_at IS NULL",
            parameters={"org": self.org, "ns": self.ns, "key": key},
        ).result_rows
        return [tuple(str(c) for c in r) for r in rows]

    async def published(self, *keys: str) -> None:
        """ClickHouse holds a live row under each of `keys`, which a listing, `stored`,
        `restamp` and the erasure's count read. Under the Postgres authority a first
        write of a key answers at its commit and is published afterwards, so this
        waits for the rows. Under the ClickHouse authority the write stored the row:
        nothing waits, and a row that lands late fails the case."""
        if not self.postgres:
            return

        async def held() -> bool:
            counted = self.ch.query(
                "SELECT uniqExact(memory_key) FROM loom.memory FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND memory_key IN {keys:Array(String)} AND tombstoned_at IS NULL",
                parameters={"org": self.org, "ns": self.ns, "keys": list(keys)},
            ).result_rows
            return int(counted[0][0]) == len(set(keys))

        await eventually(held, description=f"ClickHouse to hold a row under {len(keys)} keys")

    async def revised(self, key: str, version: int) -> None:
        """ClickHouse holds `version` of `key`. Under the Postgres authority a revision
        without relations answers at its commit and is published afterwards."""
        if not self.postgres:
            return

        async def held() -> bool:
            rows = self.ch.query(
                "SELECT max(version) FROM loom.memory FINAL"
                " WHERE org = {org:String} AND namespace = {ns:String}"
                " AND memory_key = {key:String}",
                parameters={"org": self.org, "ns": self.ns, "key": key},
            ).result_rows
            return int(rows[0][0]) >= version

        await eventually(held, description=f"ClickHouse to hold version {version} of {key}")

    def restamp(self, key: str, grounding: str, evidence: str) -> None:
        """The row's next version with other `grounding` and `evidence`, as a write that
        sets the two columns directly stores them."""
        self.ch.command(
            "INSERT INTO loom.memory SELECT * REPLACE (version + 1 AS version,"
            " {g:String} AS grounding, {e:String} AS evidence) FROM loom.memory FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String} AND memory_key = {key:String}",
            parameters={"org": self.org, "ns": self.ns, "key": key, "g": grounding, "e": evidence},
        )

    def document_reads(self, op: str) -> int:
        """How many of the quote check's two reads `op` ran for this org: the read of a
        document's head and the read of its text. The org is in each statement's
        logged text."""
        self.ch.command("SYSTEM FLUSH LOGS query_log")
        counted = self.ch.query(
            "SELECT count() FROM system.query_log WHERE type = 'QueryFinish'"
            " AND startsWith(log_comment, {op:String}) AND position(query, {org:String}) > 0"
            " AND position(query, 'loom.documents') > 0"
            " AND (position(query, 'content.size AS text_bytes') > 0"
            " OR position(query, 'source_uri, doc_id, title') > 0)",
            parameters={"op": f"{op} ", "org": self.org},
        ).result_rows
        return int(counted[0][0])


@pytest.fixture
async def space(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> AsyncIterator[Space]:
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as http:
        authority = str((await http.get("/v1/health")).json()["storage_authority"])
        yield Space(http, mint_test_token, ch_client, authority)


async def test_a_proposal_citing_absent_text_shows_it_in_its_counts(space: Space) -> None:
    """Fails when a quote the cited revision does not hold is counted as found or left
    out, when the row stores a quote's words, or when its grade or provenance differ
    from what the server sets."""
    nonce = _nonce()
    text = _handbook(nonce)
    uri = await space.add(text)
    true_quote = f"accepted within thirty days of delivery by {nonce}"
    altered = true_quote.replace("thirty", "sixty")
    await space.propose("returns_window", [_cite(uri, true_quote), _cite(uri, altered)])
    await space.published("returns_window")

    check = (await space.listed())["returns_window"]["citation_check"]
    assert check["checked"] is True and check["reason"] == ""
    assert check["verdict_counts"] == {**NO_COUNTS, "found": 1, "not_in_cited_revision": 1}
    assert check["reason_counts"] == {}
    assert "not that they support the claim" in check["note"]
    assert check["documents"] == [
        {
            "namespace": space.ns,
            "key": uri,
            "revision": 1,
            "verdict": "found",
            "reason": "",
            "missed": 1,
        }
    ]

    # The row: the grade the server sets, the writer's provenance as for any write, and
    # one reference with the place of the quote that was found and no word of either.
    [(status, grounding, evidence, actor, source_class)] = space.stored("returns_window")
    assert (status, grounding) == ("proposed", "cited")
    assert (actor, source_class) == ("process:cite-bot", "asserted")
    [answer] = (
        await space.ok("knowledge.citations.check", {"citations": [_cite(uri, true_quote)]})
    )["citations"]
    doc = await space.ok("knowledge.get", {"source_uri": uri})
    [reference] = citation_pointer.parse(grounding, evidence, space.ns)
    assert reference == {
        "kind": "document",
        "namespace": space.ns,
        "key": uri,
        "version": 1,
        "sha256": text_sha256(compared_text(text)),
        "doc_sha256": reference["doc_sha256"],
        "recheck": [answer["recheck"]],
        "missed": 1,
    }
    assert len(reference["doc_sha256"]) == 64
    assert reference["doc_sha256"] == doc.get("content_sha256", reference["doc_sha256"])
    assert evidence == citation_pointer.wrap([reference])
    assert nonce not in evidence and "thirty" not in evidence and "sixty" not in evidence


async def test_the_counts_are_checked_under_the_reviewers_token(space: Space) -> None:
    """Fails when a reviewer who cannot read a cited document is served the writer's
    verdict, the document's address, or an answer that tells a document that is there
    from one that is not."""
    nonce, vault = _nonce(), f"vault-{uuid.uuid4().hex[:8]}"
    kept = await space.add(_handbook(nonce), uri=f"vault/{nonce}-kept.md", namespace=vault)
    gone = await space.add(_handbook(nonce), uri=f"vault/{nonce}-gone.md", namespace=vault)
    quote = f"accepted within thirty days of delivery by {nonce}"
    # A proposal in one user's scope may cite what its writer reads in another namespace.
    for key, uri in (("cites_kept", kept), ("cites_gone", gone)):
        await space.propose(key, [_cite(uri, quote, namespace=vault)], user_id="alice")
    await space.published("cites_kept", "cites_gone")
    await space.ok("knowledge.delete", {"source_uri": gone}, namespace=vault)

    # The writer reads the vault: one document is found, the deleted one is missing.
    as_writer = await space.listed(token=space.writer)
    assert as_writer["cites_kept"]["citation_check"]["verdict_counts"] == {**NO_COUNTS, "found": 1}
    assert [d["key"] for d in as_writer["cites_kept"]["citation_check"]["documents"]] == [kept]
    assert as_writer["cites_gone"]["citation_check"]["reason_counts"] == {"missing": 1}
    assert as_writer["cites_gone"]["citation_check"]["documents"] == []

    # The reviewer administers the proposal's namespace and reads nothing of the vault.
    answer = await space.ok("memory.proposals", {}, token=space.reviewer)
    as_reviewer = {p["memory_key"]: p["citation_check"] for p in answer["proposals"]}
    assert set(as_reviewer) == {"cites_kept", "cites_gone"}
    for check in as_reviewer.values():
        assert check["checked"] is True
        assert check["verdict_counts"] == {**NO_COUNTS, "unchecked": 1}
        assert check["reason_counts"] == {"unreadable": 1}
        assert check["documents"] == []
    # The document that is there and the one that is not answer alike.
    assert as_reviewer["cites_kept"] == as_reviewer["cites_gone"]
    assert nonce not in json.dumps(answer) and vault not in json.dumps(answer)


async def test_the_check_runs_again_at_the_decision(space: Space) -> None:
    """Fails when the decision's counts still read `found` after the document was
    replaced, or when the changed count holds the acceptance back."""
    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    quote = f"accepted within thirty days of delivery by {nonce}"
    wrote = await space.propose("returns_window", [_cite(uri, quote)])
    await space.published("returns_window")
    before = (await space.listed())["returns_window"]["citation_check"]
    assert before["verdict_counts"] == {**NO_COUNTS, "found": 1}

    await space.add(f"Returns are accepted within fourteen days by {nonce}.", uri=uri)
    decided = await space.accept(wrote)
    assert decided["status"] == "active"
    check = decided["citation_check"]
    assert check["checked"] is True
    assert check["verdict_counts"] == {**NO_COUNTS, "unchecked": 1}
    assert check["reason_counts"] == {"superseded": 1}
    assert [(d["key"], d["revision"], d["verdict"], d["reason"]) for d in check["documents"]] == [
        (uri, 1, "unchecked", "superseded")
    ]
    # A rejection and a key left undecided carry no check.
    other = await space.propose("other_window", [_cite(uri, "accepted within fourteen days")])
    body = {"memory_keys": ["other_window", "absent"], "decision": "reject"}
    hashes = {"approved_sha256": {"other_window": other["content_sha256"]}}
    rejected = await space.ok("memory.proposal_decide", {**body, **hashes}, token=space.reviewer)
    assert [(r["decided"], r["citation_check"]) for r in rejected["results"]] == [
        (True, None),
        (False, None),
    ]


async def test_citations_on_a_direct_write_are_refused(space: Space) -> None:
    """Fails when a write that is no proposal stores a row, a grade or a reference, or
    when a bulk entry stores the grade."""
    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    cited = [_cite(uri, f"accepted within thirty days of delivery by {nonce}")]
    direct = {"agent": "cite-bot", "memory_key": "direct", "value": _value(), "citations": cited}
    for op in ("memory.set", "memory.pin"):
        detail = await space.refused(op, direct)
        assert detail["reason"] == "citations_need_proposed", detail
    entry = {"memory_key": "bulk", "value": _value(), "grounding": "cited", "evidence": "{}"}
    bulk = await space.post("memory.bulk_set", {"agent": "cite-bot", "entries": [entry]})
    assert bulk.status_code == 422, bulk.text

    # A write that lands after the refusals, then the keys they named: none holds a row.
    await space.ok("memory.set", {"agent": "cite-bot", "memory_key": "sentinel", "value": "s"})
    await space.published("sentinel")
    assert [r[0] for r in space.stored("sentinel")] == ["active"]
    assert space.stored("direct") == [] and space.stored("bulk") == []


async def test_a_namespace_wide_proposal_citing_a_personal_document_is_refused(
    space: Space,
) -> None:
    """Fails when a proposal every reader of the namespace reads keeps a reference to
    one user's document or to another namespace's."""
    nonce, other = _nonce(), f"other-{uuid.uuid4().hex[:8]}"
    quote = f"accepted within thirty days of delivery by {nonce}"
    shared = await space.add(_handbook(nonce))
    alice = space.mint(org=space.org, namespaces=[space.ns], roles=["writer"], read_user_id="alice")
    personal = await space.add(_handbook(nonce), token=alice)
    elsewhere = await space.add(_handbook(nonce), namespace=other)
    body = {"agent": "cite-bot", "value": _value(), "proposed": True}

    for key, cited, index in (
        ("cites_personal", [_cite(shared, quote), _cite(personal, quote)], 1),
        ("cites_elsewhere", [_cite(elsewhere, quote, namespace=other)], 0),
    ):
        detail = await space.refused("memory.set", {**body, "memory_key": key, "citations": cited})
        assert (detail["reason"], detail["index"]) == ("citation_not_shared", index), detail
    reserved = [_cite(shared, quote, namespace="acl-" + "0" * 24)]
    detail = await space.refused(
        "memory.set", {**body, "memory_key": "reserved", "citations": reserved, "user_id": "alice"}
    )
    assert (detail["reason"], detail["index"]) == ("citation_namespace", 0), detail

    # An address with no document is not refused: it is counted as missed.
    await space.propose("cites_absent", [_cite(shared, quote), _cite("no/such/doc.md", quote)])
    await space.published("cites_absent")
    check = (await space.listed())["cites_absent"]["citation_check"]
    assert check["verdict_counts"] == {**NO_COUNTS, "found": 1, "not_in_cited_revision": 1}
    assert [d["key"] for d in check["documents"]] == [shared]
    for key in ("cites_personal", "cites_elsewhere", "reserved"):
        assert space.stored(key) == []


async def test_an_accepted_proposal_keeps_its_grade_and_references(space: Space) -> None:
    """Fails when the accepted version drops the grade or the references, or changes
    them."""
    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    quote = f"accepted within thirty days of delivery by {nonce}"
    wrote = await space.propose("returns_window", [_cite(uri, quote)])
    await space.published("returns_window")
    [(_, grounding, evidence, _, _)] = space.stored("returns_window")
    assert grounding == "cited" and citation_pointer.parse(grounding, evidence, space.ns)

    decided = await space.accept(wrote)
    assert decided["citation_check"]["verdict_counts"] == {**NO_COUNTS, "found": 1}
    [(status, grounding_after, evidence_after, actor, _)] = space.stored("returns_window")
    assert status == "active"
    assert (grounding_after, evidence_after) == (grounding, evidence)
    # The row stays its proposer's; the reviewer is recorded as the one who verified it.
    assert actor == "process:cite-bot"


async def test_extracted_rows_with_a_transcript_quote_are_not_citing(space: Space) -> None:
    """Fails when a row whose `evidence` holds a transcript quote, or references under
    another grade, is served a citation check or sent to the quote check."""
    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    quote = f"accepted within thirty days of delivery by {nonce}"
    await space.propose("citing", [_cite(uri, quote)])
    await space.published("citing")
    [(_, _, references, _, _)] = space.stored("citing")
    plain = {"agent": "cite-bot", "value": _value(), "proposed": True}
    for key, grounding, evidence in (
        ("quoted", "verbatim", "we accept returns for thirty days"),
        ("quoted_json", "verbatim", references),
        ("graded_only", "cited", "we accept returns for thirty days"),
        ("ungraded", "", references),
    ):
        await space.ok("memory.set", {**plain, "memory_key": key})
        await space.published(key)
        space.restamp(key, grounding, evidence)
        assert [(r[1], r[2]) for r in space.stored(key)] == [(grounding, evidence)]

    listed = await space.listed()
    assert {key: p["citation_check"] is not None for key, p in listed.items()} == {
        "citing": True,
        "quoted": False,
        "quoted_json": False,
        "graded_only": False,
        "ungraded": False,
    }


async def test_a_page_under_count_only_or_without_citations_makes_no_check_call(
    space: Space,
) -> None:
    """Fails when a listing that serves no citation reads a document: a count, or a
    page whose proposals cite nothing."""
    plain = {"agent": "cite-bot", "memory_key": "plain", "value": _value(), "proposed": True}
    await space.ok("memory.set", plain)
    await space.published("plain")
    assert (await space.listed())["plain"]["citation_check"] is None
    assert space.document_reads("memory.proposals") == 0

    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    await space.propose(
        "citing", [_cite(uri, f"accepted within thirty days of delivery by {nonce}")]
    )
    await space.published("citing")
    counted = await space.ok("memory.proposals", {"count_only": True}, token=space.reviewer)
    assert counted["total"] == 2 and counted["proposals"] == []
    assert space.document_reads("memory.proposals") == 0
    # The same count sees the reads of a page that does check: the head read and the text.
    assert (await space.listed())["citing"]["citation_check"]["checked"] is True
    assert space.document_reads("memory.proposals") == 2


async def _ten_quotes(space: Space) -> tuple[str, list[str]]:
    """A document of ten sentences, and the ten as quotes."""
    nonce = _nonce()
    lines = [f"Rule {n} of {nonce}: valve {n * 7} turns a quarter and holds." for n in range(10)]
    return await space.add("\n".join(lines)), lines


async def test_a_proposal_named_by_key_is_checked_on_a_page_past_the_budget(space: Space) -> None:
    """Fails when a proposal the page's check did not reach cannot be read by naming
    it, or reads as checked on the page that left it out."""
    uri, quotes = await _ten_quotes(space)
    cited = [_cite(uri, quote) for quote in quotes]
    for n in range(6):
        await space.propose(f"rule_{n}", cited)
    await space.published(*(f"rule_{n}" for n in range(6)))
    page = await space.listed(order="oldest")
    order = space.oldest_first()
    assert sorted(order) == [f"rule_{n}" for n in range(6)]
    assert list(page) == order
    assert [p["citation_check"]["checked"] for p in page.values()] == [True] * 5 + [False]
    # The check takes the page's rows in order: the one it does not reach is the last.
    last = order[-1]
    assert page[last]["citation_check"] == {
        "checked": False,
        "reason": "over_budget",
        "verdict_counts": {},
        "reason_counts": {},
        "note": "",
        "documents": [],
    }
    alone = (await space.listed(memory_keys=[last]))[last]["citation_check"]
    assert alone["checked"] is True
    assert alone["verdict_counts"] == {**NO_COUNTS, "found": 10}


async def test_a_page_holding_more_citations_than_one_check_takes_makes_one_call(
    space: Space,
) -> None:
    """Fails when a page of 60 proposals of 10 citations errors, makes a second check
    call, or serves a proposal past the budget as anything but `checked: false`."""
    uri, quotes = await _ten_quotes(space)
    cited = [_cite(uri, quote) for quote in quotes]
    for n in range(60):
        await space.propose(f"rule_{n:02d}", cited)
    await space.published(*(f"rule_{n:02d}" for n in range(60)))
    assert space.document_reads("memory.proposals") == 0

    page = await space.listed(order="oldest", limit=100)
    order = space.oldest_first()
    assert sorted(order) == [f"rule_{n:02d}" for n in range(60)]
    assert list(page) == order
    checks = [p["citation_check"] for p in page.values()]
    assert [c["checked"] for c in checks] == [True] * 5 + [False] * 55
    assert all(c["verdict_counts"] == {**NO_COUNTS, "found": 10} for c in checks[:5])
    assert {c["reason"] for c in checks[5:]} == {"over_budget"}
    # One check: one read of the document's head and one of its text.
    assert space.document_reads("memory.proposals") == 2


async def test_a_dry_run_checks_and_stores_nothing(space: Space) -> None:
    """Fails when a dry run skips a refusal the write would meet, or stores a row."""
    nonce, other = _nonce(), f"other-{uuid.uuid4().hex[:8]}"
    quote = f"accepted within thirty days of delivery by {nonce}"
    uri = await space.add(_handbook(nonce))
    elsewhere = await space.add(_handbook(nonce), namespace=other)
    body = {"agent": "cite-bot", "memory_key": "dry", "value": _value(), "dry_run": True}

    detail = await space.refused("memory.set", {**body, "citations": [_cite(uri, quote)]})
    assert detail["reason"] == "citations_need_proposed", detail
    unshared = [_cite(elsewhere, quote, namespace=other)]
    detail = await space.refused("memory.set", {**body, "proposed": True, "citations": unshared})
    assert detail["reason"] == "citation_not_shared", detail
    tried = await space.ok(
        "memory.set", {**body, "proposed": True, "citations": [_cite(uri, quote)]}
    )
    assert (tried["dry_run"], tried["noop"], tried["version"]) == (True, True, 0)

    await space.ok("memory.set", {"agent": "cite-bot", "memory_key": "sentinel", "value": "s"})
    await space.published("sentinel")
    assert [r[0] for r in space.stored("sentinel")] == ["active"]
    assert space.stored("dry") == []
    assert await space.listed() == {}


async def test_a_later_write_carries_only_its_own_citations(space: Space) -> None:
    """Fails when a proposal written again without citations keeps the references of
    the text it replaced."""
    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    await space.propose(
        "window", [_cite(uri, f"accepted within thirty days of delivery by {nonce}")]
    )
    await space.published("window")
    assert [r[1] for r in space.stored("window")] == ["cited"]
    again = {"agent": "cite-bot", "memory_key": "window", "value": _value(), "proposed": True}
    await space.revised("window", (await space.ok("memory.set", again))["version"])
    assert [(r[0], r[1], r[2]) for r in space.stored("window")] == [("proposed", "", "")]
    assert (await space.listed())["window"]["citation_check"] is None


@pytest.mark.slow
async def test_erasing_the_namespace_leaves_no_reference(space: Space) -> None:
    """Fails when a reference outlives the erasure of the namespace that holds its
    row: on a row that is still live, in the kept versions, or in what a listing
    serves. The erasure retires the row whole, the references with its value."""
    nonce = _nonce()
    uri = await space.add(_handbook(nonce), uri=f"handbook/{nonce}.md")
    await space.propose(
        "window", [_cite(uri, f"accepted within thirty days of delivery by {nonce}")]
    )
    await space.published("window")

    def holding() -> dict[str, int]:
        """Rows of the org that name the cited document: the live rows of
        `loom.memory`, and every kept version."""
        found = {}
        for table, live in (
            ("memory FINAL", " AND tombstoned_at IS NULL"),
            ("memory_versions", ""),
        ):
            rows = space.ch.query(
                f"SELECT count() FROM loom.{table}"
                " WHERE org = {org:String} AND position(evidence, {nonce:String}) > 0" + live,
                parameters={"org": space.org, "nonce": nonce},
            ).result_rows
            found[table.split()[0]] = int(rows[0][0])
        return found

    assert holding() == {"memory": 1, "memory_versions": 1}
    admin = space.mint(org=space.org, namespaces=["*"], roles=["org_admin", "admin", "writer"])
    request = {"scope_type": "namespace", "scope_value": space.ns, "requester": "sa:ops"}
    erased = await space.ok("erasure.request", request, token=admin)
    assert erased["status"] == "completed", erased
    assert holding() == {"memory": 0, "memory_versions": 0}
    assert await space.listed(token=admin) == {}


async def test_a_failed_check_degrades_the_listing_and_fails_no_decision(
    space: Space, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a quote check that raises fails the listing or the acceptance, or
    when a count reads zero instead of `unavailable`. The proposal is written through
    the server; the listing and the decision run here, on the same store, with the
    check made to raise."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.ch import get_client
    from server.knowledge.app import citations
    from server.memory.api.models_proposals import MemoryProposalDecideInput, MemoryProposalsInput
    from server.memory.app import proposals_ops
    from server.observability import degradations
    from server.operations.base import Role

    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    quote = f"accepted within thirty days of delivery by {nonce}"
    wrote = await space.propose("returns_window", [_cite(uri, quote)])
    await space.published("returns_window")

    async def broken(*_: Any, **__: Any) -> Any:
        raise RuntimeError("the store did not answer")

    monkeypatch.setattr(citations, "check_citations", broken)
    client = get_client()
    await client.connect()
    set_current_auth(
        AuthInfo(
            subject="reviewer",
            org=space.org,
            namespaces=(space.ns,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    unavailable = {"checked": False, "reason": "unavailable"}
    try:
        degradations.begin()
        page = await proposals_ops.handle_memory_proposals(
            MemoryProposalsInput(org=space.org, namespace=space.ns)
        )
        [listed] = page.proposals
        assert listed.memory_key == "returns_window"
        assert listed.citation_check.model_dump(exclude_defaults=True) == unavailable
        assert any("citations_unread" in note for note in degradations.current())

        decided = await proposals_ops.handle_memory_proposal_decide(
            MemoryProposalDecideInput(
                org=space.org,
                namespace=space.ns,
                memory_keys=["returns_window"],
                decision="accept",
                approved_sha256={"returns_window": wrote["content_sha256"]},
            )
        )
        [result] = decided.results
        assert (result.decided, result.status) == (True, "active")
        assert result.citation_check.model_dump(exclude_defaults=True) == unavailable
    finally:
        set_current_auth(None)
        await client.disconnect()
    assert [r[0] for r in space.stored("returns_window")] == ["active"]


async def test_a_located_version_merged_away_before_its_text_is_read_is_unavailable(
    space: Space, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a citing proposal whose located version is written again and merged
    away between the listing's two reads is served as one that cites nothing: no text,
    a null `citation_check` and no degradation. The proposal is written through the
    server; the listing runs here, on the same store, with the row's next version
    written and merged right after the locate. The next listing reads the row whole."""
    from server.auth.context import set_current_auth
    from server.auth.jwt import AuthInfo
    from server.core.ch import get_client
    from server.memory.api.models_proposals import MemoryProposalsInput
    from server.memory.app import proposals_ops
    from server.memory.store import proposals as proposals_repo
    from server.observability import degradations
    from server.operations.base import Role

    nonce = _nonce()
    uri = await space.add(_handbook(nonce))
    quote = f"accepted within thirty days of delivery by {nonce}"
    await space.propose("returns_window", [_cite(uri, quote)])
    await space.published("returns_window")
    [(_, grounding, evidence, _, _)] = space.stored("returns_window")
    locate = proposals_repo.locate_pending
    rewritten: list[int] = []

    async def then_rewritten(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """The locate, then once the row's next version with the same references, as a
        copy writer stores it, and the merge that keeps only that version."""
        rows = await locate(*args, **kwargs)
        if not rewritten:
            rewritten.extend(int(r["version"]) for r in rows)
            space.restamp("returns_window", grounding, evidence)
            space.ch.command("OPTIMIZE TABLE loom.memory FINAL")
        return rows

    monkeypatch.setattr(proposals_repo, "locate_pending", then_rewritten)
    client = get_client()
    await client.connect()
    set_current_auth(
        AuthInfo(
            subject="reviewer",
            org=space.org,
            namespaces=(space.ns,),
            roles=(Role.ADMIN,),
            is_service_account=False,
        )
    )
    asked = MemoryProposalsInput(org=space.org, namespace=space.ns)
    try:
        degradations.begin()
        [listed] = (await proposals_ops.handle_memory_proposals(asked)).proposals
        [located] = rewritten
        assert listed.memory_key == "returns_window" and listed.value_preview == ""
        assert listed.citation_check is not None, "served as a proposal that cites nothing"
        assert listed.citation_check.model_dump(exclude_defaults=True) == {
            "checked": False,
            "reason": "unavailable",
        }
        assert any("citations_unread" in note for note in degradations.current())

        # The row is whole at its next version: the following listing reads and checks it.
        degradations.begin()
        [listed] = (await proposals_ops.handle_memory_proposals(asked)).proposals
        assert listed.value_preview and listed.citation_check is not None
        assert listed.citation_check.checked
        assert listed.citation_check.verdict_counts["found"] == 1
        assert not any("citations_unread" in note for note in degradations.current())
    finally:
        set_current_auth(None)
        await client.disconnect()
    versions = space.ch.query(
        "SELECT version FROM loom.memory WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": space.org, "ns": space.ns},
    ).result_rows
    assert [int(v) for (v,) in versions] == [located + 1], "the located version stayed readable"
