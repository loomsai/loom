"""knowledge.get, knowledge.search and knowledge.inspect at a past record time, end to
end against the running control plane.

Documents are written through the ops. A retirement is recorded to the second, so each
instant a test asks for lies in a second of its own: `_quiet_instant` waits for the
clock to enter a new second, takes the instant, and waits for the next second before
the following write. The instants are recent, so every answer lists the gap `pending`;
a test asserts on the gaps it names.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core import pg, request_work
from server.core.ch import get_client
from server.core.past_time import record_bound_ns
from server.knowledge.api.models_knowledge import (
    KnowledgeGetInput,
    KnowledgeRestoreInput,
    KnowledgeSearchInput,
)
from server.knowledge.app import chunk_writes, past_time
from server.knowledge.app import restore as restore_app
from server.knowledge.app.document_reads import handle_knowledge_get
from server.knowledge.app.knowledge_search import handle_knowledge_search
from server.knowledge.domain.access_list import AccessList
from server.knowledge.store import documents as documents_repo
from server.observability import audit
from server.operations.base import Role
from server.settings import settings
from tests.integration import _mirrored_copy
from tests.integration._resources import past_rate_limit, unique_org

# Only an answer for a past time carries these.
_GET_PAST = (
    "as_recorded",
    "passages",
    "doc_version",
    "recorded_at",
    "since",
    "superseded_at",
    "restored_since",
    "history_coverage",
)
_HIT_PAST = ("doc_version", "recorded_at", "since", "superseded_at", "restored_since")
# The get fields that describe the document now: null on a read at a past time.
_GET_NOW = (
    "text_owner",
    "write_note",
    "stale_sections",
    "derived_from",
    "replaces",
    "protected",
    "protected_by",
    "protected_at",
    "protected_prefix",
    "change_note",
    "published_by",
    "drafts",
    "rests_on",
)

GIRAFFES = "Teal giraffes graze on the north ridge."
HERONS = "Ochre herons nest by the weir."
OWLS = "Slate owls roost in the old mill."
NEWTS = "Umber newts hide under wet bark."
MOTHS = "Violet moths circle the lantern."
WRENS = "Amber wrens sing at the quarry."


async def _next_second() -> None:
    """Wait until the clock is in a later second than now."""
    await asyncio.sleep(1.05 - time.time() % 1)


async def _quiet_instant() -> datetime:
    """An instant in a second no write of the test shares."""
    await _next_second()
    at = datetime.now(UTC)
    await _next_second()
    return at


def _iso(at: datetime) -> str:
    return at.astimezone(UTC).isoformat()


@dataclass
class _Space:
    """One org and namespace of a test, with the calls a test makes."""

    base: str
    org: str = field(default_factory=lambda: unique_org("ptdocs"))
    ns: str = field(default_factory=lambda: f"pt-{uuid.uuid4().hex[:6]}")

    async def post(self, op: str, **body: Any) -> httpx.Response:
        async with httpx.AsyncClient(base_url=self.base, timeout=120.0) as client:
            payload = {"org": self.org, "namespace": self.ns, **body}
            return await past_rate_limit(lambda: client.post(f"/v1/{op}", json=payload))

    async def call(self, op: str, **body: Any) -> dict[str, Any]:
        r = await self.post(op, **body)
        assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
        return dict(r.json())

    async def get(self, uri: str, **body: Any) -> dict[str, Any]:
        return await self.call("knowledge.get", source_uri=uri, **body)

    async def search(self, query: str, **body: Any) -> dict[str, Any]:
        return await self.call("knowledge.search", query=query, **body)

    async def found(self, query: str, at: datetime) -> list[str]:
        """The documents a search at `at` returns."""
        out = await self.search(query, known_as_of=_iso(at))
        return [h["source_uri"] for h in out["results"]]


def _gaps(block: dict[str, Any]) -> dict[str, Any]:
    return {g["reason"]: g["count"] for g in block["gaps"]}


@dataclass
class _Story:
    """A namespace's documents over five instants: `a` is written, written again after
    `k1`, deleted after `k2` and restored after `k3`; `b` never changes; `c` is deleted
    after `k2`; `d` is written again after `k1`; `m` moves to `other` after `k2`."""

    space: _Space
    other: str
    k1: datetime
    k2: datetime
    k3: datetime
    k4: datetime
    a: str = "doc://story/a"
    b: str = "doc://story/b"
    c: str = "doc://story/c"
    d: str = "doc://story/d"
    m: str = "doc://story/m"


_STORIES: dict[str, _Story] = {}


async def _story(base: str) -> _Story:
    """The story, written once for the module's tests in a process."""
    if base not in _STORIES:
        s = _Space(base)
        other = f"{s.ns}-to"
        add = "knowledge.add"
        await s.call(add, source_uri=_Story.a, content=GIRAFFES, title="one", tags=["fauna"])
        await s.call(add, source_uri=_Story.b, content=OWLS, title="owls")
        await s.call(add, source_uri=_Story.c, content=NEWTS, title="newts")
        await s.call(add, source_uri=_Story.d, content=WRENS, title="wrens")
        await s.call(add, source_uri=_Story.m, content=MOTHS, title="moths")
        k1 = await _quiet_instant()
        await s.call("knowledge.upsert", source_uri=_Story.a, content=HERONS, title="two")
        await s.call("knowledge.upsert", source_uri=_Story.d, content=WRENS + " Twice.", title="w")
        k2 = await _quiet_instant()
        await s.call("knowledge.delete", source_uri=_Story.a)
        await s.call("knowledge.delete", source_uri=_Story.c)
        await s.call("knowledge.move", to_namespace=other, source_uris=[_Story.m])
        k3 = await _quiet_instant()
        restored = await s.call("knowledge.restore", source_uri=_Story.a)
        assert restored["restored"] is True, restored
        k4 = await _quiet_instant()
        _STORIES[base] = _Story(s, other, k1, k2, k3, k4)
    return _STORIES[base]


