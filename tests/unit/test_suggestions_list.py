"""`memory.suggestions` lists a pending suggestion only while the caller can read both its
ends, by id, at the text it was made from, served or held where the caller sees the held
row; every other suggestion it reads is counted in `hidden` and named nowhere. A key the
caller cannot read counts nothing. The answer names who said the rows from the caller's
side, which way a link runs, what its target is, and the kind suggestions an evidence
link needs accepted with it. A cursor reads on after the last suggestion a page examined,
names none, and reads back only in the read scope it was issued to."""

from __future__ import annotations

import base64
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.ch import sequential_reads_var
from server.core.errors import ValidationError
from server.identity.domain.read_scope import ReadFilters
from server.memory.api.models_suggestions import MemorySuggestionsInput, MemorySuggestionsOutput
from server.memory.app import capture_review, link_suggestions, suggestions_ops
from server.memory.domain import link_suggestions as domain
from server.memory.domain.record_kinds import SET_ASIDE, STATUS
from server.memory.store import link_suggestions as store
from server.memory.store import reads
from server.memory.store.rows import MemoryRow
from server.observability.budget_shape import budget_shape_var
from server.settings import settings

ORG, NS = "acme", "team"
AT = datetime(2026, 11, 20, 9, 0, 0)
ANA, BO = "human:ana@example.test", "human:bo@example.test"
# A key read answers at most this many suggestions per key asked, in all.
PER_KEY = store._PER_KEY


def head(mid: str, key: str, **over: Any) -> MemoryRow:
    """A live row of the namespace, read by id."""
    fields: dict[str, Any] = {
        "memory_id": mid,
        "org": ORG,
        "namespace": NS,
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "s-1",
        "memory_key": key,
        "memory_type": "semantic",
        "value": f"the text of {key}",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": AT,
        "expires_at": None,
        "content_sha256": f"sha-{mid}",
        "actor": ANA,
    }
    return MemoryRow(**(fields | over))


def stored(
    memory: MemoryRow, target: MemoryRow | None = None, n: int = 0, **over: Any
) -> dict[str, Any]:
    """A pending suggestion as the store reads it, bound to its ends' revisions: a link to
    `target` going out of `memory`, else a kind suggestion for `memory`."""
    relation = over.pop("relation", "depends_on" if target is not None else "")
    from_key, to_key = (memory.memory_key, target.memory_key) if target else (memory.memory_key, "")
    from_key, to_key = over.pop("ends", (from_key, to_key))
    fp = (
        domain.fingerprint_link(ORG, NS, from_key, relation, to_key)
        if target is not None
        else domain.fingerprint_kind(ORG, NS, memory.memory_key, over.get("suggested_kind", ""))
    )
    row: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        # As read, a FixedString is bytes.
        "fingerprint": fp.encode(),
        "id": domain.wire_id(fp),
        "type": "link" if target is not None else "kind",
        "state": "pending",
        "memory_key": memory.memory_key,
        "memory_id": memory.memory_id,
        "memory_sha256": memory.content_sha256,
        "agent": "claude-code",
        "user_id": "-",
        "session_id": "s-1",
        "suggested_kind": "",
        "suggested_status": "",
        "relation": relation,
        "from_key": from_key,
        "to_key": to_key,
        "target_key": target.memory_key if target else "",
        "target_memory_id": target.memory_id if target else "",
        "target_sha256": target.content_sha256 if target else "",
        "target_user_id": "-",
        "reason": "one rests on the other",
        "quote": "rests on the other" if target else "",
        "said_by": "user",
        "owners": [ANA],
        "capture_id": "c-1",
        "workstream": "",
        "held": 0,
        "model": "m",
        "prompt_version": domain.PROMPT_VERSION,
        "first_seen_at": AT,
        "suggested_at": AT - timedelta(minutes=n),
        "expires_at": AT + domain.EXPIRY,
        "decided_by": "",
        "decided_at": None,
        "decision_code": "",
        "decision_note": "",
        "retain_until": AT + domain.EXPIRY + domain.PENDING_TAIL,
        "version": 1,
    }
    return row | over


