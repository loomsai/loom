"""The refusal probe of a read of the past under the Postgres authority
(`refusals.refused_values_many`): one sizes statement for every served key's scopes,
then candidate statements bounded by the pairs of user and fingerprint, each lookup
an equality on the primary key or on the index whose collation it compares in."""

from __future__ import annotations

import re
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.domain.refusals import ANCHOR, inspect, tokens
from server.memory.store import refusals
from server.memory.store.refusals import read_probe

_Rows = list[dict[str, Any]]


class _Conn:
    """Answers each statement of the batch, and of a write's check, from the rows given
    for it and records what each sent, checking that every `$n` it names is bound. A
    write's policy read finds the scopes `sizes` names, and its probe finds nothing."""

    def __init__(
        self,
        sizes: _Rows,
        candidates: Callable[[tuple[Any, ...]], _Rows] = lambda _args: [],
        anchors: Callable[[tuple[Any, ...]], _Rows] = lambda _args: [],
    ) -> None:
        self.answers = {
            refusals._PG_SIZES: lambda _args: sizes,
            refusals._PG_CANDIDATES: candidates,
            refusals._PG_ANCHORS: anchors,
            refusals._PG_POLICY: lambda _args: sizes,
            refusals._PG_PROBE: lambda _args: [],
        }
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *args: Any) -> _Rows:
        assert max(int(n) for n in re.findall(r"\$(\d+)", sql)) == len(args)
        self.sent.append((sql, args))
        return self.answers[sql](args)

    def of(self, sql: str) -> list[tuple[Any, ...]]:
        return [args for sent, args in self.sent if sent == sql]


@pytest.fixture
def acquired(monkeypatch: pytest.MonkeyPatch) -> Callable[[_Conn], list[_Conn]]:
    """Hands `conn` out as the pooled connection; the list holds one entry per acquire."""

    def _hand_out(conn: _Conn) -> list[_Conn]:
        taken: list[_Conn] = []

        @asynccontextmanager
        async def _connection() -> AsyncIterator[_Conn]:
            taken.append(conn)
            yield conn

        monkeypatch.setattr(refusals.pg, "connection", _connection)
        return taken

    return _hand_out


def _holds(held_kind: str, holder: str, kind: str = "value", units: int = 0) -> dict[str, Any]:
    return {"held_kind": held_kind, "holder": holder, "kind": kind, "units": units}


def _value(text: str) -> tuple[str, int, str]:
    (fingerprint,) = inspect(text)[0]
    return fingerprint


def _identity_leg(args: tuple[Any, ...]) -> set[tuple[Any, ...]]:
    return set(zip(*args[2:7], strict=True))