async def test_passages_of_the_ingestion_live_at_k(control_plane_url: str) -> None:
    # Fails when a read at a time returns the text written after it, or none.
    s = await _story(control_plane_url)
    got = await s.space.get(s.a, known_as_of=_iso(s.k1))
    assert (got["found"], got["as_recorded"]) == (True, "identified")
    assert [p["content"] for p in got["passages"]] == [GIRAFFES]
    assert got["passages"][0]["revision"] == 1 and got["revision"] == 1
    assert got["doc_version"] <= record_bound_ns(s.k1)
    assert got["history_coverage"]["kinds"][0] == {
        "kind": "documents",
        "level": "identified",
        "retained_from": got["history_coverage"]["kinds"][0]["retained_from"],
        "reason": "the passages recorded then, with today's title, description and tags",
    }
    assert got["history_coverage"]["precision"]["documents_s"] == 1


async def test_reingested_since_returns_old_passages(control_plane_url: str) -> None:
    # Fails when a document written again since is not marked changed with the time
    # its earlier ingestion was retired, or carries a joined text.
    s = await _story(control_plane_url)
    got = await s.space.get(s.a, known_as_of=_iso(s.k1))
    assert got["since"] == "changed" and got["content"] is None
    retired = datetime.fromisoformat(got["superseded_at"].replace("Z", "+00:00"))
    assert s.k1 < retired < s.k2
    assert got["format"] is None and got["content_sha256"] is None and got["coverage"] is None
    hits = (await s.space.search("teal giraffes north ridge", known_as_of=_iso(s.k1)))["results"]
    hit = next(h for h in hits if h["source_uri"] == s.a)
    assert (hit["content"], hit["since"], hit["revision"]) == (GIRAFFES, "changed", 1)
    assert hit["superseded_at"] == got["superseded_at"]
    assert hit["doc_version"] == got["doc_version"]


async def test_head_row_exact_when_unchanged(control_plane_url: str) -> None:
    # Fails when an unchanged document is not the present-time answer, marked exact.
    s = await _story(control_plane_url)
    today = await s.space.get(s.b)
    got = await s.space.get(s.b, known_as_of=_iso(s.k2))
    assert (got["as_recorded"], got["since"], got["superseded_at"]) == ("exact", "current", None)
    assert (today["change_note"], today["published_by"], today["drafts"], today["rests_on"]) == (
        "",
        "",
        [],
        [],
    )
    assert today.pop("on_hold") is False
    assert today.pop("hold_ids") == []
    assert {k: v for k, v in got.items() if k not in (*_GET_PAST, *_GET_NOW)} == {
        k: v for k, v in today.items() if k not in _GET_NOW
    }
    assert [got[k] for k in _GET_NOW] == [None] * len(_GET_NOW)
    assert not set(_GET_PAST) & set(today)
    assert got["history_coverage"]["kinds"][0]["level"] == "exact"
    assert got["history_coverage"]["todays"] == ["access"]


async def test_title_description_and_tags_named_todays(control_plane_url: str) -> None:
    # Fails when an answer of earlier passages does not say its title, description and
    # tags are today's, in `todays` and as a counted gap.
    s = await _story(control_plane_url)
    got = await s.space.get(s.a, known_as_of=_iso(s.k1))
    assert got["title"] == "two"  # the title written after the time asked
    block = got["history_coverage"]
    assert block["todays"] == ["access", "title", "description", "tags"]
    assert _gaps(block)["todays"] == 1 and block["complete"] is False
    assert "Title, description and tags are today's." in block["summary"]
    found = await s.space.search("teal giraffes north ridge", known_as_of=_iso(s.k1))
    assert found["coverage"]["todays"] == ["access", "title", "tags", "ranking", "vectors"]
    changed = sum(1 for h in found["results"] if h["since"] != "current")
    assert changed >= 1 and _gaps(found["coverage"])["todays"] == changed
    assert "Only this namespace was searched." in found["coverage"]["summary"]


