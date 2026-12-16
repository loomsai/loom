"""The shared copies of a namespace at a past record time, without a store: the rules
that judge each key, what the coverage says of them, and the erasure fence."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.past_time import Gap, Instants, build_coverage, kind_coverage, record_bound_ns
from server.erasure.app import ledger_reads
from server.memory.app import past_time as reads
from server.memory.app.past_time import SharedCopy, SharedSet, judge_shared
from server.memory.store.past_time import SharedKey
from server.memory.store.rows import version_time

K = 500


def _key(
    key: str,
    at_k: int,
    newest: int,
    *,
    retired_at_k: bool = False,
    retired_now: bool = False,
    next_after: int = 0,
    first: int = 100,
) -> SharedKey:
    return SharedKey(key, at_k, retired_at_k, newest, retired_now, next_after, first)


def test_a_copy_is_served_as_current_changed_or_demoted_since() -> None:
    """The version at the bound is served, marked by what the newest row says."""
    keys = [
        _key("same", 300, 300),
        _key("edited", 300, 700, next_after=600),
        _key("demoted", 300, 700, retired_now=True, next_after=700),
    ]
    heads = {"same": (300, False), "edited": (700, False), "demoted": (700, True)}
    judged = judge_shared(keys, heads, K)
    assert judged.copies == {
        "same": SharedCopy("same", 300, "current", None),
        "edited": SharedCopy("edited", 300, "changed", version_time(600)),
        "demoted": SharedCopy("demoted", 300, "deleted", version_time(700)),
    }
    assert (judged.oldest, judged.gaps()) == (100, [])


def test_a_key_not_shared_at_the_bound_is_absent() -> None:
    """A key first promoted after the bound, and one whose row at the bound is a
    demote's, are not served and not counted."""
    keys = [
        _key("later", 0, 700, next_after=700),
        _key("retired", 400, 400, retired_at_k=True, retired_now=True),
    ]
    judged = judge_shared(keys, {"later": (700, False), "retired": (400, True)}, K)
    assert judged.copies == {} and judged.gaps() == []


def test_the_head_check_drops_a_copy_removed_in_place_and_counts_one_still_arriving() -> None:
    """A key with no current row, one whose current row is retired where the history's
    newest is not, and one whose current row is below the history's newest are absent
    and uncounted; a current row above the history's newest is `pending`. Fails when
    the current row is not compared with the history's newest: each is then served."""
    keys = [_key(name, 300, 300) for name in ("deleted", "stamped", "behind", "arriving")]
    heads = {"stamped": (300, True), "behind": (200, False), "arriving": (900, False)}
    judged = judge_shared(keys, heads, K)
    assert judged.copies == {}
    assert judged.gaps() == [Gap(kind="shared", reason="pending", count=1)]


def test_a_demote_the_history_did_not_receive_is_counted_as_still_arriving() -> None:
    """A key whose current row is a demote's, above the history's newest row of it, is
    not served and is counted as `pending`: the mixed-version check reads that count to
    tell that a demote by an older build reached the history. Once the history holds
    the demote the key is absent and uncounted."""
    late = judge_shared([_key("k", 300, 300)], {"k": (400, True)}, K)
    assert late.copies == {} and late.gaps() == [Gap(kind="shared", reason="pending", count=1)]
    held = [_key("k", 400, 400, retired_at_k=True, retired_now=True)]
    assert judge_shared(held, {"k": (400, True)}, K) == SharedSet(oldest=100)


def test_a_promote_the_history_did_not_receive_after_a_demote_is_counted() -> None:
    """The history's newest row of a key is a demote's, at or below the bound, and the
    key's current row is above it: the rows the history lacks may hold a promote at or
    below the bound, so the key is counted as `pending`, whether its current row is
    below the bound or above it. A key whose history holds a row above the bound holds
    every row at or below it: it was not shared then and is not counted. Nor is a key
    whose current row is retired: an erasure stamps the current row in place and deletes
    its row from the history, and that state must not read as a promote still arriving.
    Fails when a key that is not shared at the bound by the rows held is never compared
    with its current row: the search then reads as complete without the copy promoted
    again."""
    arriving = [Gap(kind="shared", reason="pending", count=1)]
    demoted = [_key("k", 400, 400, retired_at_k=True, retired_now=True)]
    for bound in (1000, K):
        again = judge_shared(demoted, {"k": (900, False)}, bound)
        assert again.copies == {} and again.gaps() == arriving, bound
        assert judge_shared(demoted, {"k": (900, True)}, bound) == SharedSet(oldest=100)
    promoted_since = [_key("k", 400, 700, retired_at_k=True, next_after=700)]
    assert judge_shared(promoted_since, {"k": (900, False)}, K) == SharedSet(oldest=100)
    first_after = [_key("k", 0, 700, next_after=700, first=700), _key("old", 300, 300)]
    heads = {"k": (900, False), "old": (300, False)}
    assert judge_shared(first_after, heads, K).gaps() == []