def _user_leg(args: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    return list(zip(*args[7:11], strict=True))


def _namespace_leg(args: tuple[Any, ...]) -> list[tuple[Any, ...]]:
    return list(zip(*args[11:14], strict=True))


def _note(user: str, erasure_only: bool) -> str:
    # Eleven tokens: longer than ANCHOR, so a scope that holds an anchor looks for it.
    state = "kept" if erasure_only else "live"
    return f"the note {user} {state} about the quarterly plan and the budget"


async def test_the_batch_sends_a_fixed_number_of_statements(
    acquired: Callable[[_Conn], list[_Conn]],
) -> None:
    """Forty probes over twenty users, each user's served and erasure-only texts: one
    sizes statement for all their scopes, then one candidate statement holding only the
    probes of the two users whose scopes hold a row, one anchor statement and one
    passage statement, on one connection. Each identity tuple carries its own probe's
    user, an erasure-only probe's fingerprint gets no point-deletion tuple, a scope the
    sizes statement found empty is not looked up, and a row under a user's point
    deletion is credited to that user's probe that is not erasure-only alone."""
    users = [f"u{n:02d}" for n in range(20)]
    probes = [
        read_probe(("o", "ns", user), [_note(user, only)], erasure_only=only)
        for user in users
        for only in (False, True)
    ]
    kept = _note("u07", True)
    anchor = sha256_value(tokens(kept)[:ANCHOR])
    conn = _Conn(
        [
            # A point deletion of u03's: outside u03's erasure-only probe.
            _holds("identity", "u03"),
            _holds("identity", "u03", "literal", 3),
            # An erasure of u07's: in both of u07's probes.
            _holds("erased_identity", "u07"),
            _holds("erased_identity", "u07", "anchor", 10),
            # A point deletion of u07's, which the candidates match.
            _holds("identity", "u07"),
        ],
        candidates=lambda _args: [
            {**_holds("identity", "u07"), "digest": _value(_note("u07", False))[2]}
        ],
        anchors=lambda _args: [
            {"held_kind": "erased_identity", "holder": "u07", "digest": anchor, "units": [10]}
        ],
    )
    taken = acquired(conn)
    matched = await refusals.refused_values_many(probes)
    assert [probe.key[2] for probe, hit in zip(probes, matched, strict=True) if hit] == ["u07"]
    assert matched[users.index("u07") * 2] is True  # the probe that is not erasure-only
    assert len(taken) == 1
    assert [sql for sql, _ in conn.sent] == [
        refusals._PG_SIZES,
        refusals._PG_CANDIDATES,
        refusals._PG_ANCHORS,
        refusals._PG_CANDIDATES,
    ]
    (sizes,) = conn.of(refusals._PG_SIZES)
    assert sizes == ("o", "ns", users, 11, ANCHOR)
    assert "erasure_ledger" not in refusals._PG_SIZES
    candidates = conn.of(refusals._PG_CANDIDATES)[0]
    identity = _identity_leg(candidates)
    assert ("identity", "u07", *_value(_note("u07", False))) in identity
    assert ("erased_identity", "u07", *_value(kept)) in identity
    assert ("identity", "u07", *_value(kept)) not in identity
    # u03's erasure-only probe reaches no row of the scope it is in.
    assert not [t for t in identity if t[2:] == _value(_note("u03", True))]
    assert {("identity", "u03"), ("erased_identity", "u07"), ("identity", "u07")} == {
        t[:2] for t in identity
    }
    # No deletion of a user everywhere and nothing in the namespace's scope.
    assert _user_leg(candidates) == [] and _namespace_leg(candidates) == []
    (anchors,) = conn.of(refusals._PG_ANCHORS)
    # Only u07's erasure-only probe is still unmatched, and it looks only for erasures.
    assert anchors[2] == 11
    own = list(zip(*anchors[3:6], strict=True))
    assert own and {t[:2] for t in own} == {("erased_identity", "u07")}
    assert anchors[6:] == ([], [], [])
    passages = conn.of(refusals._PG_CANDIDATES)[1]
    assert {t[:2] for t in _identity_leg(passages)} == {("erased_identity", "u07")}
    assert {t[2:4] for t in _identity_leg(passages)} == {("literal", 10)}


def _values(count: int) -> list[str]:
    return [f"value-{n}" for n in range(count)]


@pytest.mark.parametrize(("count", "statements"), [(2000, 1), (2001, 2)])
async def test_candidates_are_chunked_by_user_fingerprint_pair(
    acquired: Callable[[_Conn], list[_Conn]], count: int, statements: int
) -> None:
    """A statement binds up to 2,000 pairs of user and fingerprint, each in the user's
    erasure, point deletion and deletion everywhere and once in the namespace's scope:
    2,000 fingerprints of one user send one statement, 2,001 send two."""
    conn = _Conn(
        [
            _holds("identity", "u1"),
            _holds("erased_identity", "u1"),
            _holds("user_id", "u1"),
            _holds("namespace", ""),
        ]
    )
    acquired(conn)
    probe = read_probe(("o", "ns", "u1"), _values(count), erasure_only=False)
    assert await refusals.refused_values_many([probe]) == [False]
    sent = conn.of(refusals._PG_CANDIDATES)
    assert len(sent) == statements
    first = sent[0]
    kinds = [scope for scope, *_ in _identity_leg(first)]
    assert (kinds.count("erased_identity"), kinds.count("identity")) == (2000, 2000)
    assert (len(_user_leg(first)), len(_namespace_leg(first))) == (2000, 2000)
    assert sum(len(_user_leg(args)) for args in sent) == count


async def test_the_namespace_leg_binds_a_fingerprint_of_many_users_once(
    acquired: Callable[[_Conn], list[_Conn]],
) -> None:
    """1,000 fingerprints under each of two users send one statement: each user's
    deletion everywhere takes their pairs, and the namespace's scope each fingerprint
    once."""
    conn = _Conn([_holds("user_id", "a"), _holds("user_id", "b"), _holds("namespace", "")])
    acquired(conn)
    probes = [read_probe(("o", "ns", u), _values(1000), erasure_only=False) for u in ("a", "b")]
    assert await refusals.refused_values_many(probes) == [False, False]
    (args,) = conn.of(refusals._PG_CANDIDATES)
    assert len(_user_leg(args)) == 2000
    shared = _namespace_leg(args)
    assert len(shared) == len(set(shared)) == 1000


async def test_the_batch_sends_nothing_without_a_value(
    acquired: Callable[[_Conn], list[_Conn]],
) -> None:
    conn = _Conn([])
    taken = acquired(conn)
    probes = [read_probe(("o", "ns", "u1"), [], erasure_only=False)] * 2
    assert await refusals.refused_values_many(probes) == [False, False]
    assert taken == [] and conn.sent == []


async def test_a_page_whose_scopes_hold_nothing_sends_only_the_sizes_statement(
    acquired: Callable[[_Conn], list[_Conn]],
) -> None:
    conn = _Conn([])
    acquired(conn)
    probes = [
        read_probe(("o", "ns", user), [_note(user, False)], erasure_only=False)
        for user in ("u1", "u2", "u3")
    ]
    assert await refusals.refused_values_many(probes) == [False, False, False]
    assert [sql for sql, _ in conn.sent] == [refusals._PG_SIZES]


async def test_a_scope_that_holds_only_values_sends_only_value_candidates(
    acquired: Callable[[_Conn], list[_Conn]],
) -> None:
    """A scope that holds a row but no literal length and no anchor is matched on whole
    values alone, for its own user's probes, and sends no anchor or passage lookup. The
    scopes that hold nothing bind empty arrays."""
    conn = _Conn([_holds("user_id", "u2")])
    acquired(conn)
    probes = [
        read_probe(("o", "ns", user), [_note(user, False)], erasure_only=False)
        for user in ("u1", "u2", "u3")
    ]
    assert await refusals.refused_values_many(probes) == [False, False, False]
    assert [sql for sql, _ in conn.sent] == [refusals._PG_SIZES, refusals._PG_CANDIDATES]
    (args,) = conn.of(refusals._PG_CANDIDATES)
    assert _user_leg(args) == [("u2", *_value(_note("u2", False)))]
    assert args[2:7] == ([],) * 5 and args[11:] == ([],) * 3


def _legs(sql: str, between: str) -> list[str]:
    return [leg.strip() for leg in sql.split(between)]


def test_the_candidate_statement_looks_up_the_identity_scopes_by_the_whole_key() -> None:
    """A user's own scopes are an equality on every column of the primary key, compared
    in the columns' own collations, which the primary key holds."""
    identity, _, _ = _legs(refusals._PG_CANDIDATES, "UNION ALL")
    lookup = identity[identity.index("CROSS JOIN LATERAL") :]
    assert lookup.endswith("LIMIT 1) AS hit")
    for column, bound in [
        ("org", "$1"),
        ("scope_kind", "t.scope_kind"),
        ("scope_value", "$2"),
        ("user_id", "t.user_id"),
        ("kind", "t.kind"),
        ("units", "t.units"),
        ("digest", "t.digest"),
    ]:
        assert f"r.{column} = {bound}" in lookup
    assert "COLLATE" not in identity


def test_the_user_id_leg_binds_the_scope_value_not_the_user() -> None:
    """A deletion of a user everywhere records each captured row under that row's own
    user_id, other users' and '-' rows too, so the scope is looked up by its value, the
    probed user, and never by the user_id column; the namespace's scope likewise."""
    _, everywhere, namespace = _legs(refusals._PG_CANDIDATES, "UNION ALL")
    assert "r.scope_kind COLLATE \"C\" = 'user_id'" in everywhere
    assert 'r.scope_value COLLATE "C" = t.scope_value' in everywhere
    assert 'r.scope_value COLLATE "C" = $2' in namespace
    for leg in (everywhere, namespace):
        assert "user_id =" not in leg and "r.user_id" not in leg
        for column in ("kind", "digest"):
            assert f'r.{column} COLLATE "C" = t.{column}' in leg
        assert "r.units = t.units" in leg


def test_the_anchor_statement_binds_the_digest_before_the_units() -> None:
    """Every anchor lookup is an equality on the scope and the digest in the C collation
    of memory_refusals_by_anchor, then the units bounded from above; `kind = 'anchor'`
    is in the column's collation, so the index's predicate holds for it. A lookup without
    the user bounds the units inside the aggregate: the index holds user_id before them,
    and a bound in WHERE makes Postgres 18 read memory_refusals_by_fingerprint instead."""
    legs = _legs(refusals._PG_ANCHORS, "UNION ALL")
    assert len(legs) == 3
    for leg in legs:
        for column in ("scope_kind", "scope_value", "digest"):
            assert f'r.{column} COLLATE "C" = ' in leg
        assert "r.kind = 'anchor'" in leg and "r.kind COLLATE" not in leg
        assert re.findall(r"r\.units [<>=]+ \$?\w+", leg) == ["r.units <= $3"]
    assert "r.user_id = t.user_id AND r.kind = 'anchor' AND r.units <= $3) AS a" in legs[0]
    for leg in legs[1:]:
        assert "r.user_id" not in leg
        assert "array_agg(r.units) FILTER (WHERE r.units <= $3) AS units" in leg


def test_a_writes_probe_holds_both_statements_with_their_parameters_apart() -> None:
    """A write's probe is the candidate statement and the anchor statement in one: the
    candidates as they are, and the anchors' parameters past the org and namespace
    numbered after the candidates' 14, so each of the 21 the write binds is used and no
    anchor lookup reads a candidate array."""
    probe = refusals._PG_PROBE
    assert refusals._PG_CANDIDATES in probe
    anchors = probe[probe.index(") UNION ALL SELECT false") :]
    assert anchors.count("r.units <= $15") == 3
    assert {int(n) for n in re.findall(r"\$(\d+)", anchors)} == {1, 2, *range(15, 22)}
    assert {int(n) for n in re.findall(r"\$(\d+)", probe)} == set(range(1, 22))


@pytest.mark.parametrize(
    ("scopes", "erasure_only"),
    [([], False), ([_holds("identity", "u1"), _holds("identity", "u1", "literal", 3)], True)],
    ids=["nothing held", "only a point deletion, erasure-only"],
)
async def test_a_write_whose_checked_scopes_hold_nothing_sends_only_the_policy_read(
    scopes: _Rows, erasure_only: bool
) -> None:
    """Inside the commit's locks a write's check first reads which of its scopes hold a
    row, as the batch does: when none it checks holds one, that read is its only
    statement. An erasure-only check does not check the point deletions' scope."""
    note = _note("u1", erasure_only)
    conn = _Conn(scopes)
    key = ("o", "ns", "u1")
    assert not await refusals._matches_postgres(
        conn, key, [inspect(note)], erasure_only=erasure_only
    )
    args = ("o", "ns", ["u1"], 11, ANCHOR, refusals._ERASURE_ROWS)
    assert conn.sent == [(refusals._PG_POLICY, args)]
    assert refusals._PG_SIZES in refusals._PG_POLICY


@pytest.mark.parametrize("erasure_only", [False, True])
async def test_a_writes_probe_binds_only_the_scopes_that_hold_a_row(erasure_only: bool) -> None:
    """A write's probe looks its fingerprints up only in the scopes the policy read found
    holding a row, so a scope that holds nothing costs no lookup and no bound array:
    here the user's point deletions, which an erasure-only check skips, and the
    namespace's scope, which holds only whole values, so no anchor is looked up."""
    note = _note("u1", erasure_only)
    conn = _Conn([_holds("identity", "u1"), _holds("namespace", "")])
    key = ("o", "ns", "u1")
    assert not await refusals._matches_postgres(
        conn, key, [inspect(note)], erasure_only=erasure_only
    )
    assert [sql for sql, _ in conn.sent] == [refusals._PG_POLICY, refusals._PG_PROBE]
    (probe,) = conn.of(refusals._PG_PROBE)
    own = set() if erasure_only else {("identity", "u1", *_value(note))}
    assert _identity_leg(probe) == own
    assert _user_leg(probe) == [] and _namespace_leg(probe) == [_value(note)]
    assert probe[15:] == ([],) * 6


def _cte(sql: str, name: str) -> str:
    start = sql.index(f"\n{name}")
    return sql[start : sql.index("\n)", start)]


def test_the_user_id_and_namespace_legs_compare_in_the_index_collation() -> None:
    """memory_refusals_by_fingerprint holds its text keys in the C collation, and
    Postgres uses an index column only for a comparison in its own collation: every
    lookup of a deletion everywhere or of the namespace's scope compares in it, and a
    lookup of a user's own scopes in the primary key's."""
    wide = [
        _cte(refusals._PG_SIZES, "wide AS"),
        _cte(refusals._PG_SIZES, "wide_lengths"),
        refusals._PG_SIZES[refusals._PG_SIZES.index("FROM wide w\n") :],
        *_legs(refusals._PG_CANDIDATES, "UNION ALL")[1:],
    ]
    for part in wide:
        compared = re.findall(r"r\.(scope_kind|scope_value|kind|digest)\b( COLLATE \"C\")?", part)
        assert compared and all(collation for _, collation in compared), part
    own = [_cte(refusals._PG_SIZES, "own AS"), _cte(refusals._PG_SIZES, "own_lengths")]
    for part in own:
        assert "COLLATE" not in part


def test_the_sizes_statement_reads_lengths_by_a_loose_scan() -> None:
    """Each literal length is one descent past the last one found: up to ANCHOR among
    the literals, above it among the 'unmarked' hints. No statement walks the marked
    literals or every value row, and a scope's rows and anchors are read up to their
    first entry."""
    sql = refusals._PG_SIZES
    assert sql.lstrip().startswith("WITH RECURSIVE")
    assert "('literal'::text, 0, least($4::integer, $5::integer))" in sql
    assert "('unmarked', $5::integer, $4::integer)" in sql
    for cte in ("own_lengths", "wide_lengths"):
        part = _cte(sql, cte)
        assert part.count("SELECT min(r.units)") == 2
        assert "r.units > l.units AND r.units <= l.upto" in part
        assert f"FROM {cte} l WHERE l.units IS NOT NULL" in part
    assert "anchored" not in sql and "DISTINCT" not in sql and "kind = 'value'" not in sql
    assert sql.count(") IS NOT NULL\n),") == 2 and "LIMIT" not in sql
    assert len(re.findall(r"'anchor'\s+AND r\.units <= \$4\) AS a", sql)) == 2
