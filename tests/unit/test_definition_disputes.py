"""memory.definitions.disputes: the names two or more live namespace-wide definitions hold
with text that differs, derived from the stored rows at each read and bounded on what it
compares and what it serves."""

from __future__ import annotations

import asyncio
import json
import random
import uuid
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.core import ch as core_ch
from server.core.errors import ValidationError
from server.core.hashing import served_content_sha256
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_lifecycle import MemoryDefinitionsDisputesInput
from server.memory.app import definition_disputes as disputes
from server.memory.app.sensitivity_level import ON_LOOP_CHARS
from server.memory.domain import definition_disputes as domain
from server.memory.domain.definition_check import SharedDefinition, Source, source_lapse
from server.memory.domain.definition_disputes import Claim, dispute_candidates, name_groups
from server.memory.domain.promotion_source import promotion_source
from server.memory.domain.trust import verification_state
from server.memory.store import MemoryRow, definition_claims
from server.observability.event_args import IDENTIFIER_KEYS, TEXT_KEYS, project_args
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

NOW = datetime(2026, 10, 1)
THIRTY = {"term": "Active user", "body": "Signed in during the last 30 days."}
NINETY = {"term": "active  USER", "body": "Signed in during the last 90 days."}


def _id(key: str) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, key))


def _head(key: str, value: Any, **over: Any) -> MemoryRow:
    base: dict[str, Any] = {
        "memory_id": _id(key),
        "org": "o",
        "namespace": "n",
        "agent": "-",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "definition",
        "value": value,
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 9, 12, tzinfo=UTC),
        "expires_at": None,
    }
    return MemoryRow(**{**base, **over})


def _claim(key: str, value: Any, **over: Any) -> Claim | None:
    head = _head(key, value, **over)
    return disputes.head_claim(head, NOW)


def _claims(*pairs: tuple[str, Any]) -> list[Claim]:
    made = [_claim(key, value) for key, value in pairs]
    assert all(made), "every fixture row is a claim"
    return [c for c in made if c is not None]


# What `definition_heads` returns of a located row.
HEAD_COLUMNS = ("memory_key", "memory_id", "version", "redacted")


def named(row: dict[str, Any]) -> dict[str, Any]:
    """A located row as `definition_claims` returns it."""
    return {k: v for k, v in row.items() if k != "redacted"}


def _located(head: MemoryRow) -> dict[str, Any]:
    """`head` as the locate reads it: its key, id and version, whether it is redacted,
    and its names alone, withheld for a `high` row and for names past the
    per-definition bound."""
    value = head.value if isinstance(head.value, dict) else {}
    term = value["term"] if isinstance(value.get("term"), str) else ""
    aliases_raw = json.dumps(value["aliases"]) if "aliases" in value else ""
    if head.sensitivity == "high" or len(term) + len(aliases_raw) > ON_LOOP_CHARS:
        term = aliases_raw = ""
    return {
        "memory_key": head.memory_key,
        "memory_id": head.memory_id,
        "version": head.version,
        "redacted": head.redacted_at is not None,
        "value_len": len(json.dumps(head.value)),
        "expires_at": head.expires_at,
        "valid_to": head.valid_to,
        "invalid_at": head.invalid_at,
        "term": term,
        "aliases_raw": aliases_raw,
    }