async def test_retirement_second_flagged_below_precision(
    control_plane_url: str, ch_client: Any
) -> None:
    # Fails when a read in the very second an ingestion was retired does not count it as
    # retired, or does not flag the second.
    s = await _story(control_plane_url)
    first = await s.space.get(s.a, known_as_of=_iso(s.k1))
    retired = datetime.fromisoformat(first["superseded_at"].replace("Z", "+00:00"))
    in_second = retired.replace(microsecond=0) + timedelta(milliseconds=1)
    got = await s.space.get(s.a, known_as_of=_iso(in_second))
    # The second ingestion carries a later stamp in that second or after it: whichever
    # passages answer, the retired ones do not.
    assert GIRAFFES not in [p["content"] for p in got.get("passages") or []]
    assert _gaps(got["history_coverage"])["below_precision"] == 1
    found = await s.space.search("teal giraffes", known_as_of=_iso(in_second))
    assert _gaps(found["coverage"])["below_precision"] >= 1


async def test_deleted_since_by_address_marked_not_by_meaning(control_plane_url: str) -> None:
    # Fails when a document deleted since is found by a search at a time before its
    # delete, or is not returned by its address with the mark.
    s = await _story(control_plane_url)
    got = await s.space.get(s.c, known_as_of=_iso(s.k2))
    assert (got["found"], got["since"]) == (True, "deleted")
    assert [p["content"] for p in got["passages"]] == [NEWTS]
    # The row of a document deleted now is not today's document: no title or tags of it.
    assert got["title"] is None and got["tags"] is None
    assert s.c not in await s.space.found("umber newts wet bark", s.k2)
    after = await s.space.get(s.c, known_as_of=_iso(s.k4))
    assert after["found"] is False and after["history_coverage"]["clock"] == "record"


async def test_delete_restore_interval_reads_absent(control_plane_url: str) -> None:
    # Fails when a read at a time between a delete and its restore returns the document:
    # the restore removed the delete's retirement rows.
    s = await _story(control_plane_url)
    query = "ochre herons weir"
    between = await s.space.get(s.a, known_as_of=_iso(s.k3))
    assert between["found"] is False and between.get("title") is None
    assert s.a not in await s.space.found(query, s.k3)
    before = await s.space.get(s.a, known_as_of=_iso(s.k2))
    assert (before["found"], before["since"]) == (True, "current")
    assert [p["content"] for p in before["passages"]] == [HERONS]
    assert before["restored_since"] is False
    assert s.a in await s.space.found(query, s.k2)
    after = await s.space.get(s.a, known_as_of=_iso(s.k4))
    assert (after["found"], after["as_recorded"], after["content"]) == (True, "exact", HERONS)
    assert s.a in await s.space.found(query, s.k4)


async def test_restore_without_recorded_delete_is_marked_not_recorded(
    control_plane_url: str,
) -> None:
    # Fails when a restore's row without the delete's time hides the document, or leaves
    # it unmarked.
    s = await _story(control_plane_url)
    client = get_client()
    await client.connect()
    try:
        # The subject a build that keeps no delete time writes: the op's input.
        await audit.emit_strict(
            "knowledge.restore",
            org=s.space.org,
            namespace=s.space.ns,
            actor="process:test",
            subject={
                "org": s.space.org,
                "namespace": s.space.ns,
                "source_uri": s.d,
                "if_revision": None,
            },
        )
    finally:
        await client.disconnect()
    got = await s.space.get(s.d, known_as_of=_iso(s.k1))
    assert (got["found"], got["restored_since"]) == (True, True)
    assert _gaps(got["history_coverage"])["not_recorded"] == 1
    hits = (await s.space.search("amber wrens quarry", known_as_of=_iso(s.k1)))["results"]
    assert [h["restored_since"] for h in hits if h["source_uri"] == s.d] == [True]
    unmarked = await s.space.get(s.a, known_as_of=_iso(s.k1))
    assert unmarked["restored_since"] is False
    assert "not_recorded" not in _gaps(unmarked["history_coverage"])


async def test_moved_document_absent_before_the_move(control_plane_url: str) -> None:
    # Fails when a moved document reads at its new address for a time before the move.
    s = await _story(control_plane_url)
    there = _Space(control_plane_url, org=s.space.org, ns=s.other)
    now = await there.get(s.m)
    assert now["found"] is True and now["content"] == MOTHS
    before = await there.get(s.m, known_as_of=_iso(s.k2))
    assert before["found"] is False
    assert s.m not in await there.found("violet moths lantern", s.k2)
    # Where it was, it is deleted since: read by address, never found by meaning.
    was = await s.space.get(s.m, known_as_of=_iso(s.k2))
    assert (was["found"], was["since"]) == (True, "deleted")
    assert s.m not in await s.space.found("violet moths lantern", s.k2)


async def test_mirrored_copy_level_none(control_plane_url: str) -> None:
    # Fails when an address with no document of the namespace's own is answered from
    # anywhere else, or without saying why.
    s = await _story(control_plane_url)
    got = await s.space.get("doc://story/never-written", known_as_of=_iso(s.k2))
    assert got["found"] is False and got["title"] is None
    kind = got["history_coverage"]["kinds"][0]
    assert (kind["kind"], kind["level"], kind["reason"]) == (
        "documents",
        "none",
        "mirrored copies keep no history",
    )


