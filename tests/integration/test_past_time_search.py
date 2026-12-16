"""memory.search, search.query and memory.ask at a past record time or about a world
time, against the server, a ClickHouse the run started and the fake embedder and model.

A test writes versions with stamps of its own choosing straight into `loom.memory` (the
history view copies them into the version mirror), or through memory.set when the
stored vector matters, then searches through the wire.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import minted_identity
from tests.integration.test_past_time_get import (
    AGENT,
    _ledger_row,
    _ledger_version,
    _now,
    _post,
    _put,
    _register,
    _wire,
    admin,  # noqa: F401 — the fixture of an org admin's client, used by name
)
from tests.unit.test_memory_search_service import StubCH, _q
from tests.unit.test_past_time_search import _as_of

pytestmark = pytest.mark.usefixtures("ch_target_required")

# Only a hit of a search at another time carries these.
PAST_HIT_FIELDS = {
    "matched_on",
    "recorded_at",
    "actor",
    "valid_from",
    "valid_to",
    "valid_basis",
    "since",
    "status_dated",
    "withheld",
}
OPS = ("memory.search", "memory.ask", "search.query")
NOT_SEARCHED = "this search does not read this kind at a past time"


@pytest.fixture
def me(mint_test_token: Any) -> dict[str, str]:
    return minted_identity(mint_test_token, "past-search")


@pytest.fixture
async def client(control_plane_url: str, me: dict[str, str]) -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient(
        base_url=control_plane_url,
        headers={"Authorization": f"Bearer {me['token']}"},
        timeout=60,
    ) as c:
        yield c


def _body(me: dict[str, str], op: str, query: str, **fields: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"org": me["org"], "namespace": me["namespace"], "query": query}
    if op != "search.query":
        body["agent"] = AGENT
    return {**body, **_wire(fields)}


async def _call(
    client: httpx.AsyncClient, me: dict[str, str], op: str, query: str, **fields: Any
) -> httpx.Response:
    return await client.post(f"/v1/{op}", json=_body(me, op, query, **fields))


async def _search(
    client: httpx.AsyncClient, me: dict[str, str], query: str, **fields: Any
) -> dict[str, Any]:
    r = await _call(client, me, "memory.search", query, **fields)
    assert r.status_code == 200, r.text
    return dict(r.json())


def _hits(op: str, out: dict[str, Any]) -> list[dict[str, Any]]:
    return list(out["memory"]["results"] if op == "search.query" else out["results"])


def _keys(out: dict[str, Any]) -> list[str]:
    return [h["memory_key"] for h in out["results"]]


async def _set(client: httpx.AsyncClient, me: dict[str, str], key: str, text: str) -> int:
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    r = await _post(client, "memory.set", {**body, "memory_key": key, "value": text})
    assert r.status_code == 200, r.text
    return int(r.json()["version"])


def _just_after(version: int) -> datetime:
    """The first microsecond at which a key holds `version`."""
    return datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=version // 1000 + 1)


# ---------------------------------------------------------------- what is found


async def test_search_at_k_never_returns_later_text(client, me, ch_client) -> None:
    """A key edited after K is found by the words of its old text and returns the old
    text; the words of the new text find nothing."""
    now = _now()
    v1 = _put(ch_client, me, "plan", "the launch ships on Tuesday from Berlin", now - _h(3))
    _put(
        ch_client,
        me,
        "plan",
        "the rollout moved to Friday in Lisbon",
        now - _h(1),
        created_at=now - _h(3),
        actor="human:second-writer",
    )
    k = now - _h(2)
    out = await _search(client, me, "launch Tuesday Berlin", known_as_of=k)
    assert _keys(out) == ["plan"]
    hit = out["results"][0]
    assert "Tuesday from Berlin" in hit["content_excerpt"] and "Lisbon" not in str(out)
    assert (hit["version"], hit["actor"], hit["since"]) == (v1, "human:first-writer", "changed")
    assert hit["superseded_at"] is not None and hit["withheld"] is None
    later = await _search(client, me, "rollout Friday Lisbon", known_as_of=k)
    assert later["results"] == [] and later["abstain"] is True
    assert later["abstain_code"] == "no_match" and "Lisbon" not in str(later)


def _h(hours: float) -> timedelta:
    return timedelta(hours=hours)


async def test_unchanged_text_matched_by_vector(client, me) -> None:
    """A key whose text is unchanged since K is matched by its stored vector, and the
    hit's fields are those of the version."""
    version = await _set(client, me, "stable", "the staging cluster runs in Frankfurt")
    await asyncio.sleep(1)
    out = await _search(client, me, "the staging cluster runs in Frankfurt", known_as_of=_now())
    assert _keys(out) == ["stable"]
    hit = out["results"][0]
    assert (hit["matched_on"], hit["since"], hit["version"]) == ("vector", "current", version)
    assert hit["distance"] < 0.5 and hit["similarity"] > 0.5
    assert PAST_HIT_FIELDS <= set(hit) and hit["namespace"] == me["namespace"]
    only = await _search(client, me, "staging cluster", known_as_of=_now(), search_mode="semantic")
    assert [h["matched_on"] for h in only["results"]] == ["vector"]


async def test_changed_text_matched_on_words(client, me) -> None:
    """A key whose text changed since K has no vector of its old text: the words of
    the old text match it, and every field of the hit is the old version's."""
    v1 = await _set(client, me, "moved", "the staging cluster runs in Frankfurt")
    v2 = await _set(client, me, "moved", "the staging cluster moved to Dublin")
    assert v2 > v1
    out = await _search(client, me, "staging cluster Frankfurt", known_as_of=_just_after(v1))
    assert _keys(out) == ["moved"]
    hit = out["results"][0]
    assert (hit["matched_on"], hit["since"], hit["version"]) == ("words", "changed", v1)
    assert "Frankfurt" in hit["content_excerpt"] and "Dublin" not in str(out)
    # The vector leg alone cannot return the old text, and never returns the new one.
    meaning = await _search(
        client, me, "staging cluster", known_as_of=_just_after(v1), search_mode="semantic"
    )
    assert meaning["results"] == [] and "Dublin" not in str(meaning)