def test_a_time_before_the_history_serves_nothing() -> None:
    """Below the history's first row no copy is served and the whole kind is the gap;
    so is an empty history beside a live copy, and not beside a retired one."""
    early = judge_shared([_key("k", 0, 300, first=300)], {"k": (300, False)}, 200)
    assert early == SharedSet(oldest=300, before_history=True)
    assert early.gaps() == [Gap(kind="shared", reason="before_retained_history")]
    assert judge_shared([], {"k": (300, False)}, K) == SharedSet(before_history=True)
    assert judge_shared([], {"k": (300, True)}, K) == SharedSet()
    assert judge_shared([], {}, K) == SharedSet()


def test_a_live_copy_the_history_does_not_hold_is_counted() -> None:
    """A live copy with no row in the history is counted, never served: as written
    before the history began when its version is at or below the bound, else as still
    arriving. A retired one is not counted."""
    keys = [_key("held", 300, 300)]
    heads = {
        "held": (300, False),
        "before": (50, False),
        "also-before": (K, False),
        "after": (900, False),
        "retired": (50, True),
    }
    judged = judge_shared(keys, heads, K)
    assert list(judged.copies) == ["held"]
    assert judged.gaps() == [
        Gap(kind="shared", reason="before_retained_history", count=2),
        Gap(kind="shared", reason="pending", count=1),
    ]


def _sentence(shared: SharedSet) -> str:
    at = datetime(2026, 3, 4, 10, tzinfo=UTC)
    block = build_coverage(
        Instants("record", record_bound_ns(at), settled=True),
        namespace="team-a",
        kinds=[kind_coverage("memory"), shared.kind()],
        gaps=shared.gaps(),
        todays=[],
        retention_days=None,
        searched=True,
    )
    return block.summary


def test_the_sentence_says_what_the_answer_holds_of_shared_copies() -> None:
    """The sentence states the shared copies after the memory: complete from where
    their history starts, or each gap with its count. Fails when a gap of the shared
    copies is stated as a gap of the memory."""
    oldest = 1_762_072_200_000_000_000  # 2025-11-02 08:30 UTC
    assert "Shared copies: complete from 2025-11-02." in _sentence(SharedSet(oldest=oldest))
    counted = _sentence(SharedSet(oldest=oldest, predate=3, pending=1))
    assert "Shared copies: 3 predate retained history; 1 is still arriving." in counted
    assert ": complete." in counted.split("Shared copies")[0]
    one = _sentence(SharedSet(oldest=oldest, predate=1, pending=2))
    assert "Shared copies: 1 predates retained history; 2 are still arriving." in one
    early = _sentence(SharedSet(oldest=oldest, before_history=True))
    assert "Shared copies: " in early and "which starts 2025-11-02" in early
    assert "Shared copies: complete." in _sentence(SharedSet())


def test_a_search_names_a_kind_it_leaves_out_at_none() -> None:
    """A search names each kind it returns with no time field and not with one at level
    `none`, with both scopes. Fails when a kind that its own read answers at a past
    time (`documents`: `identified`) is named at that level by a search that reads none
    of it."""
    at = Instants("record", record_bound_ns(datetime(2026, 3, 4, 10, tzinfo=UTC)), settled=True)
    left_out = ("documents", "conversations", "tracker")
    not_searched = ("none", "this search does not read this kind at a past time")
    shared = reads.shared_coverage(at, "team-a", SharedSet(), searched=left_out, cut=False)
    assert [(k.kind, k.level, k.reason) for k in shared.kinds] == [
        ("shared", "exact", None),
        *((kind, *not_searched) for kind in left_out),
    ]
    both = reads._coverage(
        at,
        "team-a",
        [],
        history=reads.HistoryStart(),
        window=None,
        searched=left_out,
        shared=SharedSet(),
    )
    assert [(k.kind, k.level, k.reason) for k in both.kinds] == [
        ("memory", "exact", None),
        ("shared", "exact", None),
        *((kind, *not_searched) for kind in left_out),
    ]
    for block in (shared, both):
        assert "Documents" not in block.summary and block.complete is True


async def test_a_ledger_that_cannot_be_read_fails_the_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """The fence refuses when the ledger read fails: no shared copy is served on an
    unread ledger. Fails when the fence answers `False` for a failed read."""

    async def _down(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        raise ConnectionError("ledger down")

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _down)
    with pytest.raises(ConnectionError):
        await reads.shared_fenced("o", "n", 1_700_000_000)