async def test_access_list_checked_now(
    control_plane_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a read at a past time serves a mirrored copy, which keeps no history:
    # to a caller the copy's access list admits today, or to one it no longer admits.
    # The handlers run here as the transport runs them for a person's session, on a
    # server that requires auth, which is where a mirrored copy is served at all.
    space = _Space(control_plane_url)
    text = f"copper lanterns {uuid.uuid4().hex} hang in the east arcade"
    reader = AuthInfo(
        subject="source-owner",
        org=space.org,
        namespaces=(space.ns,),
        roles=(Role.VIEWER,),
        is_service_account=False,
        session_id=str(uuid.uuid4()),
    )
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    at = {"org": space.org, "namespace": space.ns}

    async def get(uri: str, **asked: Any) -> dict[str, Any]:
        with request_work.bind(request_work.RequestWork()):
            out = await handle_knowledge_get(KnowledgeGetInput(**at, source_uri=uri, **asked))
        return out.model_dump(mode="json")

    async def search(**asked: Any) -> list[dict[str, Any]]:
        with request_work.bind(request_work.RequestWork()):
            out = await handle_knowledge_search(
                KnowledgeSearchInput(**at, query=text, namespace_scope="this", **asked)
            )
        return [hit.model_dump(mode="json") for hit in out.results]

    async def absent_then(copy: _mirrored_copy.MirroredCopy, then: datetime) -> None:
        got = await get(copy.public_uri, known_as_of=then)
        never = await get("gdrive:never-written", known_as_of=then)
        assert got["found"] is False and got["content"] is None and got["passages"] is None
        kind = got["history_coverage"]["kinds"][0]
        assert (kind["kind"], kind["level"], kind["reason"]) == (
            "documents",
            "none",
            "mirrored copies keep no history",
        )
        # The answer of an address nothing was ever written at.
        assert {**got, "source_uri": ""} == {**never, "source_uri": ""}
        assert await search(known_as_of=then) == []

    client = get_client()
    await client.connect()
    held = current_auth_var.set(reader)
    try:
        copy = await _mirrored_copy.install(
            space.org, space.ns, text, AccessList(owner="source-owner")
        )
        then = datetime.now(UTC)
        # The list admits the caller today: the copy is read and found at the present.
        today = await get(copy.public_uri)
        assert (today["found"], today["content"]) == (True, text)
        assert [hit["source_uri"] for hit in await search()] == [copy.public_uri]
        await absent_then(copy, then)
        # The list no longer admits the caller.
        await _mirrored_copy.set_access(copy, AccessList())
        assert (await get(copy.public_uri))["found"] is False
        assert await search() == []
        await absent_then(copy, then)
    finally:
        current_auth_var.reset(held)
        try:
            await client.disconnect()
        finally:
            await pg.close_pool()


async def test_get_by_revision(control_plane_url: str) -> None:
    # Fails when a revision does not answer the passages written as it, or the current
    # revision is not the document's row.
    s = await _story(control_plane_url)
    first = await s.space.get(s.a, revision=1)
    assert (first["as_recorded"], first["since"], first["revision"]) == ("identified", "changed", 1)
    assert [p["content"] for p in first["passages"]] == [GIRAFFES]
    # The block names the ingestion's stamp as the instant used.
    used = datetime.fromisoformat(first["history_coverage"]["known_as_of"].replace("Z", "+00:00"))
    assert used == datetime.fromisoformat(first["recorded_at"].replace("Z", "+00:00"))
    current = await s.space.get(s.a, revision=2)
    assert (current["as_recorded"], current["since"], current["content"]) == (
        "exact",
        "current",
        HERONS,
    )
    deleted = await s.space.get(s.c, revision=1)
    assert (deleted["found"], deleted["since"]) == (True, "deleted")
    assert (await s.space.get(s.a, revision=9))["found"] is False


async def test_known_as_of_with_revision_refused(control_plane_url: str) -> None:
    # Fails when a request that names the document's state twice is answered.
    s = await _story(control_plane_url)
    r = await s.space.post("knowledge.get", source_uri=s.a, known_as_of=_iso(s.k1), revision=1)
    assert r.status_code == 422 and r.json()["detail"]["code"] == "AS_OF_AMBIGUOUS", r.text


async def test_include_superseded_with_a_time_refused(control_plane_url: str) -> None:
    # Fails when today's deleted row is served for a request about a past time.
    s = await _story(control_plane_url)
    for asked in ({"known_as_of": _iso(s.k1)}, {"revision": 1}):
        r = await s.space.post("knowledge.get", source_uri=s.a, include_superseded=True, **asked)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "VALIDATION_FAILED", r.text


async def test_a_future_time_and_a_world_time_are_refused(control_plane_url: str) -> None:
    # Fails when a record time that has not come, or a world time documents do not
    # have, is answered with today's state.
    s = await _story(control_plane_url)
    later = _iso(datetime.now(UTC) + timedelta(hours=1))
    for op, body in (
        ("knowledge.get", {"source_uri": s.a}),
        ("knowledge.search", {"query": "herons"}),
    ):
        r = await s.space.post(op, known_as_of=later, **body)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "KNOWN_AS_OF_IN_FUTURE"
        r = await s.space.post(op, as_of=_iso(s.k1), **body)
        assert r.status_code == 422 and r.json()["detail"]["code"] == "PAST_TIME_UNSUPPORTED"


async def test_search_across_namespaces_refused(control_plane_url: str) -> None:
    # Fails when a search at a past time reads more than the one namespace it names.
    s = await _story(control_plane_url)
    at = _iso(s.k1)
    for scope in (
        {"namespaces": [s.other]},
        {"namespace_scope": "all_mine"},
        {"order": "recent", "search_mode": "lexical"},
    ):
        r = await s.space.post("knowledge.search", query="herons", known_as_of=at, **scope)
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "PAST_TIME_UNSUPPORTED", r.text
    # An unset scope reads the namespace alone.
    out = await s.space.search("slate owls old mill", known_as_of=at)
    assert {h["namespace"] for h in out["results"]} == {s.space.ns}
    assert out["coverage"]["namespace"] == s.space.ns


async def test_inspect_lists_revisions(control_plane_url: str) -> None:
    # Fails when a listed document does not carry its ingestions, newest first, with
    # the time the earlier one was retired.
    s = await _story(control_plane_url)
    report = await s.space.call("knowledge.inspect")
    doc = next(d for d in report["listed"] if d["source_uri"] == s.a)
    newest, oldest = doc["revisions"]
    assert (newest["revision"], newest["retired_at"], newest["passages"]) == (2, None, 1)
    assert oldest["revision"] == 1 and oldest["retired_at"] is not None
    assert newest["doc_version"] > oldest["doc_version"]
    first = await s.space.get(s.a, known_as_of=_iso(s.k1))
    assert oldest["doc_version"] == first["doc_version"]
    assert oldest["recorded_at"] == first["recorded_at"]
    unchanged = next(d for d in report["listed"] if d["source_uri"] == s.b)
    assert [r["retired_at"] for r in unchanged["revisions"]] == [None]


async def test_inspect_one_document_lists_a_deleted_one(control_plane_url: str) -> None:
    # Fails when the report of one document misses a deleted one, or reads the
    # namespace's other sections for it.
    s = await _story(control_plane_url)
    report = await s.space.call("knowledge.inspect", source_uri=s.c)
    (doc,) = report["listed"]
    assert doc["source_uri"] == s.c and doc["deleted_at"] is not None
    assert [r["revision"] for r in doc["revisions"]] == [1]
    assert doc["revisions"][0]["retired_at"] is not None
    assert "documents: not read for one document" in report["skipped"]
    assert report["documents"]["live"] is None
    # The document check alone runs over one document; a deleted one has nothing in it.
    assert [(f["code"], f["count"]) for f in report["findings"]] == [
        ("anchor_broken", 0),
        ("anchor_invalid", 0),
        ("document_link_broken", 0),
        ("derived_from_gone", 0),
        ("near_duplicate_sections", 0),
        ("document_over_budget", 0),
        ("section_over_budget", 0),
    ]
    live = await s.space.call("knowledge.inspect", source_uri=s.a)
    assert live["listed"][0]["deleted_at"] is None
    assert (await s.space.call("knowledge.inspect", source_uri="doc://story/none"))["listed"] == []


async def test_knowledge_search_without_time_field_shape_unchanged(
    control_plane_url: str,
) -> None:
    # Fails when a search or a get sent with no time field carries a field of a read at
    # a past time, or answers otherwise for a null one.
    s = await _story(control_plane_url)
    plain = await s.space.search("slate owls old mill")
    nulled = await s.space.search("slate owls old mill", known_as_of=None)
    # The coverage of the present: none of the keys of a read at a past time.
    assert not {"clock", "known_as_of", "as_of", "kinds"} & set(plain["coverage"])
    assert plain.keys() == nulled.keys()
    assert plain["results"] and not any(set(_HIT_PAST) & set(h) for h in plain["results"])
    assert [h["source_uri"] for h in plain["results"]] == [
        h["source_uri"] for h in nulled["results"]
    ]
    today = await s.space.get(s.b)
    assert not set(_GET_PAST) & set(today)
    assert today == await s.space.get(s.b, known_as_of=None, revision=None)


async def test_two_live_ingestions_tie_as_the_live_read(
    control_plane_url: str, ch_client: Any
) -> None:
    # Fails when two ingestions live at the time asked are not answered as a read at a
    # past time answers them: both under the ClickHouse authority, by the document read
    # in document order then by stamp and by a search in every mode; the newer alone
    # under the Postgres authority.
    space = _Space(control_plane_url)
    uri = "doc://twice"
    await space.call("knowledge.add", source_uri=uri, content=GIRAFFES, title="t")
    await space.call("knowledge.add", source_uri=uri, content=HERONS, title="t")
    # The second add retired the first ingestion. Two live ingestions are what an add
    # of a build one release behind leaves: take the retirement back.
    ch_client.command(
        "DELETE FROM loom.chunk_supersessions WHERE org = {org:String} AND "
        "namespace = {ns:String} AND source_uri = {uri:String} "
        "SETTINGS lightweight_deletes_sync = 2",
        parameters={"org": space.org, "ns": space.ns, "uri": uri},
    )
    at = await _quiet_instant()
    # A metadata edit writes the row again and no chunk: the passages answer.
    await space.call("knowledge.update_metadata", source_uri=uri, title="edited")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10.0) as client:
        authority = (await client.get("/v1/health")).json()["storage_authority"]
    got = await space.get(uri, known_as_of=_iso(at))
    assert got["as_recorded"] == "identified" and got["title"] == "edited"
    texts = [p["content"] for p in got["passages"]]
    stamps = [p["doc_version"] for p in got["passages"]]
    if authority == "clickhouse":
        assert texts == [GIRAFFES, HERONS] and stamps == sorted(stamps)
        for mode in ("semantic", "lexical", "hybrid"):
            out = await space.search(
                "teal giraffes ochre herons", known_as_of=_iso(at), search_mode=mode
            )
            assert sorted(h["doc_version"] for h in out["results"]) == stamps, mode
    else:
        assert texts == [HERONS]
    assert got["doc_version"] == max(stamps)