async def test_deleted_since_not_found_by_meaning(client, me, ch_client) -> None:
    """A key deleted since K is not returned by a search, also after the key was
    written again."""
    now = _now()
    k = now - _h(2)
    _put(ch_client, me, "gone", "the retired runbook for the Osaka office", now - _h(3))
    _put(ch_client, me, "kept", "the current runbook for the Osaka office", now - _h(3))
    assert sorted(_keys(await _search(client, me, "runbook Osaka", known_as_of=k))) == [
        "gone",
        "kept",
    ]
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    r = await _post(client, "memory.delete", {**body, "memory_key": "gone"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    out = await _search(client, me, "runbook Osaka", known_as_of=k)
    assert _keys(out) == ["kept"] and "retired" not in str(out)
    await _set(client, me, "gone", "a new text under the old key")
    again = await _search(client, me, "runbook Osaka", known_as_of=k)
    assert _keys(again) == ["kept"] and "retired" not in str(again)


async def test_redacted_and_anonymized_never_hit(client, me, ch_client) -> None:
    """A key with a redacted version or an anonymizing expiry at or above the version
    held at K is not a hit, by words or by meaning."""
    now = _now()
    t1, t2 = now - _h(6), now - _h(2)
    _put(ch_client, me, "anon", "a private note about the Osaka office", t1)
    _put(
        ch_client,
        me,
        "anon",
        "",
        t2,
        created_at=t1,
        redacted_at=t2,
        redaction_reason="expired:anonymize",
    )
    _put(ch_client, me, "red", "", t1, redacted_at=t1, redaction_reason="pii")
    _put(ch_client, me, "open", "a public note about the Osaka office", t1)
    out = await _search(client, me, "note Osaka office", known_as_of=now - _h(4))
    assert _keys(out) == ["open"] and "private" not in str(out)


async def test_high_key_never_hit(client, me, ch_client) -> None:
    """A key that is `high` in any version is not a hit, also at a time before the
    label."""
    now = _now()
    t1, t2 = now - _h(4), now - _h(2)
    _put(ch_client, me, "vault", "the vault opens with the Osaka passphrase", t1)
    _put(
        ch_client,
        me,
        "vault",
        "the vault opens with the Osaka passphrase",
        t2,
        created_at=t1,
        sensitivity="high",
    )
    for k in (t1 + timedelta(minutes=30), t2 + timedelta(minutes=30)):
        out = await _search(client, me, "vault Osaka passphrase", known_as_of=k)
        assert out["results"] == [] and "passphrase" not in str(out["results"]), out


async def test_summary_rows_excluded(client, me, ch_client) -> None:
    """A row a consolidation wrote from several rows is not a hit."""
    now = _now()
    _put(
        ch_client,
        me,
        "merged",
        "a digest of the Osaka office notes",
        now - _h(3),
        tags=["consolidated"],
    )
    _put(ch_client, me, "single", "one of the Osaka office notes", now - _h(3))
    out = await _search(client, me, "Osaka office notes", known_as_of=now - _h(2))
    assert _keys(out) == ["single"] and "digest" not in str(out)


async def test_refused_text_withheld(client, me) -> None:
    """A text its writer deleted is not returned by a search of the past of another key
    that held it: the hit carries no text and says why."""
    secret = f"the vault code is tangerine-{uuid.uuid4().hex[:8]}"
    copy_version = await _set(client, me, "copy", secret)
    await _set(client, me, "copy", "replaced")
    await _set(client, me, "original", secret)
    k = _just_after(copy_version)
    served = await _search(client, me, "vault code tangerine", known_as_of=k)
    assert _keys(served) == ["copy"] and secret in served["results"][0]["content_excerpt"]
    body = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    r = await _post(client, "memory.delete", {**body, "memory_key": "original"})
    assert r.status_code == 200 and r.json()["tombstoned"] is True, r.text
    for op in OPS:
        r = await _call(client, me, op, "vault code tangerine", known_as_of=k)
        assert r.status_code == 200, r.text
        out = r.json()
        assert secret not in str(out), op
        assert _hits(op, out), op
        for hit in _hits(op, out):
            assert (hit["withheld"], hit["content_excerpt"]) == ("refused", ""), (op, hit)
        if op == "memory.ask":
            # No hit has a text to answer from: an abstention, and no model is called.
            assert (out["source"], out["abstain"], out["answer"]) == ("abstained", True, "")
            assert out["synth_model"] == "" and out["memory_keys"] == ["copy"]


# ---------------------------------------------------------------- filters and the rule


async def test_filters_judge_the_version_of_then(client, me, ch_client) -> None:
    """A tag and a type filter judge the version held at K, not today's row."""
    now = _now()
    t1, t2 = now - _h(4), now - _h(1)
    text = "the deploy checklist for the Osaka office"
    _put(ch_client, me, "k", text, t1, tags=["ops"], memory_type="semantic")
    _put(ch_client, me, "k", text, t2, created_at=t1, tags=["legal"], memory_type="procedural")
    k = now - _h(2)
    then = await _search(client, me, "deploy checklist", known_as_of=k, tags=["ops"])
    assert _keys(then) == ["k"] and then["results"][0]["memory_type"] == "semantic"
    assert (await _search(client, me, "deploy checklist", known_as_of=k, tags=["legal"]))[
        "results"
    ] == []
    typed = await _search(client, me, "deploy checklist", known_as_of=k, memory_type="procedural")
    assert typed["results"] == []
    typed = await _search(client, me, "deploy checklist", known_as_of=k, memory_type="semantic")
    assert _keys(typed) == ["k"]


async def test_status_is_judged_at_k_not_today(client, me, ch_client) -> None:
    """A key retired after K is a hit at K and a key retired before K is not, whichever
    field names the record time; after both retirements neither is a hit. Fails when
    the search judges today's status, or serves a version in a status it does not
    serve today."""
    now = _now()
    t0 = now - _h(6)
    text = "the Osaka office badge policy"
    _put(ch_client, me, "kept", f"{text} for visitors", t0)
    for key, retired in (("retired-after", now - _h(1)), ("retired-before", now - _h(4))):
        _put(ch_client, me, key, f"{text} for {key}", t0)
        _put(ch_client, me, key, f"{text} for {key}", retired, created_at=t0, status="superseded")
    k = now - _h(2)
    for at in ({"known_as_of": k}, {"as_of": k, "as_of_basis": "knowledge_time"}):
        out = await _search(client, me, text, **at)
        assert sorted(_keys(out)) == ["kept", "retired-after"], (at, out["results"])
        assert all(h["source"] == "fact" for h in out["results"])
    asked = await _search(client, me, text, known_as_of=k, include_superseded=True)
    assert sorted(_keys(asked)) == ["kept", "retired-after", "retired-before"]
    later = await _search(client, me, text, known_as_of=now - _h(0.5))
    assert _keys(later) == ["kept"], later["results"]


async def test_unfiltered_search_leaves_out_the_types_it_leaves_out_today(
    client, me, ch_client
) -> None:
    """With no type filter a search at another time leaves out the types a search with
    no time field leaves out."""
    now = _now()
    t = now - _h(3)
    _put(ch_client, me, "fact", "the Osaka office opens at nine", t)
    _put(ch_client, me, "replay", "the Osaka office session replay", t, memory_type="episodic")
    _put(ch_client, me, "thought", "the Osaka office reflection", t, memory_type="reflection")
    out = await _search(client, me, "Osaka office", known_as_of=now - _h(2))
    assert _keys(out) == ["fact"]
    asked = await _search(
        client, me, "Osaka office", known_as_of=now - _h(2), memory_type="reflection"
    )
    assert _keys(asked) == ["thought"]


async def test_world_time_keeps_only_hits_that_apply(client, me, ch_client) -> None:
    """About a world time a hit is a version that applied then: one whose validity
    starts later or ended earlier is left out."""
    now = _now()
    base = now - timedelta(days=10)
    v = now - timedelta(days=5)
    text = "the Osaka office price list"
    _put(ch_client, me, "held", f"{text} of the spring", base, valid_at=base)
    _put(ch_client, me, "later", f"{text} of the autumn", base, valid_at=now - timedelta(days=1))
    _put(
        ch_client,
        me,
        "ended",
        f"{text} of the winter",
        base,
        valid_at=base,
        valid_to=now - timedelta(days=8),
    )
    out = await _search(client, me, "Osaka price list", as_of=v)
    assert _keys(out) == ["held"], out["results"]
    cov = out["coverage"]
    assert cov["clock"] == "world" or cov["as_of"] is not None
    assert "autumn" not in str(out["results"]) and "winter" not in str(out["results"])


async def test_stated_dates_only_drops_fallbacks(client, me, ch_client) -> None:
    """`stated_dates_only` leaves out a hit dated by a fallback and counts it."""
    now = _now()
    base = now - _h(6)
    _put(
        ch_client, me, "stated", "the Osaka office lease, dated by its writer", base, valid_at=base
    )
    _put(ch_client, me, "undated", "the Osaka office lease, dated by its first write", base)
    both = await _search(client, me, "Osaka office lease", as_of=now)
    assert sorted(_keys(both)) == ["stated", "undated"]
    only = await _search(client, me, "Osaka office lease", as_of=now, stated_dates_only=True)
    assert _keys(only) == ["stated"]
    assert {"kind": "memory", "reason": "date_not_stated", "count": 1} in only["coverage"]["gaps"]


async def test_cut_is_named_when_candidates_ran_out(client, me, ch_client) -> None:
    """When the candidates run out before the hits asked for and more may match, the
    block lists `cut` and is not complete."""
    now = _now()
    base = now - timedelta(days=10)
    # More candidates than one leg returns, none of which applied at the world time.
    for i in range(200):
        _put(
            ch_client,
            me,
            f"ended-{i:03d}",
            f"the Osaka office price list number {i}",
            base,
            valid_at=base,
            valid_to=now - timedelta(days=8),
        )
    out = await _search(client, me, "Osaka office price list", as_of=now - timedelta(days=5))
    assert out["results"] == []
    cov = out["coverage"]
    assert cov["complete"] is False
    assert "cut" in {g["reason"] for g in cov["gaps"]}, cov["gaps"]


async def test_since_ignores_touch_and_reemit_on_a_hit(client, me, ch_client) -> None:
    """A later version with the same text (a touch, a re-emit) leaves `since` at
    `current`: only a change of text is a change."""
    now = _now()
    t1 = now - _h(4)
    text = "the Osaka office opens at nine"
    _put(ch_client, me, "k", text, t1)
    _put(ch_client, me, "k", text, now - _h(1), created_at=t1)
    out = await _search(client, me, "Osaka office opens", known_as_of=now - _h(2))
    assert _keys(out) == ["k"] and out["results"][0]["since"] == "current"


async def test_a_key_many_sessions_wrote_leaves_room_for_another_key(client, me, ch_client) -> None:
    """Six sessions wrote one key, each later one with fewer of the query's words, and
    another key holds one of them, so it ranks last of seven. A search for four rows at
    a past record time serves three of the first key, its newest among them in the
    third's place, and the other key. Fails when the rows of one key are not capped:
    the first key then holds all four places."""
    now = _now()
    words = ["Osaka", "office", "harbour", "gate", "badge", "locker", "printer"]
    for n in range(1, 7):
        _put(
            ch_client,
            me,
            "site",
            "site note " + " ".join(words[: 8 - n]),
            now - _h(3),
            session_id=f"s{n}",
            memory_id=str(uuid.uuid4()),
            valid_at=now - timedelta(days=10 - n),
        )
    _put(ch_client, me, "kitchen", "the kitchen has a printer", now - _h(3))
    out = await _search(client, me, " ".join(words), known_as_of=now - _h(2), top_k=4, explain=True)
    assert [(h["memory_key"], h["session_id"]) for h in out["results"]] == [
        ("site", "s1"),
        ("site", "s2"),
        ("site", "s6"),
        ("kitchen", "-"),
    ]
    scores = [h["rank_score"] for h in out["results"]]
    assert scores == sorted(scores, reverse=True), out["results"]
    newest = out["results"][2]
    assert newest["score_components"]["newest_of_key"] == 1.0, newest
    assert newest["score_components"]["rank_score"] == newest["rank_score"], newest
    assert newest["score_components"]["newest_of_key_lift"] > 0, newest
    assert all("newest_of_key" not in h["score_components"] for h in out["results"][:2])
    assert out["candidates_total"] == 7 and out["coverage"]["complete"] is True, out


async def test_a_key_that_fills_the_judged_candidates_is_served_short_and_cut(
    client, me, ch_client
) -> None:
    """A search for five rows at a record time judges its 25 best-ranked candidates.
    While 23 sessions of one key outrank three other keys, two of those are judged and
    the block is full: three rows of the key and two other keys. With 25 sessions every
    judged candidate is of the one key: the block holds its three rows, and the
    coverage lists `cut`, because candidates stayed unjudged."""
    now = _now()

    def site(n: int) -> None:
        _put(
            ch_client,
            me,
            "site",
            f"the Osaka harbour office, desk {n}",
            now - _h(3),
            session_id=f"s{n:02d}",
            memory_id=str(uuid.uuid4()),
            valid_at=now - timedelta(days=40 - n),
        )

    for n in range(1, 24):
        site(n)
    for word in ("Osaka", "harbour", "office"):
        _put(ch_client, me, f"other-{word.lower()}", f"a note that names {word}", now - _h(3))
    asked = {"known_as_of": now - _h(2), "top_k": 5}
    full = await _search(client, me, "Osaka harbour office", **asked)
    assert [k == "site" for k in _keys(full)] == [True, True, True, False, False], full["results"]
    assert full["candidates_total"] == 26 and full["coverage"]["complete"] is True, full
    site(24)
    site(25)
    short = await _search(client, me, "Osaka harbour office", **asked)
    assert _keys(short) == ["site", "site", "site"], short["results"]
    assert short["candidates_total"] == 28, short
    assert "cut" in {g["reason"] for g in short["coverage"]["gaps"]}, short["coverage"]


# ---------------------------------------------------------------- one namespace, one ranking


async def test_a_namespace_that_shares_nothing_names_shared_exact(client, me, ch_client) -> None:
    """A search at another time reads the namespace's shared copies: in a namespace that
    shares none it names `shared` at level `exact`, undated, with no gap for it
    (tests/integration/test_past_time_shared.py holds the copies it returns)."""
    now = _now()
    _put(ch_client, me, "k", "the Osaka office opens at nine", now - _h(3))
    out = await _search(client, me, "Osaka office", known_as_of=now - _h(2))
    kinds = {k["kind"]: k for k in out["coverage"]["kinds"]}
    assert (kinds["shared"]["level"], kinds["shared"]["reason"]) == ("exact", None)
    assert kinds["shared"]["retained_from"] is None
    assert kinds["memory"]["level"] == "exact"
    assert not [g for g in out["coverage"]["gaps"] if g["kind"] == "shared"]
    assert all(h["source"] == "fact" for h in out["results"])


async def test_user_dash_reads_every_users_keys_as_todays_search_does(client, me) -> None:
    """`user_id: "-"` names no user, with a time field as without one: the search reads
    the keys under no user and the keys under a user, the rows a search of today
    returns for it. Fails when a search at another time reads `-` as a user's name: it
    then returns the key under no user alone."""
    scope = {"org": me["org"], "namespace": me["namespace"], "agent": AGENT}
    written = {}
    for key, user, text in (
        ("nobody", None, "the Osaka office opens at nine"),
        ("somebody", "u1", "the Osaka warehouse closes at six on Fridays"),
    ):
        body = {**scope, "memory_key": key, "value": text} | ({"user_id": user} if user else {})
        r = await _post(client, "memory.set", body)
        assert r.status_code == 200, r.text
        written[key] = int(r.json()["version"])
    k = _just_after(max(written.values()))

    def rows(out: dict[str, Any]) -> list[tuple[str, str, int]]:
        return sorted((h["memory_key"], h["user_id"], h["version"]) for h in out["results"])

    both = [("nobody", "-", written["nobody"]), ("somebody", "u1", written["somebody"])]
    today = await _search(client, me, "Osaka office", user_id="-", auto_touch=False)
    then = await _search(client, me, "Osaka office", user_id="-", known_as_of=k)
    assert rows(then) == rows(today) == both
    # A user's name is a filter in each: `-` above left no key out because it is none.
    today = await _search(client, me, "Osaka office", user_id="u1", auto_touch=False)
    then = await _search(client, me, "Osaka office", user_id="u1", known_as_of=k)
    assert rows(then) == rows(today) == both[1:]


@pytest.mark.parametrize("op", OPS)
async def test_one_namespace_required_with_time_field(client, me, op: str) -> None:
    """`all_mine` is refused beside a time field on each op."""
    r = await _call(
        client, me, op, "anything", known_as_of=_now() - _h(1), namespace_scope="all_mine"
    )
    assert r.status_code == 422, r.text
    error = r.json()["detail"]
    assert error["code"] == "PAST_TIME_UNSUPPORTED" and "namespace_scope" in error["message"]


async def test_unified_search_reads_the_addressed_namespace_only(
    client, me, mint_test_token, ch_client
) -> None:
    """search.query with a time field and no scope reads the addressed namespace only,
    although the caller reads a second one holding a match, and the sentence says so."""
    now = _now()
    other = f"{me['namespace']}-b"
    token = mint_test_token(
        subject="past-search-two", org=me["org"], namespaces=[me["namespace"], other]
    )
    _put(ch_client, me, "here", "the Osaka office opens at nine", now - _h(3))
    there = {**me, "namespace": other}
    _put(ch_client, there, "there", "the Osaka office closes at five", now - _h(3))
    r = await client.post(
        "/v1/search.query",
        json=_body(me, "search.query", "Osaka office", known_as_of=now - _h(2)),
        headers={"Authorization": f"Bearer {token}"},
    )
    assert r.status_code == 200, r.text
    out = r.json()
    assert [h["memory_key"] for h in out["memory"]["results"]] == ["here"]
    assert "closes at five" not in str(out)
    assert out["memory"]["namespaces_searched"] == [me["namespace"]]
    assert "Only this namespace was searched." in out["coverage"]["summary"]
    assert out["coverage"]["namespace"] == me["namespace"]


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("page", "p-123"),
        ("legs", ["sessions"]),
        ("bodies", "unit"),
        ("entity_filter", ["Osaka"]),
        ("category", "ops"),
        ("quality_filter", True),
        ("min_similarity", 0.4),
        ("min_body_chars", 10),
        ("source_span_chars", 200),
    ],
)
async def test_unsupported_options_refused_with_time_field(
    client, me, field: str, value: Any
) -> None:
    """An option a search at another time cannot honour exactly is refused beside a
    time field, by name."""
    r = await _call(
        client, me, "memory.search", "anything", known_as_of=_now() - _h(1), **{field: value}
    )
    assert r.status_code == 422, r.text
    error = r.json()["detail"]
    assert error["code"] == "PAST_TIME_UNSUPPORTED" and field in error["message"], error


