"""bodies="unit" reads each body under the row its hit names (the session the row was
WRITTEN in, not the caller's), a shared row from its copy in loom.shared, and leaves a
record its own text; it says when a body could not be fetched and which call reads the
rest."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

import server.memory.store as repo
from server.core.hashing import served_content_sha256, served_row_value, sha256_value
from server.memory.api.models_search import _MemorySearchHit
from server.memory.app.search.payload import _expand_unit_bodies
from server.memory.domain.use_guidance import guidance_for_row

CLIP = "x" * 1200


def _hit(key: str, session_id: str = "", excerpt: str = CLIP) -> _MemorySearchHit:
    return _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=excerpt,
        distance=0.2,
        similarity=0.8,
        session_id=session_id,
    )


def _input(**kw):
    base = dict(
        org="o",
        namespace="n",
        agent="*",
        user_id="-",
        session_id="-",
        bodies="unit",
        body_budget_tokens=4000,
    )
    base.update(kw)
    return SimpleNamespace(**base)


@pytest.mark.asyncio
async def test_body_is_read_under_the_hit_session_and_missing_bodies_are_flagged(monkeypatch):
    calls: list[tuple[str, list[str]]] = []
    store = {
        ("chunk-1", "k1"): "the whole first body",
        ("-", "k3"): "a body under the caller's session",
    }

    async def fake_get_many(identity, keys, **_):
        calls.append((identity.session_id, list(keys)))
        return [
            SimpleNamespace(memory_key=k, value=store[(identity.session_id, k)], sensitivity="")
            for k in keys
            if (identity.session_id, k) in store
        ]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    hits = [_hit("k1", session_id="chunk-1"), _hit("k2", session_id="chunk-2"), _hit("k3")]
    returned, elided, tokens = await _expand_unit_bodies(hits, _input())

    assert sorted(calls) == [("-", ["k3"]), ("chunk-1", ["k1"]), ("chunk-2", ["k2"])]
    assert hits[0].content_excerpt == "the whole first body" and hits[0].body_truncated is False
    assert hits[2].content_excerpt == "a body under the caller's session"
    # k2 was written under a session no row answered for: the clip stays, and
    # the hit SAYS so instead of passing the clip off as the body.
    assert hits[1].content_excerpt == CLIP and hits[1].body_truncated is True
    assert hits[1].next == 'memory.get(namespace="n", memory_key="k2")'
    assert (returned, elided) == (2, 1) and tokens > 0


@pytest.mark.asyncio
async def test_a_body_from_another_namespace_names_it_in_next(monkeypatch):
    async def fake_get_many(identity, keys, **_):
        return [SimpleNamespace(memory_key="big", value="y" * 4000, sensitivity="")]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    unread, over = _hit("gone", session_id="s1"), _hit("big", session_id="s2")
    unread.namespace = over.namespace = "other"
    unread._row_identity, over._row_identity = ("writer", "u2", "s1"), ("writer", "-", "s2")
    assert await _expand_unit_bodies([unread, over], _input(body_budget_tokens=200)) == (0, 2, 0)
    assert unread.next == (
        'memory.get(namespace="other", memory_key="gone", agent="writer", user_id="u2",'
        ' session_id="s1")'
    )
    assert over.next == (
        'memory.get(namespace="other", memory_key="big", agent="writer", session_id="s2")'
    )


@pytest.mark.asyncio
async def test_short_excerpt_without_a_body_is_not_flagged(monkeypatch):
    async def fake_get_many(identity, keys, **_):
        return []

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    h = _hit("k9", excerpt="short value, already whole")
    returned, elided, _ = await _expand_unit_bodies([h], _input())
    assert (returned, elided) == (0, 0) and h.body_truncated is False


@pytest.mark.asyncio
async def test_a_high_row_is_never_a_search_body(monkeypatch):
    # The body read leaves 'high' rows out before it picks one per key: the newest row of
    # the key may be another identity's 'high' one.
    # Without the flag the fake answers the high row, so the test fails if the read stops
    # asking (a TypeError would be swallowed by the body read's own except).
    async def fake_get_many(identity, keys, *, scope, exclude_high_sensitivity=False):
        high = SimpleNamespace(memory_key="k1", value="vault token", sensitivity="high")
        return [] if exclude_high_sensitivity else [high]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    h = _hit("k1")
    await _expand_unit_bodies([h], _input())
    assert h.content_excerpt == CLIP and "vault" not in h.content_excerpt


@pytest.mark.asyncio
async def test_two_writers_of_one_key_in_one_session_each_get_their_own_body(monkeypatch):
    # Each hit is read under the row it names, so neither writer's body hides the other's.
    bodies = {("a", "u1", "s1"): "the first user's body", ("a", "u2", "s1"): "the second's"}
    reads = []

    async def fake_get_many(identity, keys, **_):
        who = (identity.agent, identity.user_id, identity.session_id)
        reads.append(who)
        return [SimpleNamespace(memory_key="k", value=bodies[who], sensitivity="")]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    hits = [_hit("k", session_id="s1"), _hit("k", session_id="s1")]
    hits[0]._row_identity, hits[1]._row_identity = ("a", "u1", "s1"), ("a", "u2", "s1")
    returned, elided, _ = await _expand_unit_bodies(hits, _input())
    assert sorted(reads) == sorted(bodies)
    assert [h.content_excerpt for h in hits] == ["the first user's body", "the second's"]
    assert (returned, elided) == (2, 0)


@pytest.mark.asyncio
async def test_an_own_user_read_never_serves_another_users_body(monkeypatch):
    from server.identity.domain.read_scope import ReadFilters
    from server.memory.app.search import payload

    # The store answers a read only for the user its scope allows.
    async def fake_get_many(identity, keys, *, scope, **_):
        if scope.user_id != identity.user_id:
            return []
        return [SimpleNamespace(memory_key=k, value="u2's body", sensitivity="") for k in keys]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    only_u1 = ReadFilters(scope="own_user", user_id="u1", session_id=None)
    monkeypatch.setattr(payload, "request_scope", lambda: only_u1)
    h = _hit("k", session_id="s1")
    h._row_identity = ("a", "u2", "s1")
    await _expand_unit_bodies([h], _input())
    assert h.content_excerpt == CLIP and h.body_truncated is True


@pytest.mark.asyncio
async def test_a_shared_row_is_served_its_copy_not_the_callers_row_of_its_key(monkeypatch):
    # A promoted row's copy is in loom.shared. Its key's rows in loom.memory are other rows,
    # here the caller's own, so the copy is read there by key.
    from server.memory.store import shared as shared_repo

    reads, copy_reads = [], []

    async def fake_get_many(identity, keys, **_):
        reads.append(((identity.agent, identity.user_id, identity.session_id), list(keys)))
        if identity.agent != "a":
            return []
        return [SimpleNamespace(memory_key="k", value="the caller's row", sensitivity="")]

    async def fake_shared_values(org, namespace, keys):
        copy_reads.append((namespace, list(keys)))
        return {"k": (json.dumps("the promoted value"), 4)} if "k" in keys else {}

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    own = _hit("k", session_id="-", excerpt="the caller's clip")
    shared = _hit("k", session_id="-", excerpt="the promoted text (#k)")
    demoted = _hit("gone", session_id="-")
    own._row_identity = ("a", "-", "-")
    shared._row_identity = demoted._row_identity = ("_shared", "-", "-")
    counts = await _expand_unit_bodies([own, shared, demoted], _input(agent="a"))
    assert (shared.content_excerpt, shared.body_truncated, shared.next) == (
        "the promoted value",
        False,
        "",
    )
    # no copy read: the clip stays, marked at the write-time limit, and no call reads it
    assert (demoted.content_excerpt, demoted.body_truncated, demoted.next) == (CLIP, True, "")
    assert own.content_excerpt == "the caller's row" and own.body_truncated is False
    assert reads == [(("a", "-", "-"), ["k"])] and copy_reads == [("n", ["gone", "k"])]
    assert counts == (2, 1, len("the caller's row") // 4 + len("the promoted value") // 4)


@pytest.mark.asyncio
async def test_a_shared_row_over_the_budget_keeps_its_clip_and_names_a_larger_budget(
    monkeypatch,
):
    # memory.get reads no copy in loom.shared: the call that reads the rest is this search
    # with more budget, as for a governed definition.
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT
    from server.memory.store import shared as shared_repo

    async def fake_get_many(identity, keys, **_):
        return [SimpleNamespace(memory_key=k, value="another row", sensitivity="") for k in keys]

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps({"steps": "s" * 4000}), 1) for k in keys}

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    h = _hit("runbook", session_id="-")
    h._row_identity = ("_shared", "-", "-")
    counts = await _expand_unit_bodies([h], _input(body_budget_tokens=200))
    assert (h.content_excerpt, h.body_truncated, h.next) == (CLIP, True, LARGER_BUDGET_NEXT)
    assert counts == (0, 1, 0)


@pytest.mark.asyncio
async def test_a_shared_row_over_the_largest_budget_names_no_call(monkeypatch):
    # No allowed body_budget_tokens holds a 32,500-token value, so a larger budget reads
    # none: not a copy, and not a governed definition, which carries its value whole.
    from server.memory.api.models_search import SEARCH_BODY_BUDGET_MAX
    from server.memory.domain.excerpt import build_excerpt
    from server.memory.store import shared as shared_repo

    big = "s" * (SEARCH_BODY_BUDGET_MAX * 4 + 2000)

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps(big), 1) for k in keys}

    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    copy, governed = _hit("runbook", session_id="-"), _hit("term", session_id="-", excerpt=big)
    copy._row_identity = governed._row_identity = ("_shared", "-", "-")
    governed.governed = True
    budget = _input(body_budget_tokens=SEARCH_BODY_BUDGET_MAX)
    counts = await _expand_unit_bodies([copy, governed], budget)
    assert (copy.content_excerpt, copy.body_truncated, copy.next) == (CLIP, True, "")
    assert (governed.content_excerpt, governed.body_truncated, governed.next) == (
        build_excerpt(big),
        True,
        "",
    )
    assert counts == (0, 2, 0)


@pytest.mark.asyncio
async def test_a_shared_row_the_largest_budget_does_not_reach_names_no_call(monkeypatch):
    # At the largest budget the 10,000-token fact served first is read, and the 25,000-token
    # copy and governed definition after it no longer fit: a larger budget reads them no more
    # than this one does.
    from server.memory.domain.excerpt import build_excerpt
    from server.memory.store import shared as shared_repo

    async def fake_get_many(identity, keys, **_):
        return [SimpleNamespace(memory_key=k, value="f" * 40_000, sensitivity="") for k in keys]

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps("s" * 100_000), 1) for k in keys}

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    fact, copy = _hit("fact", session_id="s1"), _hit("runbook", session_id="-")
    governed = _hit("term", session_id="-", excerpt="g" * 100_000)
    copy._row_identity = governed._row_identity = ("_shared", "-", "-")
    governed.governed = True
    counts = await _expand_unit_bodies([fact, copy, governed], _input())
    assert (fact.content_excerpt, fact.body_truncated) == (CLIP, True)
    assert fact.next == 'memory.get(namespace="n", memory_key="fact")'
    assert (copy.content_excerpt, copy.body_truncated, copy.next) == (CLIP, True, "")
    assert (governed.content_excerpt, governed.body_truncated, governed.next) == (
        build_excerpt("g" * 100_000),
        True,
        "",
    )
    assert counts == (0, 3, 0)


@pytest.mark.asyncio
async def test_shared_rows_of_one_key_in_two_namespaces_each_get_their_own_copy(monkeypatch):
    from server.memory.store import shared as shared_repo

    async def fake_get_many(identity, keys, **_):
        return [SimpleNamespace(memory_key=k, value="another row", sensitivity="") for k in keys]

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps(f"the copy in {namespace}"), 1) for k in keys}

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    here, there = _hit("k", session_id="-"), _hit("k", session_id="-")
    here.namespace, there.namespace = "n", "other"
    here._row_identity = there._row_identity = ("_shared", "-", "-")
    counts = await _expand_unit_bodies([here, there], _input())
    assert [h.content_excerpt for h in (here, there)] == ["the copy in n", "the copy in other"]
    assert counts[:2] == (2, 0)


@pytest.mark.asyncio
async def test_a_structured_copy_is_served_as_json_and_one_that_does_not_decode_is_not(
    monkeypatch,
):
    from server.memory.store import shared as shared_repo

    value = {"term": "café", "steps": [1, 2]}

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps(value) if k == "good" else "{not json", 1) for k in keys}

    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    # one namespace: the copy that does not decode costs the other one nothing
    good, bad = _hit("good", session_id="-"), _hit("bad", session_id="-")
    good._row_identity = bad._row_identity = ("_shared", "-", "-")
    counts = await _expand_unit_bodies([good, bad], _input())
    served = json.dumps(value, ensure_ascii=False)
    assert (good.content_excerpt, good.body_truncated) == (served, False)
    assert (bad.content_excerpt, bad.body_truncated, bad.next) == (CLIP, True, "")
    assert counts == (1, 1, len(served) // 4)


@pytest.mark.asyncio
async def test_a_copy_holding_a_high_shape_past_the_clip_is_not_served(monkeypatch):
    # loom.shared holds no label: the copy is read as a passage is, by its text.
    from server.memory.store import shared as shared_repo

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps({"notes": "x" * 1300, "password": "hunter2xyz"}), 1) for k in keys}

    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    h = _hit("runbook", session_id="-")
    h._row_identity = ("_shared", "-", "-")
    counts = await _expand_unit_bodies([h], _input())
    assert (h.content_excerpt, h.body_truncated, h.next) == (CLIP, True, "")
    assert "hunter2xyz" not in h.content_excerpt
    assert counts == (0, 1, 0)


@pytest.mark.parametrize(
    "copy",
    [
        {"api_key": "a1B2" * 750},  # a keyed secret longer than a raw-text pair is read
        'config: {"password": "hunter2xyz"}',  # a string holding a JSON fragment
    ],
    ids=["keyed_secret", "json_fragment"],
)
@pytest.mark.asyncio
async def test_a_copy_is_read_both_as_text_and_as_a_stored_value(monkeypatch, copy):
    # Each reader sees a shape the other misses, so a copy that either reads as high keeps
    # its clip.
    from server.memory.store import shared as shared_repo

    async def fake_shared_values(org, namespace, keys):
        return {k: (json.dumps(copy), 1) for k in keys}

    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    h = _hit("runbook", session_id="-")
    h._row_identity = ("_shared", "-", "-")
    counts = await _expand_unit_bodies([h], _input())
    assert (h.content_excerpt, h.body_truncated, h.next) == (CLIP, True, "")
    assert counts == (0, 1, 0)


def _scanned_copies(monkeypatch, copies: dict[str, str]) -> list[int]:
    """Serve `copies` (key -> JSON text) from loom.shared and record the length of each
    text the high-shape scan reads, once per text, whichever of its two readers reads it.
    Neither reader may read a text twice, so the record bounds both."""
    import server.memory.app.search.payload as payload
    from server.memory.store import shared as shared_repo

    scanned: list[int] = []
    read: dict[str, list[str]] = {"raw": [], "decoded": []}  # each reader's texts, by reference

    def spying(name, reader):
        def spy(text):
            assert all(t is not text for t in read[name])
            if all(t is not text for texts in read.values() for t in texts):
                scanned.append(len(text))
            read[name].append(text)
            return reader(text)

        return spy

    async def fake_shared_values(org, namespace, keys):
        return {k: (copies[k], 1) for k in keys}

    monkeypatch.setattr(payload, "reads_high", spying("raw", payload.reads_high))
    monkeypatch.setattr(payload, "value_reads_high", spying("decoded", payload.value_reads_high))
    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    return scanned


def _shared_hits(*keys: str) -> list[_MemorySearchHit]:
    hits = [_hit(k, session_id="-") for k in keys]
    for h in hits:
        h._row_identity = ("_shared", "-", "-")
    return hits


@pytest.mark.asyncio
async def test_a_copy_is_scanned_only_where_a_fill_places_it_and_a_high_one_takes_its_room(
    monkeypatch,
):
    from server.memory.api.models_search import SEARCH_BODY_BUDGET_MAX
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT

    secret = json.dumps({"notes": "x" * 40_000, "password": "hunter2xyz"})  # 10,009 tokens
    scanned = _scanned_copies(
        monkeypatch,
        {
            "huge": json.dumps("h" * (SEARCH_BODY_BUDGET_MAX * 4 + 4000)),
            "secret": secret,
            "clean": json.dumps("c" * 40_000),
            "late": json.dumps("l" * 60_000),
        },
    )
    hits = _shared_hits("huge", "secret", "clean", "late")
    counts = await _expand_unit_bodies(hits, _input(body_budget_tokens=200))
    # At the largest budget the huge copy is never placed, so never scanned; the high copy
    # takes its 10,009 tokens, the clean one 10,000, and the 15,000-token late copy no
    # longer fits, so it is not scanned either.
    assert scanned == [len(secret), 40_000]
    assert [h.next for h in hits] == ["", "", LARGER_BUDGET_NEXT, ""]
    assert all((h.content_excerpt, h.body_truncated) == (CLIP, True) for h in hits)
    assert counts == (0, 4, 0)


@pytest.mark.asyncio
async def test_a_high_copy_takes_its_room_in_the_budget(monkeypatch):
    # The high copy is placed, scanned and left its clip; the clean copy after it no longer
    # fits the 4,000 tokens it left, and the largest budget serves it.
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT

    secret = json.dumps({"notes": "x" * 8_000, "password": "hunter2xyz"})  # 2,009 tokens
    scanned = _scanned_copies(monkeypatch, {"secret": secret, "clean": json.dumps("c" * 12_000)})
    high, clean = _shared_hits("secret", "clean")
    counts = await _expand_unit_bodies([high, clean], _input())
    assert scanned == [len(secret), 12_000]
    assert (high.content_excerpt, high.body_truncated, high.next) == (CLIP, True, "")
    assert (clean.content_excerpt, clean.body_truncated, clean.next) == (
        CLIP,
        True,
        LARGER_BUDGET_NEXT,
    )
    assert counts == (0, 2, 0)


@pytest.mark.asyncio
async def test_the_scan_that_names_next_never_costs_a_copy_its_body(monkeypatch):
    # At 4,000 tokens no high copy fits, so the spend scans only the clean copy and serves
    # it; the run that names `next` then scans only the high copy it places.
    secret = json.dumps({"notes": "x" * 100_000, "password": "hunter2xyz"})
    scanned = _scanned_copies(
        monkeypatch,
        {"s1": secret, "s2": secret, "s3": secret, "clean": json.dumps("c" * 10_000)},
    )
    *highs, clean = _shared_hits("s1", "s2", "s3", "clean")
    counts = await _expand_unit_bodies([*highs, clean], _input())
    assert scanned == [10_000, len(secret)]
    assert (clean.content_excerpt, clean.body_truncated) == ("c" * 10_000, False)
    assert [(h.content_excerpt, h.body_truncated, h.next) for h in highs] == [(CLIP, True, "")] * 3
    assert counts == (1, 3, 2_500)


@pytest.mark.asyncio
async def test_a_search_taking_no_budget_scans_no_copy_for_a_hint(monkeypatch):
    # search.query takes no body_budget_tokens, so a copy its budget cuts is not scanned
    # for a larger budget it would not name; memory.search scans the same copy to name it.
    from server.memory.domain.cut_mark import LARGER_BUDGET_NEXT

    scanned = _scanned_copies(monkeypatch, {"clean": json.dumps("c" * 40_000)})
    (queried,) = _shared_hits("clean")
    taking_none = _input(body_budget_tokens=200)
    taking_none._no_larger_budget = True
    counts = await _expand_unit_bodies([queried], taking_none)
    assert scanned == []
    assert (queried.content_excerpt, queried.body_truncated, queried.next) == (CLIP, True, "")
    assert counts == (0, 1, 0)
    (searched,) = _shared_hits("clean")
    await _expand_unit_bodies([searched], _input(body_budget_tokens=200))
    assert scanned == [40_000] and searched.next == LARGER_BUDGET_NEXT


@pytest.mark.asyncio
async def test_a_failed_copy_read_leaves_the_shared_row_its_clip(monkeypatch):
    # A body read never fails a search: the other hits keep their bodies, and the response
    # says the step served fewer bodies.
    from server.memory.store import shared as shared_repo
    from server.observability import degradations

    async def fake_get_many(identity, keys, **_):
        return [
            SimpleNamespace(memory_key=k, value="the fact's body", sensitivity="") for k in keys
        ]

    async def fake_shared_values(org, namespace, keys):
        raise RuntimeError("loom.shared unreachable")

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    fact, shared = _hit("fact", session_id="s1"), _hit("runbook", session_id="-")
    shared._row_identity = ("_shared", "-", "-")
    degradations.begin()
    counts = await _expand_unit_bodies([fact, shared], _input())
    assert fact.content_excerpt == "the fact's body"
    assert (shared.content_excerpt, shared.body_truncated, shared.next) == (CLIP, True, "")
    assert counts == (1, 1, len("the fact's body") // 4)
    assert degradations.current() == ["memory.search: unit_bodies_unread (RuntimeError)"]


@pytest.mark.asyncio
async def test_a_record_keeps_the_text_read_from_its_own_row(monkeypatch):
    # A record is a row of loom.memory_records keyed by its parent fact, or by
    # `record:<schema>:<id>`: a read of that key in loom.memory answers with the fact. The
    # records leg renders the record from its own row with no length clip, so a long one is
    # not served short either.
    reads = []

    async def fake_get_many(identity, keys, **_):
        reads.append(list(keys))
        return [
            SimpleNamespace(memory_key=k, value="the parent fact", sensitivity="") for k in keys
        ]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    short_text = "invoice record for invoice/42: total=12"
    long_text = "invoice record: notes=" + "n" * 1500
    record = _hit("invoice/42", session_id="s2", excerpt=short_text)
    long_record = _hit("record:invoice:r2", session_id="s2", excerpt=long_text)
    record.source = long_record.source = "record"
    counts = await _expand_unit_bodies([record, long_record], _input(session_id="s1"))
    assert (record.content_excerpt, record.body_truncated, record.next) == (short_text, False, "")
    assert (long_record.content_excerpt, long_record.body_truncated, long_record.next) == (
        long_text,
        False,
        "",
    )
    assert reads == [] and counts == (0, 0, 0)


def _reviewed(digest: str):
    return guidance_for_row(
        {
            "status": "active",
            "requires_review": False,
            "verified_by": "human:reviewer",
            "content_sha256": digest,
            "verified_sha256": digest,
        },
        source_state="not_applicable",
        code_state="not_applicable",
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("body", ["reviewed text", "replacement text"])
@pytest.mark.parametrize("tier", [False, True])
async def test_unit_body_keeps_approval_only_for_reviewed_content(monkeypatch, body, tier):
    hit = _hit("k", excerpt="reviewed text")
    if tier:
        hit._row_version = 42
        hit.score_components["recent_first"] = 1.0
    else:
        hit.version = 42
    digest = served_content_sha256("reviewed text")
    hit._guidance_content_sha256 = digest
    hit._guidance_head_version = 42
    hit.use_guidance = _reviewed(digest)
    assert hit.use_guidance.next_step == "follow_if_applicable"

    async def fake_get_many(identity, keys, **kwargs):
        return [SimpleNamespace(memory_key="k", value=body, version=42)]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    await _expand_unit_bodies([hit], _input())
    assert hit.content_excerpt == body
    assert (hit.use_guidance is not None) == (body == "reviewed text")


@pytest.mark.asyncio
async def test_a_body_row_is_compared_by_the_hash_it_stores(monkeypatch):
    # The head read gives guidance the hash the row stores, so the body row is compared by
    # the same column: a value whose decoded form hashes otherwise is still that revision.
    stored = "a" * 64
    hit = _hit("k", excerpt="clip")
    hit.version = 7
    hit._guidance_content_sha256, hit._guidance_head_version = stored, 7
    hit.use_guidance = _reviewed(stored)

    async def fake_get_many(identity, keys, **kwargs):
        return [SimpleNamespace(memory_key="k", value={"n": 1}, version=7, content_sha256=stored)]

    monkeypatch.setattr(repo, "get_many_by_keys", fake_get_many)
    await _expand_unit_bodies([hit], _input())
    assert hit.content_excerpt == '{"n": 1}' and hit.use_guidance is not None


@pytest.mark.asyncio
@pytest.mark.parametrize(("version", "kept"), [(3, True), (4, False)])
async def test_a_shared_copy_keeps_its_guidance_only_at_the_head_it_was_built_on(
    monkeypatch, version, kept
):
    from server.memory.store import shared as shared_repo

    stored = json.dumps({"b": 1, "a": "café"})  # as written: keys unsorted, an escape
    # the digest `shared.guidance_heads` gives guidance for this row
    head_digest = sha256_value(served_row_value({"value": stored}))

    async def fake_shared_values(org, namespace, keys):
        return {k: (stored, version) for k in keys}

    monkeypatch.setattr(shared_repo, "shared_values", fake_shared_values)
    hit = _hit("runbook", session_id="-")
    hit._row_identity = ("_shared", "-", "-")
    hit._guidance_content_sha256, hit._guidance_head_version = head_digest, 3
    hit.use_guidance = _reviewed(head_digest)
    await _expand_unit_bodies([hit], _input())
    assert hit.content_excerpt == '{"b": 1, "a": "café"}'
    assert (hit.use_guidance is not None) == kept


@pytest.mark.asyncio
async def test_a_governed_hit_keeps_its_guidance_with_no_second_read(monkeypatch):
    # A governed hit carried its whole value from the term leg: no body is read here, so
    # there is no other revision to compare and its guidance stays.
    from server.memory.store import shared as shared_repo

    async def no_read(*_a, **_k):
        raise AssertionError("a governed hit reads no body")

    monkeypatch.setattr(repo, "get_many_by_keys", no_read)
    monkeypatch.setattr(shared_repo, "shared_values", no_read)
    hit = _hit("term", session_id="-", excerpt="the admin's definition")
    hit._row_identity = ("_shared", "-", "-")
    hit.governed = True
    hit.use_guidance = guidance_for_row({"status": "active", "source_class": "user"})
    step = hit.use_guidance.next_step
    counts = await _expand_unit_bodies([hit], _input())
    assert (hit.content_excerpt, hit.body_truncated) == ("the admin's definition", False)
    assert hit.use_guidance is not None and hit.use_guidance.next_step == step
    assert counts[:2] == (1, 0)