@dataclass
class World:
    """The namespace a call reads: the stored suggestions newest first, the rows by id, the
    keys that hold a readable row, and every read made."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    heads: dict[str, MemoryRow] = field(default_factory=dict)
    readable: set[str] = field(default_factory=set)
    reads: list[tuple[str, Any]] = field(default_factory=list)

    def add(self, *rows: MemoryRow) -> None:
        self.heads |= {r.memory_id: r for r in rows}

    def _pending(self, include_held: bool) -> list[dict[str, Any]]:
        return [r for r in self.rows if include_held or not r["held"]]

    async def pending_page(self, org: str, namespace: str, **kw: Any) -> list[dict[str, Any]]:
        self.reads.append(("page", kw))
        after = kw["after"]
        rows = [
            r
            for r in self._pending(kw["include_held"])
            if after is None or (r["suggested_at"], r["fingerprint"].decode()) < after
        ]
        return rows[: kw["scan"]]

    async def pending_count(self, org: str, namespace: str, **kw: Any) -> int:
        self.reads.append(("count", kw))
        return len(self._pending(kw["include_held"]))

    async def pending_for_keys(
        self,
        org: str,
        namespace: str,
        keys: Sequence[str],
        *,
        now: datetime,
        kinds_only: bool = False,
    ) -> list[dict[str, Any]]:
        """As the store answers: every kind suggestion on `keys`, or the newest
        `PER_KEY` suggestions per key asked, in all."""
        if not keys:
            return []
        self.reads.append(("kinds" if kinds_only else "keys", list(keys)))
        rows = [r for r in self.rows if r["from_key"] in keys or r["to_key"] in keys]
        if kinds_only:
            return [r for r in rows if r["type"] == "kind"]
        return rows[: PER_KEY * len(keys)]

    async def heads_by_ids(
        self, org: str, namespace: str, ids: Sequence[str], *, strong: bool = False
    ) -> dict[str, MemoryRow]:
        self.reads.append(("heads", sorted(ids)))
        return {i: self.heads[i] for i in ids if i in self.heads}

    async def get_many_by_keys(self, identity: Any, keys: list[str], **kw: Any) -> list[MemoryRow]:
        self.reads.append(("keys_readable", keys))
        return [
            r for r in self.heads.values() if r.memory_key in keys and r.memory_key in self.readable
        ]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """A server with sign-in, the caller Ana, in a namespace that is not hers."""
    w = World()
    for name in ("pending_page", "pending_count", "pending_for_keys"):
        monkeypatch.setattr(store, name, getattr(w, name))
    monkeypatch.setattr(reads, "heads_by_ids", w.heads_by_ids)
    monkeypatch.setattr(reads, "get_many_by_keys", w.get_many_by_keys)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    monkeypatch.setattr(link_suggestions, "session_owner", lambda: ANA)
    held_seen(monkeypatch, ANA)
    return w


def held_seen(monkeypatch: pytest.MonkeyPatch, seen: str | None) -> None:
    async def visible_to(org: str, namespace: str) -> str | None:
        return seen

    monkeypatch.setattr(capture_review, "visible_to", visible_to)


def narrowed(monkeypatch: pytest.MonkeyPatch, user_id: str) -> None:
    scope = ReadFilters(scope="own_user", user_id=user_id, session_id=None)
    monkeypatch.setattr(link_suggestions, "request_scope", lambda: scope)


async def page(**kw: Any) -> MemorySuggestionsOutput:
    return await suggestions_ops.handle_memory_suggestions(
        MemorySuggestionsInput(org=ORG, namespace=NS, **kw)
    )


async def test_unreadable_end_counts_hidden(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    mine = head("m-1", "auth/login", user_id="ana")
    theirs = head("m-2", "auth/tokens", user_id="bo")
    team = head("m-3", "auth/session")
    world.add(mine, theirs, team)
    world.rows = [stored(mine, theirs, 0), stored(mine, team, 1)]
    narrowed(monkeypatch, "ana")
    out = await page()
    assert [s.target_key for s in out.suggestions] == []
    assert (out.total, out.hidden) == (2, 2)
    # Bo's row is never named, nor is the team row an own-user token cannot read.
    assert "auth/tokens" not in out.model_dump_json()
    narrowed(monkeypatch, "bo")
    out = await page()
    assert (out.suggestions, out.hidden) == ([], 2)


async def test_changed_end_counts_hidden(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0, target_sha256="sha-before")]
    out = await page()
    assert (out.suggestions, out.total, out.hidden) == ([], 1, 1)
    # A deleted end reads as absent and is hidden the same way.
    world.rows = [stored(a, b, 0)]
    del world.heads["m-2"]
    out = await page()
    assert (out.suggestions, out.hidden) == ([], 1)


async def test_a_decision_retired_behind_its_successor_stays_listed(world: World) -> None:
    # A `supersedes` accept that failed after the older decision left behind the new one:
    # the suggestion stays listed, so the same accept can be sent again. Behind any other
    # decision the older end changed, and the suggestion is hidden.
    new = head("m-1", "decision:1111111111111111", memory_type="decision")
    old = head(
        "m-2",
        "decision:2222222222222222",
        memory_type="decision",
        status="superseded",
        superseded_by="m-1",
    )
    world.add(new, old)
    world.rows = [stored(new, old, 0, relation="supersedes")]
    out = await page()
    assert [(s.relation, s.target_key) for s in out.suggestions] == [("supersedes", old.memory_key)]
    world.add(old.model_copy(update={"superseded_by": "m-9"}))
    out = await page()
    assert (out.suggestions, out.hidden) == ([], 1)


async def test_key_filter_on_an_unreadable_key_counts_nothing(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0)]
    for count_only in (False, True):
        world.reads.clear()
        out = await page(memory_keys=["auth/tokens"], count_only=count_only)
        assert (out.suggestions, out.total, out.hidden, out.next_cursor) == ([], 0, 0, "")
        # No count and no page is read for a key the caller cannot read.
        assert [name for name, _ in world.reads] == ["keys_readable"]
    world.readable = {"auth/tokens"}
    out = await page(memory_keys=["auth/tokens", "nothing/here"])
    assert [s.id for s in out.suggestions] == [world.rows[0]["id"]]
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["keys"] == ["auth/tokens"]


async def test_same_key_in_two_identities_reads_the_bound_row(world: World) -> None:
    a = head("m-1", "auth/login")
    bound = head("m-2", "auth/tokens", user_id="ana")
    other = head("m-3", "auth/tokens", user_id="bo", content_sha256="sha-other")
    world.add(a, bound, other)
    world.rows = [stored(a, bound, 0)]
    out = await page()
    assert [s.target_excerpt for s in out.suggestions] == ["the text of auth/tokens"]
    assert out.hidden == 0
    # The ends are read by id, never by key.
    assert ("heads", ["m-1", "m-2"]) in world.reads


async def test_refuted_and_set_aside_targets_are_served(world: World) -> None:
    a = head("m-1", "auth/login")
    refuted = head("m-2", "hyp:cache", memory_type="hypothesis", tags=[f"{STATUS}refuted", "topic"])
    aside = head("m-3", "req:sso", memory_type="requirement", tags=[f"{SET_ASIDE}priority"])
    world.add(a, refuted, aside)
    world.rows = [stored(a, refuted, 0, relation="supports"), stored(a, aside, 1)]
    out = await page()
    assert [(s.target_kind, s.target_status, s.target_set_aside) for s in out.suggestions] == [
        ("hypothesis", "refuted", ""),
        ("requirement", "", "priority"),
    ]


async def test_held_row_seen_only_by_who_sees_it(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    held = head("m-1", "auth/login", status="proposed", actor=BO)
    b = head("m-2", "auth/tokens")
    world.add(held, b)
    world.rows = [stored(held, b, 0, held=1)]
    # Ana does not see every held row: neither her page nor her count reads it.
    out = await page()
    assert (out.suggestions, out.total, out.hidden) == ([], 0, 0)
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["include_held"] is False
    # Whoever sees every held row sees it, and reads its held state from the row: once
    # kept, it is live though the stored column still says held.
    held_seen(monkeypatch, None)
    assert [s.held for s in (await page()).suggestions] == [True]
    world.add(head("m-1", "auth/login", actor=BO))
    assert [s.held for s in (await page()).suggestions] == [False]
    # Ana lists it once the column is cleared.
    held_seen(monkeypatch, ANA)
    assert (await page()).suggestions == []
    world.rows = [stored(held, b, 0)]
    assert [s.held for s in (await page()).suggestions] == [False]
    # The chain read takes held rows too: a held row's suggestion is shown to whoever sees
    # that row, and to nobody else.
    world.add(held)
    world.rows = [stored(held, b, 0, held=1)]
    assert await link_suggestions.pending_for_keys(ORG, NS, ["auth/login"]) == []
    held_seen(monkeypatch, BO)
    shown = await link_suggestions.pending_for_keys(ORG, NS, ["auth/login"])
    assert [s.held for s in shown] == [True]


async def test_high_row_has_no_excerpt(world: World) -> None:
    secret = head("m-1", "ops/keys", sensitivity="high")
    b = head("m-2", "auth/tokens", value={"text": "a value that is JSON"})
    world.add(secret, b)
    world.rows = [stored(secret, b, 0)]
    (s,) = (await page()).suggestions
    assert (s.memory_excerpt, s.target_excerpt) == ("", '{"text": "a value that is JSON"}')
    # The reason and quote may copy a `high` end's words, at either end; the hash an
    # accept sends back is still the stored suggestion's.
    assert (s.reason, s.quote) == ("", "")
    assert s.content_sha256 == domain.content_sha256(world.rows[0])
    world.rows = [stored(b, secret, 0)]
    (s,) = (await page()).suggestions
    assert (s.target_excerpt, s.reason, s.quote) == ("", "", "")
    (s,) = await link_suggestions.pending_for_keys(ORG, NS, ["ops/keys"])
    assert (s.target_excerpt, s.reason, s.quote) == ("", "", "")
    plain = head("m-4", "auth/session")
    world.add(plain)
    world.rows = [stored(b, plain, 0)]
    (s,) = (await page()).suggestions
    assert (s.reason, s.quote) == ("one rests on the other", "rests on the other")
    long = head("m-3", "notes/long", value="word " * 100)
    world.add(long)
    world.rows = [stored(long)]
    (s,) = (await page()).suggestions
    assert len(s.memory_excerpt) == domain.EXCERPT_CHARS and s.memory_excerpt.endswith("…")


async def test_said_by_you_only_for_an_owner(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [
        stored(a, b, 0, said_by="user", owners=[BO, ANA]),
        stored(a, None, 1, suggested_kind="decision", said_by="user", owners=[BO]),
        stored(b, a, 2, said_by="assistant", owners=[ANA]),
    ]
    out = await page()
    assert [(s.said_by_person, s.said_by_you) for s in out.suggestions] == [
        ("ana@example.test", True),
        ("bo@example.test", False),
        ("", False),
    ]


async def test_said_by_person_is_the_callers_owner_first(world: World) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0, said_by="mixed", owners=["process:ci@example.test", ANA])]
    (s,) = (await page()).suggestions
    assert (s.said_by, s.said_by_person, s.said_by_you) == ("mixed", "ana@example.test", True)
    world.rows = [stored(a, b, 0, said_by="mixed", owners=["process:ci@example.test", BO])]
    (s,) = (await page()).suggestions
    assert (s.said_by_person, s.said_by_you) == ("ci@example.test", False)


async def test_direction_in_and_out(world: World) -> None:
    new, old = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(new, old)
    world.rows = [
        stored(new, old, 0),
        stored(new, old, 1, ends=("auth/tokens", "auth/login")),
        stored(new, None, 2, suggested_kind="requirement"),
    ]
    out = await page()
    assert [(s.direction, s.target_key) for s in out.suggestions] == [
        ("out", "auth/tokens"),
        ("in", "auth/tokens"),
        (None, ""),
    ]


async def test_needs_kind_names_the_pending_kind_ids(world: World) -> None:
    run = head("m-1", "bench/run-3")
    claim = head("m-2", "cache/claim")
    hypothesis = head("m-3", "hyp:warm", memory_type="hypothesis")
    world.add(run, claim, hypothesis)
    tests = stored(run, claim, 0, relation="tests")
    supports = stored(run, hypothesis, 1, relation="supports")
    as_experiment = stored(run, None, 2, suggested_kind="experiment", suggested_status="done")
    as_hypothesis = stored(claim, None, 3, suggested_kind="hypothesis", suggested_status="open")
    # A kind suggestion bound to another revision of the row is no use to the link.
    stale = stored(
        claim, None, 4, suggested_kind="hypothesis", memory_sha256="sha-before", id="0" * 16
    )
    world.rows = [tests, supports, as_experiment, as_hypothesis, stale]
    out = await page(limit=2)
    assert [s.needs_kind for s in out.suggestions] == [
        [as_experiment["id"], as_hypothesis["id"]],
        [],
    ]
    # One read of the kind suggestions, for the ends that lack a kind.
    assert ("kinds", ["bench/run-3", "cache/claim"]) in world.reads


async def test_needs_kind_reads_the_to_end_a_link_is_listed_under(world: World) -> None:
    # A new claim is the row a supports link from a stored run is listed under.
    claim, run = head("m-1", "cache/claim"), head("m-2", "bench/run-3")
    world.add(claim, run)
    supports = stored(claim, run, 0, relation="supports", ends=("bench/run-3", "cache/claim"))
    as_hypothesis = stored(claim, None, 1, suggested_kind="hypothesis", suggested_status="open")
    world.rows = [supports, as_hypothesis]
    s = (await page(limit=1)).suggestions[0]
    assert (s.direction, s.needs_kind) == ("in", [as_hypothesis["id"]])


async def test_needs_kind_survives_many_newer_links_on_the_key(world: World) -> None:
    """A busy hypothesis gathers links faster than its kind suggestion is refreshed; the
    kind read takes kind suggestions alone, so the newer links never push it out."""
    claim = head("m-1", "cache/claim")
    runs = [head(f"r-{n}", f"bench/run-{n}") for n in range(PER_KEY + 5)]
    world.add(claim, *runs)
    links = [stored(run, claim, n, relation="supports") for n, run in enumerate(runs)]
    as_hypothesis = stored(claim, None, len(runs), suggested_kind="hypothesis")
    world.rows = [*links, as_hypothesis]
    (s,) = (await page(limit=1)).suggestions
    assert s.needs_kind == [as_hypothesis["id"]]


async def test_chain_read_needs_kind_reads_kinds_beyond_its_keys(world: World) -> None:
    """The chain read's key read holds only suggestions naming the keys it asked for, the
    newest first: a kind suggestion on the other end, or one past newer links on the key,
    is read apart."""
    run, claim = head("m-1", "bench/run-3"), head("m-2", "cache/claim")
    world.add(run, claim)
    as_hypothesis = stored(claim, None, PER_KEY + 1, suggested_kind="hypothesis")
    world.rows = [stored(run, claim, 0, relation="supports"), as_hypothesis]
    (s,) = await link_suggestions.pending_for_keys(ORG, NS, ["bench/run-3"])
    assert s.needs_kind == [as_hypothesis["id"]]
    assert ("kinds", ["cache/claim"]) in world.reads
    runs = [head(f"r-{n}", f"bench/run-{n}") for n in range(PER_KEY)]
    world.add(*runs)
    world.rows = [
        *(stored(r, claim, n, relation="supports") for n, r in enumerate(runs)),
        as_hypothesis,
    ]
    shown = await link_suggestions.pending_for_keys(ORG, NS, ["cache/claim"])
    assert len(shown) == PER_KEY
    assert all(s.needs_kind == [as_hypothesis["id"]] for s in shown)


async def test_cursor_advances_past_a_scan_without_a_full_page(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(domain, "LIST_SCAN", 3)
    a = head("m-1", "auth/login")
    gone = [head(f"g-{n}", f"gone/{n}") for n in range(3)]
    live = [head(f"l-{n}", f"live/{n}") for n in range(2)]
    world.add(a, *live)
    world.rows = [stored(a, t, n) for n, t in enumerate([*gone, *live])]
    first = await page(limit=2)
    assert (first.suggestions, first.hidden, first.total) == ([], 3, 5)
    assert first.next_cursor
    second = await page(limit=2, cursor=first.next_cursor)
    assert [s.target_key for s in second.suggestions] == ["live/0", "live/1"]
    assert (second.hidden, second.next_cursor) == (0, "")
    # A full page below the scan reads on after its last suggestion.
    world.rows = [stored(a, t, n) for n, t in enumerate(live)]
    one = await page(limit=1)
    assert [s.target_key for s in one.suggestions] == ["live/0"]
    two = await page(limit=1, cursor=one.next_cursor)
    assert ([s.target_key for s in two.suggestions], two.next_cursor) == (["live/1"], "")


async def test_cursor_names_no_suggestion_and_reads_back_only_in_its_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(domain, "LIST_SCAN", 2)
    a = head("m-1", "auth/login")
    gone = [head(f"g-{n}", f"gone/{n}") for n in range(3)]
    world.add(a)
    world.rows = [stored(a, t, n) for n, t in enumerate(gone)]
    first = await page()
    assert (first.suggestions, first.hidden) == ([], 2)
    # The last suggestion examined is hidden: the cursor holds neither its keys nor its
    # fingerprint, which hashes them.
    opened = base64.urlsafe_b64decode(first.next_cursor).decode()
    assert "gone/" not in opened
    assert not any(r["fingerprint"].decode() in opened for r in world.rows)
    assert (await page(cursor=first.next_cursor)).hidden == 1
    narrowed(monkeypatch, "ana")
    with pytest.raises(ValidationError) as refused:
        await page(cursor=first.next_cursor)
    assert refused.value.extra == {"reason": "bad_cursor"}


@pytest.mark.parametrize("cursor", ["%%%", "bm90IGEgY3Vyc29y", "MjAyNi0xMS0yMFQwOTowMDowMHxhYmM="])
async def test_bad_cursor_is_422(world: World, cursor: str) -> None:
    with pytest.raises(ValidationError) as refused:
        await page(cursor=cursor)
    assert refused.value.status_code == 422
    assert refused.value.extra == {"reason": "bad_cursor"}


async def test_count_only_excludes_held_for_a_member(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0)]
    out = await page(count_only=True, mine=True, since=datetime(2026, 11, 1, tzinfo=UTC))
    assert (out.total, out.suggestions) == (1, [])
    ((name, filters),) = world.reads
    assert name == "count"
    assert (filters["include_held"], filters["owner"], filters["since"]) == (
        False,
        ANA,
        datetime(2026, 11, 1),
    )
    # The count is held to the operation's base budget: a shape prices more work, never less.
    assert budget_shape_var.get() == ""
    # Whoever sees every held row counts the held rows' suggestions too.
    held_seen(monkeypatch, None)
    world.reads.clear()
    await page(count_only=True)
    assert world.reads[0][1]["include_held"] is True


@pytest.mark.parametrize("ask", [{}, {"count_only": True}])
async def test_a_fresh_read_is_sequential(
    world: World, monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any]
) -> None:
    """Fails when `fresh` leaves the page or the count read plain, or a plain call reads
    sequentially: the dashboard's read after its own decision could come from a replica
    that has not seen it, and every other read would pay the Keeper round-trip."""
    seen: list[bool] = []

    def watched(name: str) -> None:
        read = getattr(store, name)

        async def run(*args: Any, **kw: Any) -> Any:
            seen.append(sequential_reads_var.get())
            return await read(*args, **kw)

        monkeypatch.setattr(store, name, run)

    for name in ("pending_page", "pending_count"):
        watched(name)
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0)]
    for fresh in (False, True):
        seen.clear()
        await page(**ask, fresh=fresh)
        assert seen and set(seen) == {fresh}


async def test_mine_without_sign_in_reads_all(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    a, b = head("m-1", "auth/login"), head("m-2", "auth/tokens")
    world.add(a, b)
    world.rows = [stored(a, b, 0, owners=[BO])]
    out = await page(mine=True)
    assert [s.said_by_you for s in out.suggestions] == [False]
    (filters,) = [kw for name, kw in world.reads if name == "page"]
    assert filters["owner"] is None


async def test_pending_for_keys_drops_what_the_caller_may_not_see(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = head("m-1", "auth/login", user_id="ana")
    theirs = head("m-2", "auth/tokens", user_id="bo")
    ours = head("m-3", "auth/session", user_id="ana")
    world.add(a, theirs, ours)
    world.rows = [stored(a, theirs, 0), stored(a, ours, 1)]
    narrowed(monkeypatch, "ana")
    shown = await link_suggestions.pending_for_keys(ORG, NS, ["auth/login"])
    assert [s.target_key for s in shown] == ["auth/session"]


@pytest.mark.parametrize("ask", [{}, {"count_only": True}, {"memory_keys": ["nowhere"]}])
async def test_every_answer_says_why_suggestions_are_paused(
    world: World, monkeypatch: pytest.MonkeyPatch, ask: dict[str, Any]
) -> None:
    """Fails when an answer, the count alone or a key nobody reads included, leaves out why
    the pass makes no suggestions."""

    async def paused(org: str, namespace: str) -> str | None:
        return "cost_cap"

    monkeypatch.setattr(link_suggestions, "paused_reason", paused)
    assert (await page(**ask)).paused_reason == "cost_cap"