@pytest.mark.parametrize("field", ["known_as_of", "as_of"])
async def test_search_trace_refuses_time_fields(client, me, field: str) -> None:
    """memory.search_trace scores today's vectors: a time field is refused."""
    r = await _call(client, me, "memory.search_trace", "anything", **{field: _now() - _h(1)})
    assert r.status_code == 422, r.text
    assert r.json()["detail"]["code"] == "PAST_TIME_UNSUPPORTED"


async def test_unified_search_runs_memory_only_and_names_the_rest(client, me, ch_client) -> None:
    """search.query with a time field returns memory hits and shared copies alone and
    names every other kind it returns today at level `none`."""
    now = _now()
    _put(ch_client, me, "k", "the Osaka office opens at nine", now - _h(3))
    r = await _call(client, me, "search.query", "Osaka office", known_as_of=now - _h(2))
    assert r.status_code == 200, r.text
    out = r.json()
    assert [h["memory_key"] for h in out["memory"]["results"]] == ["k"]
    assert "coverage" not in out["memory"]
    kinds = {k["kind"]: (k["level"], k["reason"]) for k in out["coverage"]["kinds"]}
    assert kinds.pop("memory") == ("exact", None)
    assert kinds.pop("shared") == ("exact", None)
    left_out = ("documents", "conversations", "tracker")
    assert kinds == {kind: ("none", NOT_SEARCHED) for kind in left_out}
    for section in ("knowledge", "conversations", "tracker"):
        assert out.get(section, {}).get("results", []) == [], section