def _queue_erasure(ch_client: Any, org: str, scope_type: str, value: str) -> None:
    """A ledger row of an erasure that has not run."""
    ch_client.insert(
        "loom.erasure_requests",
        [[uuid.uuid4(), org, scope_type, value, "t@x.io", "queued", 1, False, None]],
        column_names=[
            "id",
            "org",
            "scope_type",
            "scope_value",
            "requester",
            "status",
            "version",
            "purge",
            "completed_at",
        ],
    )


async def _written_twice(space: _Space, uri: str) -> datetime:
    """A document written, then written again after the instant returned."""
    await space.call("knowledge.add", source_uri=uri, content=GIRAFFES, title="first")
    at = await _quiet_instant()
    await space.call("knowledge.upsert", source_uri=uri, content=HERONS, title="second")
    return at


async def test_unfinished_erasure_hides_the_document(
    control_plane_url: str, ch_client: Any
) -> None:
    # Fails when a read at a past time returns a document an erasure that has not
    # finished may cover.
    space = _Space(control_plane_url)
    uri = "doc://fenced"
    at = await _written_twice(space, uri)
    assert (await space.get(uri, known_as_of=_iso(at)))["found"] is True
    assert uri in await space.found("teal giraffes north ridge", at)
    _queue_erasure(ch_client, space.org, "namespace", space.ns)
    hidden = await space.get(uri, known_as_of=_iso(at))
    assert hidden["found"] is False and hidden.get("passages") is None
    assert "todays" not in _gaps(hidden["history_coverage"])  # uncounted
    assert await space.found("teal giraffes north ridge", at) == []
    assert (await space.get(uri, revision=1))["found"] is False
    # The exact answer is fenced too.
    later = _iso(datetime.now(UTC))
    assert (await space.get(uri, known_as_of=later))["found"] is False