@pytest.mark.parametrize(
    ("scope_type", "scope_value", "fenced"),
    [("user_id", "anyone", True), ("namespace", "n", True), ("namespace", "other", False)],
)
async def test_any_erasure_that_may_reach_the_namespace_fences_its_shared_copies(
    monkeypatch: pytest.MonkeyPatch, scope_type: str, scope_value: str, fenced: bool
) -> None:
    """A user's erasure fences every shared copy of a namespace it may reach, whoever
    the copy was promoted from; another namespace's erasure does not."""

    async def _rows(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return [{"scope_type": scope_type, "scope_value": scope_value}]

    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _rows)
    assert await reads.shared_fenced("o", "n", 1_700_000_000) is fenced


async def test_a_copy_whose_source_users_cannot_be_proved_is_withheld(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A copy whose `promoted_from` proves no source user is a marker with no text: a
    refusal recorded under a user could match it, and no scope to probe is known. A
    copy whose source user is proved is probed in that user's scope and served. Fails
    when the unproved copy is probed in the scope of no user and served."""
    unproved = SharedCopy("unproved", 300, "current", None)
    proved = SharedCopy("proved", 300, "changed", None)
    rows = {
        ("unproved", 300): {"value": '"a secret"', "promoted_from": []},
        ("proved", 300): {"value": '"a fact"', "promoted_from": ["o/n/agent/u1/-/k"]},
    }
    probed: list[tuple[tuple[str, ...], list[Any]]] = []

    async def _rows(*_a: Any, **_k: Any) -> dict[tuple[str, int], dict[str, Any]]:
        return rows

    async def _no_erasure(*_a: Any, **_k: Any) -> list[dict[str, Any]]:
        return []

    async def _no_match(_ch: Any, scope: Any, values: list[Any], **_k: Any) -> bool:
        probed.append((tuple(scope), list(values)))
        return False

    monkeypatch.setattr(reads.store, "shared_rows", _rows)
    monkeypatch.setattr(ledger_reads, "unfinished_reaching", _no_erasure)
    monkeypatch.setattr(reads.refusal_store, "refused_values", _no_match)
    monkeypatch.setattr(reads, "get_client", lambda: None)
    served = await reads.serve_shared("o", "n", [unproved, proved], 1_700_000_000, limit=2)
    assert served is not None
    assert {key: s.refused for key, s in served.items()} == {"unproved": True, "proved": False}
    assert probed == [(("o", "n", "u1"), ["a fact"])]


async def test_the_current_rows_are_read_once_for_two_bounds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The two ends of a period are judged against one read of the current rows, which
    no bound narrows, and the history's rows are read at each bound. Fails when the
    current rows are read once a bound."""
    from server.identity.domain.read_scope import WHOLE_NAMESPACE

    sent: list[tuple[str, int]] = []
    prefixes: set[str] = set()

    async def _keys(_org: str, _ns: str, record_ns: int, prefix: str) -> list[SharedKey]:
        sent.append(("keys", record_ns))
        prefixes.add(prefix)
        return [_key("k", 300 if record_ns >= 300 else 0, 300, first=300)]

    async def _heads(_org: str, _ns: str, prefix: str) -> dict[str, tuple[int, bool]]:
        sent.append(("heads", 0))
        prefixes.add(prefix)
        return {"k": (300, False)}

    monkeypatch.setattr(reads.store, "shared_keys", _keys)
    monkeypatch.setattr(reads.store, "shared_heads", _heads)
    monkeypatch.setattr(reads, "request_scope", lambda: WHOLE_NAMESPACE)
    at, start = await reads.shared_at_each("o", "n", [K, 200])
    assert sent == [("keys", K), ("keys", 200), ("heads", 0)]
    assert at.copies == {"k": SharedCopy("k", 300, "current", None)}
    assert start == SharedSet(oldest=300, before_history=True)
    assert await reads.shared_at("o", "n", K) == at
    assert prefixes == {""}
    # A prefix reaches both statements, so no copy outside it is read or counted.
    await reads.shared_at("o", "n", K, prefix="definition/")
    assert prefixes == {"", "definition/"}


async def test_a_prefix_narrows_both_statements_on_the_sort_key() -> None:
    """With a prefix the history's rows and the current rows are both read under it,
    bound as a value; with none the statements name no key. Fails when a statement reads
    every shared key of the namespace for a caller that asked for one prefix."""
    from server.memory.store import past_time as store

    class _Sent:
        def __init__(self) -> None:
            self.calls: list[tuple[str, dict[str, Any]]] = []

        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            self.calls.append((sql, params))
            return []

    ch: Any = _Sent()
    await store.shared_keys("o", "n", K, "definition/", ch=ch)
    await store.shared_heads("o", "n", "definition/", ch=ch)
    await store.shared_keys("o", "n", K, ch=ch)
    await store.shared_heads("o", "n", ch=ch)
    narrowed, whole = ch.calls[:2], ch.calls[2:]
    for sql, params in narrowed:
        assert "AND startsWith(memory_key, {prefix:String})" in sql
        assert params["prefix"] == "definition/"
    for sql, params in whole:
        assert "startsWith" not in sql and "prefix" not in sql and "prefix" not in params