# ---------------------------------------------------------------- ask


async def test_ask_context_only_from_as_of_set(client, me, ch_client) -> None:
    """The answer is written from the hits of the search at K: the fake model echoes
    its prompt, which holds the text of then and no text recorded after K. It names the
    version of the cited key it was written from, the one a run reports as relied on."""
    now = _now()
    t1 = now - _h(3)
    then = _put(ch_client, me, "plan", "the launch ships on Tuesday from Berlin", t1)
    _put(ch_client, me, "plan", "the rollout moved to Friday in Lisbon", now - _h(1), created_at=t1)
    _put(ch_client, me, "new", "the launch party is in Madrid", now - _h(1))
    r = await _call(client, me, "memory.ask", "when does the launch ship", known_as_of=now - _h(2))
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["source"] == "synthesized" and out["memory_keys"] == ["plan"]
    assert then > 0 and out["memory_key_versions"] == [str(then)]
    assert "Tuesday from Berlin" in out["answer"]
    assert "Lisbon" not in str(out) and "Madrid" not in str(out)
    assert out["coverage"]["todays"] == ["ranking", "vectors", "access"]
    assert out["llm_cache"] is False and out["llm_cache_hits"] == 0


async def test_ask_abstains_when_no_record(client, me, ch_client) -> None:
    """With nothing recorded at K the answer abstains and no model is called."""
    now = _now()
    _put(ch_client, me, "late", "the launch ships on Tuesday from Berlin", now - _h(1))
    r = await _call(client, me, "memory.ask", "when does the launch ship", known_as_of=now - _h(2))
    assert r.status_code == 200, r.text
    out = r.json()
    assert (out["source"], out["abstain"], out["results"]) == ("abstained", True, [])
    assert out["synth_model"] == "" and "Berlin" not in str(out)
    assert out["coverage"]["namespace"] == me["namespace"]