@pytest.mark.parametrize("scope_type", ["namespace", "user_id"])
@pytest.mark.parametrize("purge", [False, True])
async def test_erased_document_never_returned(
    control_plane_url: str, mint_test_token: Any, scope_type: str, purge: bool
) -> None:
    # Fails when a read at a time before an erasure returns a passage, the title or a
    # count of the erased document, or a report lists a revision of it.
    space = _Space(control_plane_url)
    uri = "doc://erased"
    user = f"u-{uuid.uuid4().hex[:6]}"
    token = mint_test_token(org=space.org, namespaces=[space.ns], read_user_id=user)
    headers = {"Authorization": f"Bearer {token}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=180.0) as client:

        async def call(op: str, **body: Any) -> dict[str, Any]:
            payload = {"org": space.org, "namespace": space.ns, **body}
            r = await past_rate_limit(
                lambda: client.post(f"/v1/{op}", json=payload, headers=headers)
            )
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:400]}"
            return dict(r.json())

        await call("knowledge.add", source_uri=uri, content=GIRAFFES, title="first")
        at = await _quiet_instant()
        await call("knowledge.upsert", source_uri=uri, content=HERONS, title="second")
        value = space.ns if scope_type == "namespace" else user
        erased = await client.post(
            "/v1/erasure.request",
            json={
                "org": space.org,
                "scope_type": scope_type,
                "scope_value": value,
                "requester": "t@x.io",
                "purge": purge,
            },
        )
        assert erased.status_code == 200 and erased.json()["status"] == "completed", erased.text
        for asked in ({"known_as_of": _iso(at)}, {"revision": 1}, {"revision": 2}):
            got = await call("knowledge.get", source_uri=uri, **asked)
            assert got["found"] is False, got
            assert got.get("title") is None and got.get("passages") is None
            assert "todays" not in _gaps(got["history_coverage"])
        found = await call("knowledge.search", query="teal giraffes ridge", known_as_of=_iso(at))
        assert found["results"] == []
        assert "todays" not in _gaps(found["coverage"])
        report = await call("knowledge.inspect", source_uri=uri)
        assert [d.get("revisions") or [] for d in report["listed"]] in ([], [[]])