@pytest.fixture
def namespace(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A namespace's heads by key. The locate's two statements (`located`, the heads on
    key columns, and `names`, their names) answer from them unless `located` holds the
    rows it read (a head rewritten before the claims are read), and `names` has no row
    for a key in `unnamed`; `asked` is each head read's keys and `order` the calls in the
    order they ran. `allowlist` holds the namespace's live allowed pairs and `excepted`
    the keys each exception read named. `requests` is what the report plane serves the
    caller by claim key and `requested` the claims each read of it named."""
    state: dict[str, Any] = {"heads": {}, "located": None, "asked": [], "order": [], "limit": 0}
    state.update(allowlist=[], excepted=[], unnamed=set(), requests={}, requested=[])

    def rows() -> list[dict[str, Any]]:
        found = state["located"]
        if found is None:
            found = [_located(h) for h in state["heads"].values() if h.status == "active"]
        return sorted(found, key=lambda r: r["memory_key"])

    async def located(org: str, ns: str, *, scope: Any, limit: int) -> list[dict[str, Any]]:
        assert (org, ns, scope) == ("o", "n", WHOLE_NAMESPACE)
        assert core_ch.sequential_reads_var.get(), "the located heads read sequentially"
        state["order"].append("located")
        state["limit"] = limit
        return [{k: r[k] for k in HEAD_COLUMNS} for r in rows()[:limit]]

    async def names(
        org: str, ns: str, *, scope: Any, heads: list[tuple[str, int]], names_max: int
    ) -> list[dict[str, Any]]:
        assert (org, ns, scope, names_max) == ("o", "n", WHOLE_NAMESPACE, ON_LOOP_CHARS)
        assert core_ch.sequential_reads_var.get(), "the names read sequentially"
        state["order"].append("names")
        found = [r for r in rows() if (str(r["memory_id"]), int(r["version"])) in heads]
        return [named(r) for r in found if r["memory_key"] not in state["unnamed"]]

    async def heads(
        identity: Any, keys: list[str], *, scope: Any, strong: bool, exclude_high_sensitivity: bool
    ) -> list[MemoryRow]:
        assert (identity.agent, identity.user_id, identity.session_id) == ("-", "-", "-")
        assert scope == WHOLE_NAMESPACE and strong and exclude_high_sensitivity
        assert core_ch.sequential_reads_var.get(), "the heads read sequentially"
        if not keys:  # as the store: no key, no statement
            return []
        state["order"].append("heads")
        state["asked"].append(list(keys))
        found = [state["heads"][k] for k in keys if k in state["heads"]]
        return [h for h in found if h.sensitivity != "high"]

    async def admit(org: str, namespaces: list[str], *, owed: int) -> bool:
        from server.memory.store import pg_memory

        assert (org, namespaces, owed) == ("o", ["n"], pg_memory.MEMORY_ROW)
        state["order"].append("barrier")
        return False

    async def exceptions(org: str, ns: str, keys: list[str]) -> list[dict[str, Any]]:
        assert (org, ns) == ("o", "n")
        assert core_ch.sequential_reads_var.get(), "the exceptions read sequentially"
        if len(keys) < 2:  # as the store: no pair, no statement
            return []
        state["order"].append("exceptions")
        state["excepted"].append(list(keys))
        held = set(keys)
        # As the table: a row that names no confirmed hash holds '' for it.
        blank = {"confirmed_sha256_a": "", "confirmed_sha256_b": ""}
        return [
            {**blank, **r}
            for r in state["allowlist"]
            if r["memory_key_a"] in held and r["memory_key_b"] in held
        ]

    async def requests(org: str, ns: str, claims: list[tuple[str, str]]) -> dict[str, Any]:
        assert (org, ns) == ("o", "n")
        assert core_ch.sequential_reads_var.get(), "the requests read sequentially"
        state["requested"].append(list(claims))
        return state["requests"]

    monkeypatch.setattr(disputes, "open_requests_on_claims", requests)
    monkeypatch.setattr(disputes, "definition_heads", located)
    monkeypatch.setattr(disputes, "definition_claims", names)
    disputes._kept.clear()
    monkeypatch.setattr(disputes, "definition_exceptions", exceptions)
    monkeypatch.setattr(memory_repo, "get_many_by_keys", heads)
    monkeypatch.setattr(disputes.pg_validation, "admit", admit)
    monkeypatch.setattr(disputes, "naive_utc_now", lambda: NOW)
    return state


def _put(namespace: dict[str, Any], *pairs: tuple[str, Any], **over: Any) -> None:
    for key, value in pairs:
        namespace["heads"][key] = _head(key, value, **over)


async def _read(term: str | None = None) -> Any:
    return await disputes.handle_memory_definitions_disputes(
        MemoryDefinitionsDisputesInput(org="o", namespace="n", term=term)
    )


def _shape(out: Any) -> list[tuple[list[str], list[str]]]:
    return [(d.names, [c.memory_key for c in d.claims]) for d in out.disputes]


# ---- the rule


async def test_two_definitions_of_one_name_with_different_text_are_one_dispute(
    namespace: dict[str, Any],
) -> None:
    (found,) = dispute_candidates(_claims(("definition/a", THIRTY), ("definition/b", NINETY)))
    assert found.names == ("active user",)
    assert [c.memory_key for c in found.claims] == ["definition/a", "definition/b"]

    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    out = await _read()
    assert _shape(out) == [(["active user"], ["definition/a", "definition/b"])]
    assert [c.body for c in out.disputes[0].claims] == [THIRTY["body"], NINETY["body"]]
    assert (out.compared, out.skipped, out.capped, out.unread_names) == (2, 0, False, [])


def test_two_definitions_sharing_a_term_and_an_alias_are_served_once() -> None:
    a = {**THIRTY, "aliases": ["AU"]}
    b = {**NINETY, "aliases": ["au "]}
    (found,) = dispute_candidates(_claims(("definition/a", a), ("definition/b", b)))
    assert found.names == ("active user", "au")
    assert len(found.claims) == 2


def test_a_shared_alias_with_another_holder_is_its_own_dispute() -> None:
    a = {**THIRTY, "aliases": ["AU"]}
    b = {**NINETY, "aliases": ["AU"]}
    c = {"term": "au", "body": "Gold."}
    found = dispute_candidates(
        _claims(("definition/a", a), ("definition/b", b), ("definition/c", c))
    )
    assert [(d.names, [x.memory_key for x in d.claims]) for d in found] == [
        (("active user",), ["definition/a", "definition/b"]),
        (("au",), ["definition/a", "definition/b", "definition/c"]),
    ]


def test_text_that_differs_in_case_or_spacing_is_no_dispute() -> None:
    a = {"term": "ARR", "body": "Yearly  recurring revenue.", "rests_on": ["doc-1"]}
    b = {"term": "arr", "body": " yearly recurring REVENUE. ", "aliases": ["run rate"]}
    assert dispute_candidates(_claims(("definition/a", a), ("definition/b", b))) == []


def test_a_second_key_with_the_same_text_adds_no_dispute() -> None:
    same = _claims(("definition/a", THIRTY), ("definition/a2", dict(THIRTY)))
    assert dispute_candidates(same) == []
    (found,) = dispute_candidates([*same, *_claims(("definition/b", NINETY))])
    assert [c.memory_key for c in found.claims] == ["definition/a", "definition/a2", "definition/b"]


def test_rewriting_one_key_keeps_one_dispute() -> None:
    b = _claims(("definition/b", NINETY))
    (before,) = dispute_candidates([*_claims(("definition/a", THIRTY)), *b])
    rewritten = _claim("definition/a", {**THIRTY, "body": "Signed in this week."}, version=2)
    assert rewritten is not None
    (after,) = dispute_candidates([rewritten, *b])
    assert after.names == before.names
    assert [(c.memory_key, c.version) for c in after.claims] == [
        ("definition/a", 2),
        ("definition/b", 1),
    ]


def test_a_claim_with_no_body_agrees_only_with_an_identical_value() -> None:
    bare = {"term": "ARR", "note": "yearly"}
    same = _claims(("definition/a", bare), ("definition/b", dict(bare)))
    assert same[0].body is None and dispute_candidates(same) == []
    other = _claims(("definition/a", bare), ("definition/b", {"term": "ARR", "note": "Yearly"}))
    assert len(dispute_candidates(other)) == 1
    # A body that spells the other value's hash is still another text.
    spelled = {"term": "ARR", "body": served_content_sha256(bare)}
    assert len(dispute_candidates(_claims(("definition/a", bare), ("definition/b", spelled)))) == 1


@pytest.mark.parametrize(
    "over",
    [
        {"status": "proposed"},
        {"status": "superseded"},
        {"invalid_at": NOW - timedelta(days=1)},
        {"expires_at": NOW},
        {"valid_to": NOW - timedelta(seconds=1)},
        {"status": "conflicted"},
        {"memory_type": "fact"},
    ],
    ids=lambda o: next(iter(o)) + "=" + str(next(iter(o.values()))),
)
def test_a_proposed_superseded_expired_or_ended_row_is_no_claim(over: dict[str, Any]) -> None:
    assert _claim("definition/a", THIRTY) is not None
    assert _claim("definition/a", THIRTY, **over) is None
    assert _claim("note/a", THIRTY) is None, "a row outside definition/ is no claim"


async def test_a_definition_refused_promotion_for_a_taken_name_is_in_a_dispute_with_the_holder(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The holder is shared and the other's promotion was refused: both are current
    rows, and the read looks at no shared copy."""
    ch = RecordingCH().install(monkeypatch)
    _put(namespace, ("definition/holder", THIRTY), ("definition/refused", NINETY))
    out = await _read()
    assert _shape(out) == [(["active user"], ["definition/holder", "definition/refused"])]
    assert ch.calls == [], "no statement beside the locate and the head read"


async def test_a_row_labelled_high_is_skipped_and_never_served(namespace: dict[str, Any]) -> None:
    secret = {"term": "Active user", "body": "token sk-live-1"}
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    _put(namespace, ("definition/z", secret), sensitivity="high")
    out = await _read()
    assert (out.compared, out.skipped) == (2, 1)
    assert namespace["asked"] == [["definition/a", "definition/b"]]
    assert "sk-live-1" not in out.model_dump_json()
    assert _claim("definition/z", secret, sensitivity="high") is None
    # Labelled after the locate: the head read leaves it out and it is not compared.
    namespace["located"] = [
        _located(_head(k, v)) for k, v in (("definition/a", THIRTY), ("definition/z", secret))
    ]
    out = await _read()
    assert (out.disputes, out.compared, out.skipped) == ([], 1, 1)


async def test_a_row_with_no_term_is_skipped(namespace: dict[str, Any]) -> None:
    _put(
        namespace,
        ("definition/a", THIRTY),
        ("definition/none", {"body": "no term"}),
        ("definition/number", {"term": 30}),
        ("definition/blank", {"term": " ​ "}),
        ("definition/text", "Active user: 30 days"),
    )
    out = await _read()
    assert (out.disputes, out.compared, out.skipped) == ([], 1, 4)
    assert namespace["asked"] == [], "no name is held twice: no head is read"


async def test_a_definition_with_malformed_aliases_is_skipped_not_compared(
    namespace: dict[str, Any],
) -> None:
    _put(
        namespace,
        ("definition/a", THIRTY),
        ("definition/b", {**NINETY, "aliases": "au"}),
        ("definition/c", {**NINETY, "aliases": ["au", 7]}),
        ("definition/d", {**NINETY, "aliases": None}),
    )
    out = await _read()
    assert _shape(out) == [(["active user"], ["definition/a", "definition/d"])]
    assert (out.compared, out.skipped) == (2, 2)
    # Text the locate could not parse holds no names either.
    row = {**_located(_head("definition/a", THIRTY)), "aliases_raw": "[1,"}
    assert disputes._located_names(row) is None


async def test_a_row_with_names_past_the_bound_is_skipped(namespace: dict[str, Any]) -> None:
    long = {**NINETY, "aliases": ["x" * ON_LOOP_CHARS]}
    _put(namespace, ("definition/a", THIRTY), ("definition/long", long))
    assert _located(namespace["heads"]["definition/long"])["term"] == ""
    out = await _read()
    assert (out.disputes, out.compared, out.skipped, namespace["asked"]) == ([], 1, 1, [])


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_locate_withholds_the_names_of_a_high_row_and_of_one_past_the_bound() -> None:
    def row(key: str, value: Any, *, version: int = 1, **over: str) -> str:
        cols = {
            "org": "o",
            "namespace": "n",
            "agent": "-",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "memory_type": "definition",
            "value": json.dumps(value),
            "memory_id": _id(key),
            **over,
        }
        quoted = ", ".join("'" + v.replace("'", "\\'") + "'" for v in cols.values())
        return f"INSERT INTO loom.memory ({', '.join(cols)}, version) VALUES ({quoted}, {version})"

    ch = LocalCH(
        ddl("memory"),
        row("definition/a", {"term": "ARR", "aliases": ["run rate"], "body": "x" * 9000}),
        row("definition/high", {"term": "Secret"}, sensitivity="high"),
        row("definition/long", {"term": "Long", "aliases": ["y" * 40]}),
        row("definition/scrubbed", "[REDACTED]", redacted_at="2026-09-12 00:00:00"),
        row("definition/old", {"term": "Old"}),
        row("definition/old", {"term": "Old"}, version=2, status="superseded"),
        row("definition/agent", {"term": "ARR"}, agent="bot"),
        row("definition/fact", {"term": "ARR"}, memory_type="fact"),
        row("note/arr", {"term": "ARR"}),
    )
    heads = await definition_claims.definition_heads(
        "o", "n", scope=WHOLE_NAMESPACE, limit=10, ch=ch
    )
    pairs = [(str(h["memory_id"]), int(h["version"])) for h in heads]
    # The live namespace-wide definitions alone, each at its head, and no part of a value.
    assert [set(h) for h in heads] == [set(HEAD_COLUMNS)] * 4
    assert pairs == [(_id(f"definition/{k}"), 1) for k in ("a", "high", "long", "scrubbed")]
    # A head rewritten in place by a redaction says so.
    assert [bool(h["redacted"]) for h in heads] == [False, False, False, True]
    rows = await definition_claims.definition_claims(
        "o", "n", scope=WHOLE_NAMESPACE, heads=pairs, names_max=40, ch=ch
    )
    assert [(r["memory_key"], r["term"], r["aliases_raw"]) for r in rows] == [
        ("definition/a", "ARR", '["run rate"]'),
        ("definition/high", "", ""),
        ("definition/long", "", ""),
        ("definition/scrubbed", "", ""),
    ]
    assert int(rows[0]["value_len"]) > 9000
    capped = await definition_claims.definition_heads(
        "o", "n", scope=WHOLE_NAMESPACE, limit=2, ch=ch
    )
    assert [h["memory_key"] for h in capped] == ["definition/a", "definition/high"]
    # The names are read for the pairs asked, and never from a row that is not a
    # namespace-wide definition, whatever pair names it.
    one = await definition_claims.definition_claims(
        "o", "n", scope=WHOLE_NAMESPACE, heads=pairs[:1], names_max=40, ch=ch
    )
    assert [r["memory_key"] for r in one] == ["definition/a"]
    others = [(_id("definition/agent"), 1), (_id("note/arr"), 1)]
    assert not await definition_claims.definition_claims(
        "o", "n", scope=WHOLE_NAMESPACE, heads=others, names_max=40, ch=ch
    )


# ---- the bounds


async def test_names_past_the_work_bound_report_capped(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(
        namespace,
        ("definition/a", {"term": "A" * 10}),
        ("definition/b", {"term": "B" * 10}),
        ("definition/c", {"term": "C" * 10}),
    )
    # Each row costs 32 and its ten characters: the bound pays for two.
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", 2 * 42 + 41)
    out = await _read()
    assert (out.compared, out.capped) == (2, True)
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", 3 * 42)
    out = await _read()
    assert (out.compared, out.capped) == (3, False)


async def test_rows_past_the_ceiling_report_capped(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "memory_shared_definitions_max", 2)
    _put(namespace, ("definition/a", THIRTY), ("definition/b", {"term": "B"}))
    out = await _read()
    assert (out.compared, out.capped, namespace["limit"]) == (2, False, 3)
    # A third, which disagrees with the first, is past the ceiling and not compared.
    _put(namespace, ("definition/c", NINETY))
    out = await _read()
    assert (out.disputes, out.compared, out.capped) == ([], 2, True)


async def test_a_located_head_with_no_names_row_reports_capped(namespace: dict[str, Any]) -> None:
    """A merge can drop a located row once a later version of its key is written, before
    the names are read. Fails when the read reports every definition compared."""
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    namespace["unnamed"] = {"definition/b"}
    out = await _read()
    assert (out.disputes, out.compared, out.skipped, out.capped) == ([], 1, 0, True)


async def test_text_past_the_bound_lists_the_unread_names(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    big = "x" * 400
    _put(
        namespace,
        ("definition/a", THIRTY),
        ("definition/b", NINETY),
        ("definition/y", {"term": "Churn", "body": big}),
        ("definition/z", {"term": "churn", "body": big + "!"}),
    )
    sizes = {k: _located(h)["value_len"] for k, h in namespace["heads"].items()}
    names = 4 * 32 + 2 * len("Active user") + 1 + 2 * len("Churn")
    # The bound pays for the names and for one of the two groups' text, whichever.
    monkeypatch.setattr(
        disputes, "DEFINITION_WORK_CHARS", names + sizes["definition/y"] + sizes["definition/z"]
    )
    out = await _read()
    assert _shape(out) == [(["active user"], ["definition/a", "definition/b"])]
    assert (out.unread_names, out.capped) == (["churn"], False)
    assert namespace["asked"] == [["definition/a", "definition/b"]], "the unread text is not read"
    # A call that names it reads it alone.
    out = await _read("CHURN")
    assert _shape(out) == [(["churn"], ["definition/y", "definition/z"])]
    assert out.unread_names == []

    # A value rewritten larger after the locate is not served past the bound either.
    namespace["located"] = [_located(h) for h in namespace["heads"].values()]
    namespace["heads"]["definition/z"] = _head("definition/z", {"term": "churn", "body": big * 9})
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", 3000)
    out = await _read()
    assert _shape(out) == [(["active user"], ["definition/a", "definition/b"])]
    assert out.unread_names == ["churn"]


async def test_a_key_in_two_disputes_is_charged_twice(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(
        namespace,
        ("definition/a", {"term": "Alpha", "aliases": ["Beta"], "body": "one"}),
        ("definition/b", {"term": "alpha", "body": "two"}),
        ("definition/c", {"term": "beta", "body": "three"}),
    )
    located = {k: _located(h) for k, h in namespace["heads"].items()}
    names = sum(32 + len(r["term"]) + len(r["aliases_raw"]) for r in located.values())
    size = {k: r["value_len"] for k, r in located.items()}
    once = size["definition/a"] + size["definition/b"] + size["definition/c"]
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", names + once)
    out = await _read()
    assert _shape(out) == [(["alpha"], ["definition/a", "definition/b"])]
    assert out.unread_names == ["beta"]
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", names + once + size["definition/a"])
    out = await _read()
    assert [d.names for d in out.disputes] == [["alpha"], ["beta"]]
    assert out.unread_names == []


# ---- the scope a definition declares

FINANCE = {**THIRTY, "applies_to": {"team": "Finance"}}
GROWTH = {**NINETY, "applies_to": {"team": "Growth"}}
WEEK = {"term": "Active user", "body": "Signed in this week."}


def _state(*values: Any, checks: int = 99) -> tuple[str, int]:
    """The state of a dispute among `values`, saved under `definition/0`, `definition/1`…"""
    claims = _claims(*((f"definition/{i}", v) for i, v in enumerate(values)))
    return domain.dispute_state(claims, checks=checks)


async def test_a_key_both_declare_with_different_values_reads_as_alternatives(
    namespace: dict[str, Any],
) -> None:
    assert _state(FINANCE, GROWTH) == ("alternatives", 1)
    # Either key separates, whatever the other says.
    cloud = {**THIRTY, "applies_to": {"team": "Finance", "product": "Cloud"}}
    local = {**NINETY, "applies_to": {"team": "finance", "product": "Self-managed"}}
    assert _state(cloud, local) == ("alternatives", 1)
    # A value is compared as a name is: one team written in another case or spacing
    # separates nothing.
    spaced = {**NINETY, "applies_to": {"team": "  FINANCE "}}
    assert _state(FINANCE, spaced) == ("suspected", 1)
    # A blank value declares nothing for its key alone: the other key still separates.
    half = {**THIRTY, "applies_to": {"team": "Finance", "product": " "}}
    assert _state(half, GROWTH) == ("alternatives", 1)
    assert _claims(("definition/a", half))[0].applies_to == (("team", "Finance"),)

    _put(namespace, ("definition/a", FINANCE), ("definition/b", {**GROWTH, "aliases": ["AU"]}))
    (dispute,) = (await _read()).disputes
    assert dispute.state == "alternatives"
    # Each claim serves the scope its definition wrote, trimmed.
    assert [c.applies_to for c in dispute.claims] == [{"team": "Finance"}, {"team": "Growth"}]
    padded = {**NINETY, "applies_to": {"product": " Cloud ", "team": "Growth"}}
    assert _claims(("definition/b", padded))[0].applies_to == (
        ("team", "Growth"),
        ("product", "Cloud"),
    )


async def test_a_scope_on_one_side_only_is_suspected(namespace: dict[str, Any]) -> None:
    assert _state(FINANCE, NINETY) == ("suspected", 1)
    assert _state(THIRTY, GROWTH) == ("suspected", 1)
    assert _state(THIRTY, NINETY) == ("suspected", 1), "no scope at all: what every dispute was"

    _put(namespace, ("definition/a", FINANCE), ("definition/b", NINETY))
    (dispute,) = (await _read()).disputes
    assert dispute.state == "suspected"
    assert [c.applies_to for c in dispute.claims] == [{"team": "Finance"}, {}]


@pytest.mark.parametrize(
    ("one", "other", "invalid"),
    [
        ({"team": "Finance"}, {"product": "Cloud"}, False),
        ({"region": "EU"}, {"region": "US"}, True),
        # A scope with a key the read does not know declares nothing.
        ({"team": "Finance", "region": "EU"}, {"team": "Growth"}, True),
        ({"team": 7}, {"team": "Growth"}, True),
        ({"team": "F" * 65}, {"team": "Growth"}, True),
        ({"team": " ​ "}, {"team": "Growth"}, False),
        ("Finance", {"team": "Growth"}, True),
        (["Finance"], {"team": "Growth"}, True),
    ],
    ids=[
        "disjoint",
        "unknown",
        "unknown-beside-known",
        "number",
        "too-long",
        "blank",
        "text",
        "list",
    ],
)
def test_disjoint_or_unknown_scope_keys_are_suspected(one: Any, other: Any, invalid: bool) -> None:
    a, b = {**THIRTY, "applies_to": one}, {**NINETY, "applies_to": other}
    assert _state(a, b) == ("suspected", 1)
    assert _state(b, a) == ("suspected", 1)
    # A scope the read does not accept says so and serves nothing; a blank one is valid.
    (claim,) = _claims(("definition/x", a))
    assert claim.applies_to_invalid is invalid
    assert not (invalid and claim.applies_to)
    # The longest value that is read does separate.
    edge = {**THIRTY, "applies_to": {"team": "F" * 64}}
    assert _state(edge, GROWTH) == ("alternatives", 1)


def test_alternatives_needs_every_differing_pair_separated() -> None:
    support = {**WEEK, "applies_to": {"team": "Support"}}
    assert _state(FINANCE, GROWTH, support) == ("alternatives", 3)
    # The first and the third differ and both say finance: one pair is not separated.
    also_finance = {**WEEK, "applies_to": {"team": "finance"}}
    assert _state(FINANCE, GROWTH, also_finance) == ("suspected", 2)
    undeclared = _state(FINANCE, GROWTH, WEEK)
    assert undeclared == ("suspected", 2)
    # Two claims that say the same need no separation from each other, only from the rest.
    copy = {**THIRTY, "term": "ACTIVE USER", "applies_to": {"team": "Finance"}}
    assert _state(FINANCE, copy, GROWTH) == ("alternatives", 3)
    assert _state(FINANCE, {**THIRTY, "term": "ACTIVE USER"}, GROWTH) == ("suspected", 3)


async def test_a_pair_past_the_work_bound_stays_suspected(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    support = {**WEEK, "applies_to": {"team": "Support"}}
    assert _state(FINANCE, GROWTH, support, checks=2) == ("suspected", 2)
    assert _state(FINANCE, GROWTH, support, checks=3) == ("alternatives", 3)

    _put(
        namespace,
        ("definition/a", FINANCE),
        ("definition/b", GROWTH),
        ("definition/c", support),
        ("definition/y", {"term": "Churn", "body": "Left.", "applies_to": {"product": "Cloud"}}),
        ("definition/z", {"term": "churn", "body": "Gone.", "applies_to": {"product": "Local"}}),
    )
    located = [_located(h) for h in namespace["heads"].values()]
    read = sum(32 + len(r["term"]) + len(r["aliases_raw"]) + r["value_len"] for r in located)
    pair = disputes._PAIR_CHARS
    # The names and the text are paid for, and three of the four pair checks: the second
    # dispute's one pair is past the bound.
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", read + 4 * pair - 1)
    out = await _read()
    assert [(d.names, d.state) for d in out.disputes] == [
        (["active user"], "alternatives"),
        (["churn"], "suspected"),
    ]
    assert (out.capped, out.unread_names) == (False, []), "both disputes are served whole"
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", read + 4 * pair)
    assert [d.state for d in (await _read()).disputes] == ["alternatives", "alternatives"]
    # Past the bound inside a dispute: its third pair is not checked.
    monkeypatch.setattr(disputes, "DEFINITION_WORK_CHARS", read + 3 * pair - 1)
    assert [d.state for d in (await _read()).disputes] == ["suspected", "suspected"]


async def test_another_task_runs_before_each_disputes_pairs_are_checked(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dispute's pair checks walk its claims on the loop."""
    _put(
        namespace,
        ("definition/a", FINANCE),
        ("definition/b", GROWTH),
        ("definition/y", {"term": "Churn", "body": "Left."}),
        ("definition/z", {"term": "churn", "body": "Gone."}),
    )
    turns = [0]
    done = asyncio.Event()

    async def other() -> None:
        while not done.is_set():
            turns[0] += 1
            await asyncio.sleep(0)

    seen: list[int] = []
    state = disputes.dispute_state
    monkeypatch.setattr(
        disputes,
        "dispute_state",
        lambda claims, **how: seen.append(turns[0]) or state(claims, **how),
    )
    task = asyncio.create_task(other())
    try:
        out = await _read()
    finally:
        done.set()
        await task
    assert [d.state for d in out.disputes] == ["alternatives", "suspected"]
    assert len(seen) == 2 and seen == sorted(set(seen)), "a turn before each dispute"


# ---- a recorded decision that two definitions both apply


def _allowed(key_a: str, value_a: Any, key_b: str, value_b: Any, **over: Any) -> dict[str, Any]:
    """The allowlist row of a decision made on `value_a` under `key_a` and `value_b`
    under `key_b`."""
    row = {
        "memory_key_a": key_a,
        "memory_key_b": key_b,
        "content_sha256_a": served_content_sha256(value_a),
        "content_sha256_b": served_content_sha256(value_b),
        "allowed_at": datetime(2026, 9, 20),
        "allowed_by": "human:ana",
        "reason": "finance counts a longer window",
    }
    return {**row, **over}


def test_an_allowed_pair_counts_only_for_the_claims_it_names() -> None:
    """Fails when an exception for one pair settles another, or when a pair that is
    both separated and allowed stops reading as alternatives."""
    claims = _claims(("definition/0", THIRTY), ("definition/1", NINETY), ("definition/2", WEEK))
    pair = domain.pair_of
    first = {pair("definition/1", "definition/0")}
    assert domain.dispute_state(claims[:2], checks=9, allowed=first) == ("allowed", 1)
    # The third claim differs from both, and no exception names it.
    assert domain.dispute_state(claims, checks=9, allowed=first) == ("suspected", 2)
    every = {pair(a.memory_key, b.memory_key) for a in claims for b in claims if a != b}
    assert domain.dispute_state(claims, checks=9, allowed=every) == ("allowed", 3)
    assert domain.dispute_state(claims, checks=2, allowed=every) == ("suspected", 2)
    # Scope separates the first two; the exception covers the pairs it does not.
    scoped = _claims(("definition/0", FINANCE), ("definition/1", GROWTH), ("definition/2", WEEK))
    rest = {pair("definition/0", "definition/2"), pair("definition/1", "definition/2")}
    assert domain.dispute_state(scoped, checks=9, allowed=rest) == ("allowed", 3)
    assert domain.dispute_state(scoped[:2], checks=9, allowed=every) == ("alternatives", 1)


def test_an_exception_holds_while_both_hashes_are_the_claims() -> None:
    """Fails when an exception recorded on another text, on one side or both, or one
    without a hash, still allows its pair."""
    by_key = {c.memory_key: c for c in _claims(("definition/a", THIRTY), ("definition/b", NINETY))}

    def held(**over: Any) -> bool:
        row = _allowed("definition/a", THIRTY, "definition/b", NINETY, **over)
        return domain.holds(domain.PairException(**row), by_key)

    assert held()
    assert not held(content_sha256_a=served_content_sha256(WEEK))
    assert not held(content_sha256_b=served_content_sha256(WEEK))
    assert not held(content_sha256_a="", content_sha256_b="")
    assert not held(content_sha256_b="")
    assert not held(memory_key_b="definition/gone")
    # The hashes are compared in key order: one swapped is another text on each side.
    swapped = {"content_sha256_a": served_content_sha256(NINETY)}
    assert not held(**swapped, content_sha256_b=served_content_sha256(THIRTY))


async def test_an_allowed_pair_reads_allowed_until_either_text_changes(
    namespace: dict[str, Any],
) -> None:
    """Fails when a current exception leaves its dispute suspected, when an edit to
    either definition leaves it allowed, or when the exception is not served."""
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    namespace["allowlist"] = [_allowed("definition/a", THIRTY, "definition/b", NINETY)]
    (dispute,) = (await _read()).disputes
    assert dispute.state == "allowed"
    (served,) = dispute.exceptions
    assert served.model_dump() == {
        "memory_key_a": "definition/a",
        "memory_key_b": "definition/b",
        "allowed_at": datetime(2026, 9, 20),
        "allowed_by": "human:ana",
        "reason": "finance counts a longer window",
        "current": True,
    }
    assert namespace["order"] == ["barrier", "located", "names", "heads", "exceptions"]
    assert namespace["excepted"] == [["definition/a", "definition/b"]]

    for key, value in (("definition/a", THIRTY), ("definition/b", NINETY)):
        _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
        _put(namespace, (key, {**value, "body": "Signed in during the last 60 days."}))
        (dispute,) = (await _read()).disputes
        assert dispute.state == "suspected", key
        assert [e.current for e in dispute.exceptions] == [False], key


async def test_another_claim_under_the_name_leaves_the_dispute_suspected(
    namespace: dict[str, Any],
) -> None:
    """Fails when an exception for two of three differing definitions settles the name."""
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY), ("definition/c", WEEK))
    namespace["allowlist"] = [_allowed("definition/a", THIRTY, "definition/b", NINETY)]
    (dispute,) = (await _read()).disputes
    assert dispute.state == "suspected"
    assert [e.current for e in dispute.exceptions] == [True]


async def test_a_pair_allowed_without_hashes_is_no_exception(namespace: dict[str, Any]) -> None:
    """Fails when a pair allowed while resolving a conflict, which holds no hash, allows
    a definition dispute or is served as a decision about it."""
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    blank = {"content_sha256_a": "", "content_sha256_b": ""}
    namespace["allowlist"] = [_allowed("definition/a", THIRTY, "definition/b", NINETY, **blank)]
    (dispute,) = (await _read()).disputes
    assert (dispute.state, dispute.exceptions) == ("suspected", [])


async def test_an_exception_is_served_on_the_dispute_that_holds_both_keys(
    namespace: dict[str, Any],
) -> None:
    """Fails when an exception that joins keys of two disputes is served on either, or
    when the read asks for pairs with no dispute to serve."""
    assert (await _read()).disputes == [] and namespace["excepted"] == []
    _put(
        namespace,
        ("definition/a", THIRTY),
        ("definition/b", NINETY),
        ("definition/y", {"term": "Churn", "body": "Left."}),
        ("definition/z", {"term": "churn", "body": "Gone."}),
    )
    namespace["allowlist"] = [
        _allowed("definition/a", THIRTY, "definition/y", {"term": "Churn", "body": "Left."}),
        _allowed("definition/y", {"term": "Churn", "body": "Left."}, "definition/z", None)
        | {"content_sha256_b": served_content_sha256({"term": "churn", "body": "Gone."})},
    ]
    out = await _read()
    assert [(d.names, d.state, len(d.exceptions)) for d in out.disputes] == [
        (["active user"], "suspected", 0),
        (["churn"], "allowed", 1),
    ]
    assert namespace["excepted"] == [
        ["definition/a", "definition/b", "definition/y", "definition/z"]
    ]


# ---- the period a definition declares, its note, and a scope that is not valid


def _scoped(value: Any, **applies_to: Any) -> dict[str, Any]:
    return {**value, "applies_to": applies_to}


def _one(value: Any) -> Claim:
    (claim,) = _claims(("definition/x", value))
    return claim


UNTIL_2024 = _scoped(THIRTY, effective_to="2024-12-31")
FROM_2025 = _scoped(NINETY, effective_from="2025-01-01")


async def test_non_overlapping_periods_read_as_alternatives(namespace: dict[str, Any]) -> None:
    """Fails when two definitions whose periods share no day stay suspected, or when a
    claim does not serve the dates its definition wrote."""
    old = _scoped(THIRTY, effective_from="2023-01-01", effective_to="2024-12-31")
    new = _scoped(NINETY, effective_from=" 2025-01-01 ", effective_to="2025-12-31")
    assert _state(old, new) == ("alternatives", 1)
    assert _state(new, old) == ("alternatives", 1)
    assert _one(new).period == (date(2025, 1, 1), date(2025, 12, 31))
    # One team in two periods is separated by the periods.
    before = _scoped(THIRTY, team="Finance", effective_to="2024-12-31")
    after = _scoped(NINETY, team="finance", effective_from="2025-01-01")
    assert _state(before, after) == ("alternatives", 1)
    # Two teams in periods that overlap are separated by the teams.
    finance = _scoped(THIRTY, team="Finance", effective_from="2024-01-01")
    growth = _scoped(NINETY, team="Growth", effective_from="2024-06-01")
    assert _state(finance, growth) == ("alternatives", 1)

    _put(namespace, ("definition/a", old), ("definition/b", new))
    (dispute,) = (await _read()).disputes
    assert dispute.state == "alternatives"
    assert [c.applies_to for c in dispute.claims] == [
        {"effective_from": "2023-01-01", "effective_to": "2024-12-31"},
        {"effective_from": "2025-01-01", "effective_to": "2025-12-31"},
    ]
    assert [c.applies_to_invalid for c in dispute.claims] == [False, False]


def test_overlapping_periods_stay_suspected() -> None:
    """Fails when two periods that share a day separate their definitions."""
    year = _scoped(THIRTY, effective_from="2024-01-01", effective_to="2024-12-31")
    later = _scoped(NINETY, effective_from="2024-06-01", effective_to="2025-06-30")
    assert _state(year, later) == ("suspected", 1)
    assert _state(later, year) == ("suspected", 1)
    inside = _scoped(NINETY, effective_from="2024-03-01", effective_to="2024-03-31")
    assert _state(year, inside) == ("suspected", 1)
    # Both declare the same single day.
    day = {"effective_from": "2024-05-05", "effective_to": "2024-05-05"}
    assert _state(_scoped(THIRTY, **day), _scoped(NINETY, **day)) == ("suspected", 1)


def test_a_period_on_one_side_only_stays_suspected() -> None:
    """Fails when a period only one definition declares separates the two."""
    assert _state(UNTIL_2024, NINETY) == ("suspected", 1)
    assert _state(THIRTY, FROM_2025) == ("suspected", 1)
    # A period on one side and a team on the other share no declared key.
    assert _state(UNTIL_2024, GROWTH) == ("suspected", 1)
    assert _state(GROWTH, UNTIL_2024) == ("suspected", 1)


def test_a_shared_end_day_overlaps() -> None:
    """Fails when a period's last day is read as outside it: one definition ends on the
    day the other starts."""
    ends = _scoped(THIRTY, effective_from="2024-01-01", effective_to="2024-12-31")
    same_day = _scoped(NINETY, effective_from="2024-12-31", effective_to="2025-12-31")
    assert _state(ends, same_day) == ("suspected", 1)
    assert _state(same_day, ends) == ("suspected", 1)
    next_day = _scoped(NINETY, effective_from="2025-01-01", effective_to="2025-12-31")
    assert _state(ends, next_day) == ("alternatives", 1)


def test_an_open_end_on_one_side_overlaps_everything_after_its_start() -> None:
    """Fails when a period with no last day is read as ending."""
    since = _scoped(THIRTY, effective_from="2024-01-01")
    far = _scoped(NINETY, effective_from="2090-01-01", effective_to="2090-12-31")
    assert _state(since, far) == ("suspected", 1)
    assert _state(far, since) == ("suspected", 1)
    reaches = _scoped(NINETY, effective_from="2020-01-01", effective_to="2024-01-01")
    assert _state(since, reaches) == ("suspected", 1)
    # Only what ends before it starts is apart from it.
    earlier = _scoped(NINETY, effective_from="2020-01-01", effective_to="2023-12-31")
    assert _state(since, earlier) == ("alternatives", 1)
    assert _state(earlier, since) == ("alternatives", 1)


def test_two_open_ended_periods_that_face_away_do_not_overlap() -> None:
    """Fails when a last day on one side and a later first day on the other separate
    nothing, or when two periods open on the same side do."""
    assert _state(UNTIL_2024, FROM_2025) == ("alternatives", 1)
    assert _state(FROM_2025, UNTIL_2024) == ("alternatives", 1)
    assert (_one(UNTIL_2024).period, _one(FROM_2025).period) == (
        (None, date(2024, 12, 31)),
        (date(2025, 1, 1), None),
    )
    # The two face each other: every day from 2024-06-01 to 2024-12-31 is in both.
    assert _state(UNTIL_2024, _scoped(NINETY, effective_from="2024-06-01")) == ("suspected", 1)
    assert _state(FROM_2025, _scoped(THIRTY, effective_from="2030-01-01")) == ("suspected", 1)
    assert _state(UNTIL_2024, _scoped(NINETY, effective_to="2010-01-01")) == ("suspected", 1)


async def test_a_note_is_served_and_never_compared(namespace: dict[str, Any]) -> None:
    """Fails when a note separates two definitions, stops a team from separating them,
    or is missing from the scope a claim serves."""
    noted = _scoped(THIRTY, note="  Finance counts a longer window.  ")
    assert _state(noted, _scoped(NINETY, note="Growth reports weekly.")) == _state(THIRTY, NINETY)
    claim = _one(noted)
    assert claim.applies_to == (("note", "Finance counts a longer window."),)
    assert (claim.scope, claim.period, claim.applies_to_invalid) == ((), None, False)
    assert _state(_scoped(THIRTY, team="Finance", note="why"), GROWTH) == _state(FINANCE, GROWTH)
    # The longest note that is read, and one character more.
    assert _state(_scoped(THIRTY, team="Finance", note="n" * 500), GROWTH) == ("alternatives", 1)
    assert _one(_scoped(THIRTY, team="Finance", note="n" * 501)).applies_to_invalid

    every = {
        "note": "The window grew in 2025.",
        "effective_to": "2024-12-31",
        "effective_from": "2024-01-01",
        "product": " Cloud ",
        "team": "Finance",
    }
    _put(namespace, ("definition/a", _scoped(THIRTY, **every)), ("definition/b", NINETY))
    (dispute,) = (await _read()).disputes
    assert dispute.state == "suspected"
    # The five keys in their fixed order, each as written, trimmed.
    assert list(dispute.claims[0].applies_to.items()) == [
        ("team", "Finance"),
        ("product", "Cloud"),
        ("effective_from", "2024-01-01"),
        ("effective_to", "2024-12-31"),
        ("note", "The window grew in 2025."),
    ]


@pytest.mark.parametrize(
    "day",
    ["2025-02-30", "20250101", "2025-1-1", 20250101, "2025-01-01" + " " * 55],
    ids=["no-such-day", "no-dashes", "short-month", "number", "65-characters"],
)
@pytest.mark.parametrize("end", ["effective_from", "effective_to"])
def test_a_malformed_date_declares_nothing_and_marks_the_claim_invalid(day: Any, end: str) -> None:
    """Fails when a scope with a date the read does not accept still separates by its
    team, or when its claim does not say the scope is not valid."""
    bad = _scoped(THIRTY, team="Finance", **{end: day})
    claim = _one(bad)
    assert (claim.applies_to, claim.scope, claim.period) == ((), (), None)
    assert claim.applies_to_invalid
    assert _state(bad, GROWTH) == ("suspected", 1)
    assert _state(GROWTH, bad) == ("suspected", 1)
    # The same team beside a day of the calendar does separate.
    fine = _scoped(THIRTY, team="Finance", **{end: "2025-02-28"})
    assert _state(fine, GROWTH) == ("alternatives", 1)


async def test_an_end_before_its_start_marks_the_claim_invalid(namespace: dict[str, Any]) -> None:
    """Fails when a period that ends before it starts is read as a period, or when its
    team still separates."""
    days = {"effective_from": "2025-01-02", "effective_to": "2025-01-01"}
    backwards = _scoped(THIRTY, team="Finance", **days)
    assert _state(backwards, GROWTH) == ("suspected", 1)
    assert _state(backwards, _scoped(NINETY, effective_from="2030-01-01")) == ("suspected", 1)
    # A period of one day is a period.
    one_day = _scoped(THIRTY, effective_from="2025-01-02", effective_to="2025-01-02")
    assert not _one(one_day).applies_to_invalid

    _put(namespace, ("definition/a", backwards), ("definition/b", GROWTH))
    (dispute,) = (await _read()).disputes
    assert dispute.state == "suspected"
    assert [(c.applies_to, c.applies_to_invalid) for c in dispute.claims] == [
        ({}, True),
        ({"team": "Growth"}, False),
    ]


def test_an_unknown_key_marks_the_claim_invalid_and_a_blank_value_does_not() -> None:
    """Fails when a scope the read cannot accept is served as declaring something or
    without its flag, or when a blank value flags a scope or hides the keys beside it."""
    not_valid: list[Any] = [
        {"team": "Finance", "region": "EU"},
        {"team": "Finance", "efective_from": "2025-01-01"},
        {"team": "Finance", "note": 5},
        {"team": "Finance", "product": None},
        "Finance",
        ["Finance"],
        7,
        False,
        "",
    ]
    for scope in not_valid:
        claim = _one({**THIRTY, "applies_to": scope})
        assert claim.applies_to_invalid, scope
        assert (claim.applies_to, claim.scope, claim.period) == ((), (), None), scope
    blank: list[Any] = [
        {},
        {"team": " "},
        {"effective_from": "  ", "effective_to": ""},
        {"note": " \n"},
        {"team": "", "product": "", "effective_from": "", "effective_to": "", "note": ""},
    ]
    for scope in blank:
        claim = _one({**THIRTY, "applies_to": scope})
        assert not claim.applies_to_invalid, scope
        assert (claim.applies_to, claim.scope, claim.period) == ((), (), None), scope
    # No scope at all is valid too.
    assert not _one(THIRTY).applies_to_invalid
    assert not _one({**THIRTY, "applies_to": None}).applies_to_invalid
    # A blank value declares nothing for its key only: the keys beside it count.
    rest = {"effective_from": " ", "effective_to": "2024-12-31", "note": ""}
    half = _one(_scoped(THIRTY, team="Finance", **rest))
    assert half.applies_to == (("team", "Finance"), ("effective_to", "2024-12-31"))
    assert (half.scope, half.period) == ((("team", "finance"),), (None, date(2024, 12, 31)))


async def test_declaring_a_period_reopens_an_allowed_pair(namespace: dict[str, Any]) -> None:
    """Fails when a decision recorded on the text before a period was declared, that both
    apply or that the two disagree, still counts for the edited definition."""
    allow = _allowed("definition/a", THIRTY, "definition/b", NINETY)
    hashes = {"confirmed_sha256_a": allow["content_sha256_a"]}
    hashes["confirmed_sha256_b"] = allow["content_sha256_b"]
    confirm = {**allow, "content_sha256_a": "", "content_sha256_b": "", **hashes}
    for row, state in ((allow, "allowed"), (confirm, "confirmed")):
        _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
        namespace["allowlist"] = [row]
        (dispute,) = (await _read()).disputes
        assert dispute.state == state
        # One side declares a period: the pair is open again on the new text.
        _put(namespace, ("definition/a", UNTIL_2024))
        (dispute,) = (await _read()).disputes
        assert dispute.state == "suspected", state
        recorded = [*dispute.exceptions, *dispute.confirmations]
        assert [r.current for r in recorded] == [False], state
        # Both declare periods that share no day: the new scopes separate the claims.
        _put(namespace, ("definition/b", FROM_2025))
        (dispute,) = (await _read()).disputes
        assert dispute.state == "alternatives", state


def test_declaring_a_period_makes_a_persons_attestation_stale() -> None:
    """Fails when an attestation made before a period or a note was declared still reads
    as a person's on the edited definition."""
    attested = _one(THIRTY).content_sha256
    assert verification_state("human:ana", attested, attested) == "human"
    for edited in (UNTIL_2024, _scoped(THIRTY, note="Replaced in 2025.")):
        current = _one(edited).content_sha256
        assert current != attested
        assert verification_state("human:ana", attested, current) == "stale"


def test_declaring_a_period_lapses_the_governed_copy() -> None:
    """Fails when a shared definition stays governed after its source declared a period,
    or does not return once the edited text is promoted."""
    shared = SharedDefinition(
        memory_key="definition/x",
        value=THIRTY,
        promoted_from=(promotion_source("o", "n", "-", "-", "-", "definition/x"),),
        promoted_at=NOW,
        promotion_event="e",
    )

    def source(value: Any) -> Source:
        return Source(
            status="active",
            invalid_at=None,
            expires_at=None,
            valid_to=None,
            served_sha256=_one(value).content_sha256,
        )

    assert source_lapse(shared, source(THIRTY), now=NOW) is None
    assert source_lapse(shared, source(UNTIL_2024), now=NOW) == "changed"
    assert source_lapse(replace(shared, value=UNTIL_2024), source(UNTIL_2024), now=NOW) is None


def test_separation_is_symmetric_over_a_thousand_generated_period_pairs() -> None:
    """Fails when `separated(a, b)` differs from `separated(b, a)`, when either raises, or
    when either differs from the rule worked out from the written scopes."""
    rng = random.Random(1232)
    days: list[Any] = ["2024-01-01", "2024-06-30", "2024-12-31", "2025-01-01", "2025-02-28"]
    days += [" 2025-06-30 ", "", "  ", "2025-02-30", "20250101", "2025-1-1", "2025-13-01"]
    days += [7, None, "2025-01-01" + " " * 55]
    teams = ["Finance", "finance ", "Growth", " "]

    def scope() -> dict[str, Any]:
        declared: dict[str, Any] = {}
        for key in ("effective_from", "effective_to"):
            if rng.random() < 0.7:
                declared[key] = rng.choice(days)
        if rng.random() < 0.3:
            declared["team"] = rng.choice(teams)
        if rng.random() < 0.05:
            declared["region"] = "EU"
        return declared

    def read(written: dict[str, Any]) -> tuple[str, date, date, bool] | None:
        """The team (folded), the first and the last day and whether a period is
        declared, or None for a scope that is not valid."""
        if "region" in written or not all(isinstance(v, str) for v in written.values()):
            return None
        if any(len(v) > 64 for v in written.values()):
            return None
        ends = []
        for key, open_end in (("effective_from", date.min), ("effective_to", date.max)):
            text = written.get(key, "").strip()
            if text and len(text) != 10:
                return None
            try:
                ends.append(date.fromisoformat(text) if text else open_end)
            except ValueError:
                return None
        if ends[1] < ends[0]:
            return None
        declared = any(written.get(key, "").strip() for key in ("effective_from", "effective_to"))
        return written.get("team", "").strip().casefold(), ends[0], ends[1], declared

    seen: set[tuple[bool, bool]] = set()
    for _ in range(1000):
        one, other = scope(), scope()
        a, b = _claims(
            ("definition/a", {**THIRTY, "applies_to": one}),
            ("definition/b", {**NINETY, "applies_to": other}),
        )
        mine, theirs = read(one), read(other)
        assert (a.applies_to_invalid, b.applies_to_invalid) == (mine is None, theirs is None)
        apart = False
        if mine is not None and theirs is not None:
            by_team = bool(mine[0] and theirs[0]) and mine[0] != theirs[0]
            both = mine[3] and theirs[3]
            apart = by_team or (both and max(mine[1], theirs[1]) > min(mine[2], theirs[2]))
        assert domain.separated(a, b) is apart, (one, other)
        assert domain.separated(b, a) is apart, (one, other)
        seen.add((apart, mine is None or theirs is None))
    # The generator reaches a separated pair, an overlapping one and a scope not valid.
    assert seen == {(True, False), (False, False), (False, True)}


# ---- the filter and the order


async def test_the_term_filter_folds_a_non_ascii_name_and_refuses_an_empty_one(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(
        namespace,
        ("definition/a", {"term": "Größe", "body": "in cm"}),
        ("definition/b", {"term": "GRÖSSE", "body": "in inches"}),
        ("definition/c", THIRTY),
        ("definition/d", NINETY),
    )
    assert len((await _read()).disputes) == 2
    out = await _read(" grösse ")
    assert _shape(out) == [(["grösse"], ["definition/a", "definition/b"])]
    assert namespace["asked"][-1] == ["definition/a", "definition/b"], "only its claims are read"
    assert (await _read("nobody's term")).disputes == []
    for empty in ("", "  ", "​﻿"):
        with pytest.raises(ValidationError, match="term is empty once folded"):
            await _read(empty)
    # A term at the bound of a definition's written names is folded; one past it is
    # refused before it is, whatever it would fold to.
    assert (await _read("x" * ON_LOOP_CHARS)).disputes == []
    folded: list[int] = []
    fold = disputes.fold_name
    monkeypatch.setattr(disputes, "fold_name", lambda name: folded.append(len(name)) or fold(name))
    with pytest.raises(ValidationError, match=f"term is longer than {ON_LOOP_CHARS} characters"):
        await _read(" " * ON_LOOP_CHARS + "x")
    assert folded == [], "a term past the bound is not folded"
    assert namespace["order"].count("barrier") == 4, "a refused term reads nothing"


def test_claims_sort_by_key_and_disputes_by_first_name() -> None:
    found = dispute_candidates(
        _claims(
            ("definition/z", {"term": "beta", "body": "1"}),
            ("definition/m", {"term": "Beta", "aliases": ["Zeta"], "body": "2"}),
            ("definition/k", {"term": "zeta", "aliases": ["alpha"], "body": "3"}),
            ("definition/b", {"term": "Alpha", "body": "4"}),
        )
    )
    assert [(d.names, [c.memory_key for c in d.claims]) for d in found] == [
        (("alpha",), ["definition/b", "definition/k"]),
        (("beta",), ["definition/m", "definition/z"]),
        (("zeta",), ["definition/k", "definition/m"]),
    ]
    held = {"k1": {"b", "a"}, "k2": {"a", "b", "c"}, "k3": {"c"}}
    assert name_groups(held) == [(("a", "b"), ("k1", "k2")), (("c",), ("k2", "k3"))]
    assert name_groups(held, only="b") == [(("a", "b"), ("k1", "k2"))]


# ---- the heads decide


async def test_a_head_that_is_not_a_claim_moves_to_skipped(namespace: dict[str, Any]) -> None:
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY), ("definition/c", NINETY))
    namespace["located"] = [_located(h) for h in namespace["heads"].values()]
    # After the locate: one is deleted, one is retired by a supersession.
    del namespace["heads"]["definition/b"]
    namespace["heads"]["definition/c"] = _head("definition/c", NINETY, status="superseded")
    out = await _read()
    assert (out.disputes, out.compared, out.skipped) == ([], 1, 2)


async def test_a_failed_head_read_raises_and_serves_no_shorter_list(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))

    async def fails(*_a: Any, **_k: Any) -> list[MemoryRow]:
        raise TimeoutError("the head read passed its deadline")

    monkeypatch.setattr(memory_repo, "get_many_by_keys", fails)
    with pytest.raises(TimeoutError):
        await _read()


async def test_a_served_field_comes_from_the_authority_head(namespace: dict[str, Any]) -> None:
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    namespace["located"] = [_located(h) for h in namespace["heads"].values()]
    edited = {"term": "Active User", "aliases": ["AU"], "body": "Signed in today."}
    namespace["heads"]["definition/b"] = _head("definition/b", edited, version=7)
    (dispute,) = (await _read()).disputes
    served = dispute.claims[1]
    assert (served.term, served.aliases, served.body, served.version) == (
        "Active User",
        ["AU"],
        "Signed in today.",
        7,
    )
    assert served.memory_id == namespace["heads"]["definition/b"].memory_id
    assert served.content_sha256 == served_content_sha256(edited)


async def test_a_claims_hash_is_the_one_promotion_checks(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import promote

    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    monkeypatch.setattr(promote, "naive_utc_now", lambda: NOW)
    (dispute,) = (await _read()).disputes
    for served in dispute.claims:
        head = namespace["heads"][served.memory_key]
        # memory.promote admits the hash the claim carries, and refuses any other.
        assert await promote._approved_definition_names(
            head, head.memory_key, served.content_sha256
        ) == {"active user"}


# ---- what the read touches


async def test_the_read_waits_at_the_authority_barrier(namespace: dict[str, Any]) -> None:
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY))
    await _read()
    assert namespace["order"] == ["barrier", "located", "names", "heads", "exceptions"]
    assert not core_ch.sequential_reads_var.get()


async def test_another_task_runs_before_each_head_is_claimed(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A claim folds its head's body and hashes its value on the loop."""
    _put(namespace, ("definition/a", THIRTY), ("definition/b", NINETY), ("definition/c", NINETY))
    turns = [0]
    done = asyncio.Event()

    async def other() -> None:
        while not done.is_set():
            turns[0] += 1
            await asyncio.sleep(0)

    seen: list[int] = []
    claim = disputes.head_claim
    monkeypatch.setattr(
        disputes, "head_claim", lambda head, now: seen.append(turns[0]) or claim(head, now)
    )
    task = asyncio.create_task(other())
    try:
        out = await _read()
    finally:
        done.set()
        await task
    assert len(out.disputes[0].claims) == 3
    assert len(seen) == 3 and seen == sorted(set(seen)), "a turn before each head"


async def test_another_task_runs_once_per_loop_bound_of_located_names(
    namespace: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The locate folds each row's names on the loop, and gives the loop a turn when the
    names charged since the last one pass `ON_LOOP_CHARS`. A turn before every row is
    five hundred waits at the ceiling, each behind every other ready task."""
    wide = [f"alias {n:02d} " + "x" * 100 for n in range(60)]  # about 0.4 of the bound
    assert ON_LOOP_CHARS // 3 < len(json.dumps(wide)) < ON_LOOP_CHARS // 2
    _put(namespace, *((f"definition/{k}", {"term": f"Short {k}", "body": "B"}) for k in "abc"))
    _put(
        namespace,
        *((f"definition/{k}", {"term": f"Wide {k}", "aliases": wide, "body": "B"}) for k in "def"),
    )
    turns = [0]
    done = asyncio.Event()

    async def other() -> None:
        while not done.is_set():
            turns[0] += 1
            await asyncio.sleep(0)

    seen: list[int] = []
    names = disputes._located_names
    monkeypatch.setattr(disputes, "_located_names", lambda row: seen.append(turns[0]) or names(row))
    task = asyncio.create_task(other())
    try:
        out = await _read()
    finally:
        done.set()
        await task
    assert out.compared == 6
    assert len(set(seen[:5])) == 1, "five rows inside the bound share one turn"
    assert seen[5] > seen[4], "the row that passes the bound waits a turn"


async def test_the_read_takes_no_names_a_search_kept_and_keeps_none(
    namespace: dict[str, Any],
) -> None:
    """A search's mark keeps the names it located while the heads do not change. Fails
    when `memory.definitions.disputes` answers from them or leaves its own behind: its
    two locate statements run at every call, so a write followed at once by the read
    is compared."""
    _put(namespace, ("definition/a", THIRTY))
    with core_ch.own_write_reads():
        kept = await disputes._locate_once("o", "n", NOW, 1.0)  # as a search's mark locates
    assert set(kept.held) == {"definition/a"} and len(disputes._kept) == 1
    assert (await _read()).disputes == []
    _put(namespace, ("definition/b", NINETY))
    assert _shape(await _read()) == [(["active user"], ["definition/a", "definition/b"])]
    assert namespace["order"].count("names") == 3, "one for the mark, one for each read"
    entry = disputes._kept.get(("o", "n", WHOLE_NAMESPACE))
    assert len(disputes._kept) == 1 and entry is not None
    assert entry.located.groups == [], "the entry is as the mark left it"


async def test_the_read_issues_no_insert_and_no_mutation(monkeypatch: pytest.MonkeyPatch) -> None:
    """The store functions themselves, on a recording client: five reads and no write."""
    heads = [_head("definition/a", THIRTY), _head("definition/b", NINETY)]
    ch = RecordingCH()
    ch.on(
        "SELECT memory_key, memory_id, version, redacted_at IS NOT NULL AS redacted\n",
        [{k: _located(h)[k] for k in HEAD_COLUMNS} for h in heads],
    )
    ch.on("written_term", [_located(h) for h in heads])
    ch.on(
        "memory_key IN",
        [{**h.model_dump(), "value": json.dumps(h.value)} for h in heads],
    )
    ch.on("loom.conflict_allowlist", [])
    ch.on("loom.knowledge_reports", [])
    ch.install(monkeypatch)
    monkeypatch.setattr(disputes, "naive_utc_now", lambda: NOW)
    out = await _read()
    assert len(out.disputes) == 1
    # The located heads, their names, the claims, the allowed pairs of the dispute's
    # keys and the open requests on its claims.
    assert [s.kind for s in ch.calls] == ["query_all"] * 5
    assert ch.calls[1].params["heads"] == [(str(h.memory_id), 1) for h in heads]
    assert all(s.sql.lstrip().startswith(("SELECT", "WITH")) for s in ch.calls)
    allowed = ch.calls[3]
    assert "FROM loom.conflict_allowlist FINAL" in allowed.sql
    assert "FROM loom.knowledge_reports FINAL" in ch.calls[4].sql
    assert not out.reports_unread
    assert allowed.params == {
        "org": "o",
        "ns": "n",
        "keys": ["definition/a", "definition/b"],
        "pairs": 1,
    }


def test_the_help_row_and_the_sdk_docstrings_keep_the_whole_summary() -> None:
    """`loom_op` help keeps the first sentence of the first paragraph and the generated
    SDK docstrings keep the first line, so the sentence that says what to do with an
    answer is one source line."""
    from server.operations.registry import ALL_OPERATIONS
    from server.transport.mcp_op import _purpose

    (op,) = [o for o in ALL_OPERATIONS if o.name == "memory.definitions.disputes"]
    first = (MemoryDefinitionsDisputesInput.__doc__ or "").split("\n")[0]
    assert first.endswith("none is preferred, so show both or ask which applies.")
    assert _purpose(op) == first


def test_the_ledger_keeps_no_name_of_a_definition() -> None:
    """The event ledger copies identifier arguments and digests text ones. The filter is
    named `term`, which is neither, so only the request's digest is kept."""
    fields = {"term", "disputes", "names", "unread_names", "claims", "aliases"}
    assert not fields & (IDENTIFIER_KEYS | TEXT_KEYS)
    kept = project_args({"org": "o", "namespace": "n", "term": "Active user"})
    assert set(kept) == {"_sha256"} and "Active user" not in json.dumps(kept)