async def test_ask_writes_no_precedent_and_reads_no_cache(client, me, ch_client) -> None:
    """An answer for another time is written anew each time and leaves no precedent."""
    now = _now()
    _put(ch_client, me, "plan", "the launch ships on Tuesday from Berlin", now - _h(3))
    fields = {"known_as_of": now - _h(2), "llm_cache": True}
    for _ in range(2):
        r = await _call(client, me, "memory.ask", "when does the launch ship", **fields)
        assert r.status_code == 200, r.text
        assert r.json()["llm_cache_hits"] == 0 and r.json()["llm_cache"] is False
    await asyncio.sleep(1.5)  # a deferred write of the request would have been sent by now
    held = ch_client.query(
        "SELECT count() FROM loom.memory FINAL WHERE org = {org:String} AND memory_key != 'plan'",
        parameters={"org": me["org"]},
    ).result_rows[0][0]
    assert held == 0


# ---------------------------------------------------------------- the two clocks


async def test_basis_knowledge_time_equals_known_as_of(client, me, ch_client) -> None:
    """`as_of` with `as_of_basis: knowledge_time` is `known_as_of`: the same hits and
    the same block."""
    now = _now()
    t1 = now - _h(3)
    _put(ch_client, me, "plan", "the launch ships on Tuesday from Berlin", t1)
    _put(ch_client, me, "plan", "the rollout moved to Friday in Lisbon", now - _h(1), created_at=t1)
    k = now - _h(2)
    a = await _search(client, me, "launch Tuesday", known_as_of=k)
    b = await _search(client, me, "launch Tuesday", as_of=k, as_of_basis="knowledge_time")
    assert a["results"] == b["results"] and _keys(a) == ["plan"]
    assert a["coverage"] == b["coverage"]