async def test_audit_window_older_than_k_lists_retention_window(
    control_plane_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a time older than the audit retention window is answered as complete:
    # a restore after it may have left the log.
    space = _Space(control_plane_url)
    await space.call("knowledge.add", source_uri="doc://kept", content=OWLS, title="o")
    old = past_time._Asked.at(datetime.now(UTC) - timedelta(days=3))
    client = get_client()
    await client.connect()
    try:
        within = await past_time._coverage(space.org, space.ns, old, past_time._Found())
        monkeypatch.setattr(settings, "retention_audit_log_days", 2)
        beyond = await past_time._coverage(space.org, space.ns, old, past_time._Found())
    finally:
        await client.disconnect()
    assert "retention_window" not in [g.reason for g in within.gaps]
    assert "retention_window" in [g.reason for g in beyond.gaps]
    # The namespace's ingestions start after the time asked.
    assert "before_retained_history" in [g.reason for g in beyond.gaps]
    assert beyond.kinds[0].retained_from is not None


async def _deleted(space: _Space, uri: str) -> tuple[datetime, datetime]:
    """A document written and deleted: an instant before the delete and one after it."""
    await space.call("knowledge.add", source_uri=uri, content=GIRAFFES, title="g")
    before = await _quiet_instant()
    await space.call("knowledge.delete", source_uri=uri)
    return before, await _quiet_instant()


def _restore_rows(ch_client: Any, space: _Space) -> list[dict[str, Any]]:
    rows = ch_client.query(
        "SELECT subject FROM loom.audit_log WHERE org = {org:String}"
        " AND namespace = {ns:String} AND event_type = 'knowledge.restore' ORDER BY ts",
        parameters={"org": space.org, "ns": space.ns},
    ).result_rows
    return [json.loads(r[0]) for r in rows]


async def test_failed_restore_record_restores_nothing(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a restore whose record cannot be written brings the document back.
    space = _Space(control_plane_url)
    uri = "doc://unrecorded"
    await _deleted(space, uri)

    async def refused(*_a: object, **_k: object) -> str:
        raise RuntimeError("audit log down")

    monkeypatch.setattr(audit, "emit_strict", refused)
    client = get_client()
    await client.connect()
    try:
        with pytest.raises(Exception) as raised:
            await restore_app.handle_knowledge_restore(
                KnowledgeRestoreInput(org=space.org, namespace=space.ns, source_uri=uri)
            )
    finally:
        await client.disconnect()
    assert getattr(raised.value, "status_code", None) == 503, raised.value
    assert "call knowledge.restore again" in str(raised.value)
    assert (await space.get(uri))["found"] is False
    assert (await space.get(uri, include_superseded=True))["superseded"] is True
    assert _restore_rows(ch_client, space) == []


async def test_restore_record_precedes_the_write(
    control_plane_url: str, ch_client: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Fails when a restore writes before its record is stored: the record is read back
    # at the restore's first write.
    space = _Space(control_plane_url)
    uri = "doc://recorded-first"
    before, _after = await _deleted(space, uri)
    seen: list[list[dict[str, Any]]] = []
    unretire = chunk_writes.unretire

    async def first_write(*args: Any, **kwargs: Any) -> None:
        seen.append(_restore_rows(ch_client, space))
        await unretire(*args, **kwargs)

    monkeypatch.setattr(chunk_writes, "unretire", first_write)
    client = get_client()
    await client.connect()
    try:
        out = await restore_app.handle_knowledge_restore(
            KnowledgeRestoreInput(org=space.org, namespace=space.ns, source_uri=uri)
        )
    finally:
        await client.disconnect()
    assert out.restored is True
    ((record,),) = seen
    assert record["source_uri"] == uri and record["revision"] == 1
    deleted_at = datetime.fromisoformat(record["deleted_at"])
    assert before < deleted_at.replace(tzinfo=UTC) + timedelta(seconds=1)
    restored = await space.get(uri, include_superseded=True)
    assert record["restored_version"] > record_bound_ns(before)
    assert restored["found"] is True and restored["superseded"] is False
    # One row for the call.
    assert _restore_rows(ch_client, space) == [record]


async def test_restored_delete_in_the_second_asked_is_flagged(
    control_plane_url: str, ch_client: Any
) -> None:
    # Fails when a read in the very second of a delete that a restore undid since
    # answers the document absent without flagging the second: the restore removed the
    # retirement rows that second is counted from.
    space = _Space(control_plane_url)
    uri = "doc://restored-in-second"
    before, _after = await _deleted(space, uri)
    assert (await space.call("knowledge.restore", source_uri=uri))["restored"] is True
    (record,) = _restore_rows(ch_client, space)
    deleted_at = datetime.fromisoformat(record["deleted_at"]).replace(tzinfo=UTC)
    in_second = deleted_at + timedelta(milliseconds=1)
    got = await space.get(uri, known_as_of=_iso(in_second))
    assert got["found"] is False and got.get("passages") is None
    assert _gaps(got["history_coverage"])["below_precision"] == 1
    found = await space.search("teal giraffes north ridge", known_as_of=_iso(in_second))
    assert found["results"] == []
    assert _gaps(found["coverage"])["below_precision"] == 1
    # A second the delete is not in is not flagged.
    earlier = await space.get(uri, known_as_of=_iso(before))
    assert earlier["found"] is True
    assert "below_precision" not in _gaps(earlier["history_coverage"])
    assert uri in await space.found("teal giraffes north ridge", before)


class _Killed(BaseException):
    """The process stopped: no handler of the call runs after it."""


@pytest.mark.parametrize("killed_after", ["record", "unretire", "row"])
async def test_a_killed_restore_is_never_live_unmarked(
    control_plane_url: str, monkeypatch: pytest.MonkeyPatch, killed_after: str
) -> None:
    # Fails when a restore stopped after any of its statements leaves a read at a time
    # inside the delete's interval returning the document, before or after the restore
    # is called again.
    space = _Space(control_plane_url)
    uri = "doc://killed"
    _before, inside = await _deleted(space, uri)

    async def absent() -> None:
        got = await space.get(uri, known_as_of=_iso(inside))
        assert got["found"] is False, (killed_after, got)
        assert await space.found("teal giraffes north ridge", inside) == []

    unretire, insert_one = chunk_writes.unretire, documents_repo.insert_one

    async def stop(*_a: object, **_k: object) -> None:
        raise _Killed

    async def then_stop(write: Any, *args: Any, **kwargs: Any) -> None:
        await write(*args, **kwargs)
        raise _Killed

    async def no_undo(*_a: object, **_k: object) -> None:
        return None  # a stopped process takes nothing back

    with monkeypatch.context() as patched:
        patched.setattr(restore_app, "_undo_after_failure", no_undo)
        if killed_after == "record":
            patched.setattr(chunk_writes, "unretire", stop)
        elif killed_after == "unretire":
            patched.setattr(chunk_writes, "unretire", lambda *a, **k: then_stop(unretire, *a, **k))
        else:
            patched.setattr(
                documents_repo, "insert_one", lambda *a, **k: then_stop(insert_one, *a, **k)
            )
        client = get_client()
        await client.connect()
        try:
            with pytest.raises(_Killed):
                await restore_app.handle_knowledge_restore(
                    KnowledgeRestoreInput(org=space.org, namespace=space.ns, source_uri=uri)
                )
        finally:
            await client.disconnect()
    await absent()
    await _next_second()
    again = await space.call("knowledge.restore", source_uri=uri)
    assert again["reason"] in ("", "live"), again
    await absent()
    assert (await space.get(uri))["found"] is True


async def test_writes_during_past_time_searches(control_plane_url: str) -> None:
    # Fails when a search at a fixed time returns a passage stamped after it, or answers
    # differently while documents are written.
    space = _Space(control_plane_url)
    for n in range(4):
        await space.call(
            "knowledge.add", source_uri=f"doc://kept/{n}", content=f"{GIRAFFES} Herd {n}."
        )
    at = await _quiet_instant()
    bound = record_bound_ns(at)
    first = await space.search("teal giraffes north ridge", known_as_of=_iso(at), top_k=10)
    assert len(first["results"]) == 4
    expected = [(h["source_uri"], h["doc_version"], h["content"]) for h in first["results"]]
    writes = 200
    done = asyncio.Event()

    async def write(n: int) -> None:
        # Half are new documents and half rewrite one the search returns.
        uri = f"doc://kept/{n // 2 % 4}" if n % 2 else f"doc://new/{n}"
        await space.call("knowledge.upsert", source_uri=uri, content=f"{GIRAFFES} Later {n}.")

    async def writer() -> None:
        try:
            for start in range(0, writes, 8):
                await asyncio.gather(*(write(n) for n in range(start, start + 8)))
        finally:
            done.set()

    task = asyncio.create_task(writer())
    answers = 0
    try:
        while not done.is_set():
            out = await space.search("teal giraffes north ridge", known_as_of=_iso(at), top_k=10)
            assert all(h["doc_version"] <= bound for h in out["results"])
            got = [(h["source_uri"], h["doc_version"], h["content"]) for h in out["results"]]
            assert got == expected
            answers += 1
    finally:
        await task
    assert answers >= 1
    last = await space.search("teal giraffes north ridge", known_as_of=_iso(at), top_k=10)
    assert [(h["source_uri"], h["doc_version"], h["content"]) for h in last["results"]] == expected
    assert {h["since"] for h in last["results"]} == {"changed"}