async def test_known_as_of_with_basis_refused(client, me) -> None:
    """`known_as_of` beside `as_of_basis` is refused: the basis names the clock of
    `as_of` alone."""
    k = _now() - _h(1)
    r = await _call(
        client, me, "memory.search", "x", known_as_of=k, as_of=k, as_of_basis="knowledge_time"
    )
    assert r.status_code == 422, r.text


async def test_todays_named_and_complete_unaffected(client, me, ch_client) -> None:
    """The block names what is today's (the ranking, the vectors, the access check), and
    naming it leaves a settled answer complete."""
    now = _now()
    _put(ch_client, me, "k", "the Osaka office opens at nine", now - _h(3))
    out = await _search(client, me, "Osaka office", known_as_of=now - _h(2))
    cov = out["coverage"]
    assert cov["todays"] == ["ranking", "vectors", "access"]
    assert cov["complete"] is True and cov["gaps"] == []
    assert "Ranking and vectors are today's." in cov["summary"]
    assert out["retrieval_plan"] == "past_time"


async def test_search_without_time_field_shape_unchanged(client, me) -> None:
    """A search with no time field answers as it did: no `coverage`, and no hit field
    of a search at another time."""
    await _set(client, me, "k", "the Osaka office opens at nine")
    for op in OPS:
        r = await _call(client, me, op, "Osaka office opens at nine", namespace_scope="this")
        assert r.status_code == 200, r.text
        out = r.json()
        assert "coverage" not in out, op
        hits = _hits(op, out)
        assert hits, op
        assert not PAST_HIT_FIELDS & set(hits[0]), op


# ---------------------------------------------------------------- the vector leg's plan


def _distance_read(ch: Any, sql: str, params: dict[str, Any]) -> list[str]:
    """The steps of the plan of `sql` that read vectors for its distance order: the
    shortlist ordered on the stored codes, then the full vectors of the shortlist."""
    plan = [
        str(row[0]).lstrip(" \u2502\u251c\u2514\u2500")
        for row in ch.query(f"EXPLAIN {sql}", parameters=params).result_rows
    ]
    steps = [
        line
        for line in plan
        if "quantized shortlist" in line or line.startswith(("JoinLazy", "LazilyRead"))
    ]
    for line in plan:
        if line.startswith("Lazily read columns:") and "embedding" in line.split(": ")[1]:
            steps.append("full vectors read for the shortlist alone")
    return steps


async def test_vector_leg_keeps_its_distance_read(ch_client) -> None:
    """The plan of the vector leg keeps the read the fact leg of a search with no time
    field has for its distance order: a shortlist ordered on the stored codes, then the
    full vectors of the shortlist alone. Fails when the semi-join on the set searched,
    or another change to the statement, makes the plan read every vector."""
    from server.core.vectors import patch_parts
    from server.core.vectors.quantized_setting import set_quantized_codes_supported
    from server.memory.app.retrieval import vector_search
    from server.memory.store import past_time_search as store

    class _NoPatchParts(StubCH):
        async def query_all(self, sql: str, params: Any = None) -> Any:
            if "system.parts" in sql:
                return [{"patch_parts": 0}]
            return await super().query_all(sql, params)

    # A server that does not know the setting has no codes-first read in either leg.
    known = bool(
        ch_client.query(
            "SELECT count() FROM system.settings WHERE name = 'vector_search_use_quantized_codes'"
        ).result_rows[0][0]
    )
    patch_parts.reset()
    set_quantized_codes_supported(known)
    try:
        ch = _NoPatchParts()
        q = _q(execution_planes=["fact"])
        await vector_search(q, ch=ch)
        today = next(
            (sql, params)
            for sql, params in ch.query_all_calls
            if "FROM loom.memory_embeddings AS e FINAL" in sql
        )
        sql, params = store.vector_leg(
            _as_of(), q.org, q.namespace, q.embedding_model, q.query_vec, 60
        )
        then = (sql + await store.codes_settings(60, ch), params)
    finally:
        set_quantized_codes_supported(None)
        patch_parts.reset()
    present = _distance_read(ch_client, *today)
    assert _distance_read(ch_client, *then) == present
    if known:
        assert present == [
            "JoinLazyColumnsStep",
            "Limit (quantized shortlist limit)",
            "Sorting (quantized shortlist sort)",
            "LazilyReadFromMergeTree",
            "full vectors read for the shortlist alone",
        ]
        # A statement that loses it: with a second sort key the plan sorts every vector.
        lost = then[0].replace("ORDER BY value_distance ASC", "ORDER BY value_distance ASC, 1")
        assert lost != then[0] and _distance_read(ch_client, lost, then[1]) == []


# ---------------------------------------------------------------- guards


async def test_no_touch_no_credit_no_cache(client, me, ch_client) -> None:
    """A search at another time touches no row: no insert into the memory, vector or
    usage tables under the request's tag, and the recall count is unchanged. It leaves
    the receipt of its hit."""
    now = _now()
    _put(ch_client, me, "k", "the Osaka office opens at nine", now - _h(3))
    r = await _call(client, me, "memory.search", "Osaka office", known_as_of=now - _h(2))
    assert r.status_code == 200 and _keys(r.json()) == ["k"], r.text
    assert r.json()["next_page"] == ""
    request_id = r.headers["X-Request-Id"]
    await asyncio.sleep(1.5)  # a deferred write of the request would have been sent by now
    ch_client.command("SYSTEM FLUSH LOGS query_log")
    logged = ch_client.query(
        "SELECT query_kind, query FROM system.query_log WHERE type = 'QueryFinish'"
        " AND position(log_comment, {rid:String}) > 0",
        parameters={"rid": request_id},
    ).result_rows
    assert logged, "the request's statements are tagged with its id"
    writes = [
        q
        for kind, q in logged
        if kind == "Insert"
        and any(
            t in q
            for t in (
                "loom.memory ",
                "loom.memory_embeddings",
                "loom.memory_usage",
                "loom.search_pages",
                "loom.precedents",
            )
        )
    ]
    assert writes == []
    counts = ch_client.query(
        "SELECT count(), max(recall_count) FROM loom.memory WHERE org = {org:String}",
        parameters={"org": me["org"]},
    ).result_rows[0]
    assert tuple(counts) == (1, 0)
    usage = ch_client.query(
        "SELECT count() FROM loom.memory_usage_events WHERE org = {org:String}",
        parameters={"org": me["org"]},
    ).result_rows[0][0]
    assert usage == 0


@pytest.mark.parametrize("scope_type", ["user_id", "namespace"])
async def test_search_during_running_erasure_drops_scope(
    client, me, ch_client, scope_type: str
) -> None:
    """While an erasure that may reach the rows is unfinished a search drops them: a
    namespace erasure empties the answer, a user erasure drops the user's hits."""
    now = _now()
    k = now - _h(2)
    t = now - _h(3)
    _put(ch_client, me, "theirs", "the Osaka office note being erased", t, user_id="alice")
    _put(ch_client, me, "other", "the Osaka office note of someone else", t)
    wide = {"user_id": "*", "known_as_of": k}
    assert sorted(_keys(await _search(client, me, "Osaka office note", **wide))) == [
        "other",
        "theirs",
    ]
    value = "alice" if scope_type == "user_id" else me["namespace"]
    erasure_id = _ledger_row(ch_client, me, scope_type, value, "in_progress")
    try:
        for op in OPS:
            r = await _call(client, me, op, "Osaka office note", **wide)
            assert r.status_code == 200, r.text
            out = r.json()
            keys = [h["memory_key"] for h in _hits(op, out)]
            assert keys == (["other"] if scope_type == "user_id" else []), (op, keys)
            assert "being erased" not in str(out), op
            assert out["coverage"]["gaps"] == [], op
    finally:
        _ledger_version(ch_client, me, erasure_id, scope_type, value, "completed", 2)


async def test_search_user_erasure_then_search_before_it(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
) -> None:
    """After a user erasure a search at a time before it holds nothing of the user, by
    words or by meaning: the answer is the one a namespace that never held the user's
    key gives."""
    now = _now()
    k = now - _h(2)
    user = f"alice-{uuid.uuid4().hex[:6]}"
    _put(ch_client, me, "theirs", "the Osaka office note of alice", now - _h(3), user_id=user)
    _put(ch_client, me, "other", "the Osaka office note of bob", now - _h(3), user_id="bob")
    wide = {"user_id": "*", "known_as_of": k}
    assert sorted(_keys(await _search(client, me, "Osaka office note", **wide))) == [
        "other",
        "theirs",
    ]
    r = await _post(
        admin,
        "erasure.request",
        {"org": me["org"], "scope_type": "user_id", "scope_value": user, "requester": "o@l.test"},
    )
    assert r.status_code == 200, r.text
    for op in OPS:
        for mode in ("hybrid", "semantic", "lexical"):
            fields = wide if op != "memory.search" else {**wide, "search_mode": mode}
            r = await _call(client, me, op, "Osaka office note of alice", **fields)
            assert r.status_code == 200, r.text
            out = r.json()
            assert "theirs" not in [h["memory_key"] for h in _hits(op, out)], (op, mode)
            assert all("alice" not in h["content_excerpt"] for h in _hits(op, out)), (op, mode)
            assert out["coverage"]["gaps"] == [], (op, mode)
    own = await _search(client, me, "Osaka office note", user_id=user, known_as_of=k)
    never = await _search(
        client, me, "Osaka office note", user_id=f"never-{uuid.uuid4().hex[:6]}", known_as_of=k
    )
    assert own["results"] == [] and own["coverage"] == never["coverage"]


@pytest.mark.parametrize("erasure", ["finished", "running"])
async def test_search_fills_top_k_past_a_row_an_erasure_reaches(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
    erasure: str,
) -> None:
    """Three rows match a search for two at a time when the best-ranked was a user's.
    Once an erasure reaches that user the same search answers the two others: the row
    takes neither place, and the answer counts two candidates, lists no gap and names
    nothing of the user. `finished` is an erasure that has removed the row. `running`
    is one still unfinished that names the user in another case than the rows carry, as
    an erasure matches a user id: the row is ranked, chosen and then dropped by the
    fence. Fails when a dropped row keeps its place: one hit comes back while a third
    row matches."""
    now = _now()
    k = now - _h(2)
    user = f"alice-{uuid.uuid4().hex[:6]}"
    lease = "the Osaka office note on the harbor lease renewal"
    _put(ch_client, me, "theirs", lease, now - _h(3), user_id=user)
    _put(ch_client, me, "parking", "the Osaka office note on parking", now - _h(3), user_id="bob")
    _put(ch_client, me, "badges", "the Osaka office note on badges", now - _h(3), user_id="carol")
    asked = {"user_id": "*", "known_as_of": k, "top_k": 2}
    query = "Osaka office note harbor lease renewal"
    before = await _search(client, me, query, **asked)
    assert _keys(before)[0] == "theirs" and len(before["results"]) == 2
    assert before["candidates_total"] == 3
    running = None
    if erasure == "running":
        running = _ledger_row(ch_client, me, "user_id", user.upper(), "in_progress")
    else:
        body = {"scope_type": "user_id", "scope_value": user, "requester": "o@l.test"}
        r = await _post(admin, "erasure.request", {"org": me["org"], **body})
        assert r.status_code == 200, r.text
    try:
        # The rows were written with no vector: the words leg ranks them in either mode.
        for mode in ("hybrid", "lexical"):
            out = await _search(client, me, query, search_mode=mode, **asked)
            assert sorted(_keys(out)) == ["badges", "parking"], mode
            assert out["candidates_total"] == 2, mode
            assert out["coverage"]["gaps"] == [], mode
            assert "theirs" not in str(out) and "harbor" not in str(out), mode
            assert user not in str(out).lower(), mode
    finally:
        if running is not None:
            _ledger_version(ch_client, me, running, "user_id", user.upper(), "completed", 2)


@pytest.mark.parametrize("purge", [False, True])
async def test_search_namespace_erasure_then_search_before_it(
    client,
    admin,  # noqa: F811 — the imported fixture
    me,
    ch_client,
    purge: bool,
) -> None:
    """After a namespace erasure a search at a time before it is empty on each op,
    whichever way the erasure removed the rows, and names no gap."""
    now = _now()
    k = now - _h(2)
    _put(ch_client, me, "k", "the Osaka note erased with the namespace", now - _h(3))
    assert _keys(await _search(client, me, "Osaka note", known_as_of=k)) == ["k"]
    r = await _post(
        admin,
        "erasure.request",
        {
            "org": me["org"],
            "scope_type": "namespace_list" if purge else "namespace",
            "scope_value": (
                f'{{"namespaces": ["{me["namespace"]}"], "purge": true}}'
                if purge
                else me["namespace"]
            ),
            "requester": "ops@loom.test",
            **({"external": False} if purge else {}),
        },
    )
    assert r.status_code == 200, r.text
    for op in OPS:
        for fields in ({"known_as_of": k}, {"as_of": k}, {"known_as_of": k, "user_id": "*"}):
            r = await _call(client, me, op, "Osaka note erased", **fields)
            assert r.status_code == 200, r.text
            out = r.json()
            assert _hits(op, out) == [], (op, fields)
            assert "erased with the namespace" not in str(out), (op, fields)
            reasons = {g["reason"] for g in out["coverage"]["gaps"]}
            assert not reasons & {"pending", "retention_window"}, (op, fields)


async def test_search_retention_window_hides_hits_and_names_window(client, me, ch_client) -> None:
    """A key whose window has passed is not a hit whatever the history holds, and the
    block names the window."""
    now = _now()
    _register(ch_client, me, retention_days=30, age_days=400)
    old = now - timedelta(days=60)
    _put(ch_client, me, "old", "the Osaka note past its window", old)
    _put(ch_client, me, "young", "the Osaka note inside the window", now - timedelta(days=2))
    out = await _search(client, me, "Osaka note window", known_as_of=now - timedelta(days=1))
    assert _keys(out) == ["young"] and "past its window" not in str(out)
    cov = out["coverage"]
    assert cov["retention_days"] == 30
    assert "retention_window" in {g["reason"] for g in cov["gaps"]}


async def test_search_settle_window_lists_pending(client, me, ch_client) -> None:
    """A record time inside the settle window answers with what is held and says
    writes may still arrive."""
    now = _now()
    _put(ch_client, me, "k", "the Osaka office opens at nine", now - _h(1))
    recent = await _search(client, me, "Osaka office", known_as_of=now)
    assert _keys(recent) == ["k"]
    assert recent["coverage"]["precision"]["settled"] is False
    assert {"kind": "memory", "reason": "pending", "count": None} in recent["coverage"]["gaps"]
    assert recent["coverage"]["complete"] is False


@pytest.mark.lite_zero_server_uuid
async def test_two_servers_same_hits(client, me, ch_client) -> None:
    """Two server processes on one store return the same hits for one settled record
    time: a search at another time keeps nothing in a process."""
    from tests.integration._spawn import loom_server

    now = _now()
    for i in range(6):
        _put(ch_client, me, f"k{i}", f"the Osaka office note number {i}", now - _h(3))
    _put(ch_client, me, "k0", "the Osaka office note, revised", now - _h(1), created_at=now - _h(3))
    fields = {"known_as_of": now - _h(2), "top_k": 4}
    one = await _search(client, me, "Osaka office note", **fields)
    env = {"LOOM_BACKGROUND_WORKERS": "off", "LOOM_INSTANCE_LABEL": "it:past-search-second"}
    with loom_server("past-search-second", env) as other:
        async with httpx.AsyncClient(
            base_url=other, headers={"Authorization": f"Bearer {me['token']}"}, timeout=60
        ) as second:
            two = await _search(second, me, "Osaka office note", **fields)
    assert len(one["results"]) == 4 and "revised" not in str(one["results"])
    assert one["results"] == two["results"]
    assert one["coverage"] == two["coverage"] and one["coverage"]["complete"] is True
