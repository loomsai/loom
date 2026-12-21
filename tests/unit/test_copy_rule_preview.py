"""`memory.copy_rule.run` previews what a copy rule would propose and writes nothing.

The rule comes from an in-memory store. The source and the destination are one fixture
table that the statements the server issues read on clickhouse-local, so a test that
names a row a rule never selects fails when the statement selects it. The tests that
need no memory read run without the binary, on a client that refuses every statement.
"""

from __future__ import annotations

import json
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.auth import authz
from server.core.errors import AuthInsufficientError, NotFoundError, ValidationError
from server.identity.app import restricted_access
from server.memory.api.models_copy_rules import MemoryCopyRuleRunInput
from server.memory.app import copy_rules
from server.memory.app.pg_admission import ProjectionBehindError
from server.memory.domain.copy_outcome import destination_outcome
from server.memory.domain.copy_rules import MAX_CANDIDATES, MAX_PENDING, STOPPED_LISTED
from server.memory.store.rows import MemoryRow
from server.operations.base import Role
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import ORG, acting_as, principal

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

TEAM, SOURCE = "team", "alice-notes"
WRITER = principal("writer", subject="sa:feeder", namespaces=(TEAM, SOURCE))
# A writer of the destination with no role on the source.
OUTSIDER = principal("writer", subject="sa:outsider", namespaces=(TEAM,))
NOW = datetime(2030, 1, 31, 12, 0, 0)
H1, H2 = "a" * 64, "b" * 64
CONDITIONS = '{"tags_all":["runbook"]}'
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, memory_key, memory_type, value, version, "
    "tags, status, sensitivity, memory_id, content_sha256, cross_promoted_from_memory_id, "
    "cross_promoted_from_namespace, redacted_at, expires_at, tombstoned_at, created_at, "
    "updated_at"
)


def mid(key: str, agent: str = "writer") -> str:
    """The id of the fixture's source memory at `key` under `agent`."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"{SOURCE}/{agent}/{key}"))


def _sql(value: Any) -> str:
    return "NULL" if value is None else f"'{value}'"


def _source(key: str, **over: Any) -> str:
    """A `VALUES` tuple: a live, active, namespace-wide source memory tagged `runbook`."""
    f: dict[str, Any] = {
        "namespace": SOURCE,
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_type": "semantic",
        "status": "active",
        "sensitivity": "",
        "content_sha256": H1,
        "from_id": None,
        "from_namespace": "",
        "redacted_at": None,
        "expires_at": None,
        "tombstoned_at": None,
        **over,
    }
    f.setdefault("memory_id", mid(key, f["agent"]))
    return (
        f"('{ORG}', '{f['namespace']}', '{f['agent']}', '{f['user_id']}', "
        f"'{f['session_id']}', '{key}', '{f['memory_type']}', '\"text of {key}\"', 1, "
        f"['runbook'], '{f['status']}', '{f['sensitivity']}', '{f['memory_id']}', "
        f"'{f['content_sha256']}', {_sql(f['from_id'])}, '{f['from_namespace']}', "
        f"{_sql(f['redacted_at'])}, {_sql(f['expires_at'])}, {_sql(f['tombstoned_at'])}, "
        "'2029-06-01 00:00:00', '2029-06-01 00:00:00')"
    )


def _copy(key: str, **over: Any) -> str:
    """A `VALUES` tuple: the destination's copy of the source memory at `key`."""
    fields: dict[str, Any] = {
        "namespace": TEAM,
        "agent": "-",
        "memory_id": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}")),
        "from_id": mid(key),
        "from_namespace": SOURCE,
        **over,
    }
    return _source(key, **fields)


def _setup(*rows: str) -> tuple[str, ...]:
    return (ddl("memory"), f"INSERT INTO loom.memory ({_COLUMNS}) VALUES " + ", ".join(rows))


_PAST = NOW - timedelta(days=1)
# One source row for each thing a preview says, and what the destination holds for it.
_NAMESPACES = _setup(
    _source("a/new"),
    _source("b/copied"),
    _copy("b/copied"),
    _source("c/removed"),
    _copy("c/removed", tombstoned_at=_PAST),
    _source("d/edited", content_sha256=H2),
    _copy("d/edited"),
    _source("e/taken"),
    _source("e/taken", namespace=TEAM, agent="planner", memory_id=str(uuid.uuid4())),
    _source("f/high", sensitivity="high"),
    _source("g/proposed", status="proposed"),
    _source("h/of-a-user", user_id="u1"),
    _source("i/of-a-session", session_id="s1"),
    _source("j/twice", agent="planner"),
    _source("j/twice"),
    _source("k/a-copy", from_id=str(uuid.uuid4()), from_namespace="bob-notes"),
    _source("l/redacted", redacted_at=_PAST),
    _source("m/definition", memory_type="definition"),
    _source("n/expired", expires_at=_PAST),
)


class Unread:
    """A client no statement may reach."""

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> Any:
        raise AssertionError("a memory was read: " + sql[:80])


@pytest.fixture
def preview(monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handler over one stored rule, a gate that answers from the principal's own
    namespaces and roles, a fixed clock, and a record of what the call reads."""
    state = SimpleNamespace(
        rules={"runbooks": _rule()}, ch=Unread(), restricted=[], published=[], asked=[]
    )

    async def find(org: str, namespace: str, rule_id: str) -> dict[str, Any] | None:
        row = state.rules.get(rule_id) if (org, namespace) == (ORG, TEAM) else None
        return dict(row) if row else None

    async def row_in_scope(org: str, namespace: str, role: Role, **_: Any) -> bool:
        state.asked.append((namespace, role))
        caller = copy_rules.current_auth()
        return caller is None or (namespace in caller.namespaces and max(caller.roles) >= role)

    async def note_restricted_access(auth: Any, **named: Any) -> bool:
        state.restricted.append((auth, named))
        return False

    @asynccontextmanager
    async def published_reads(org: str, namespaces: list[str]) -> Any:
        state.published.append((org, list(namespaces)))
        yield

    monkeypatch.setattr(copy_rules.repo, "find", find)
    # The handler's own checks, and those `named_namespaces` makes.
    for module in (copy_rules, authz):
        monkeypatch.setattr(module, "row_in_scope", row_in_scope)
    for module in (copy_rules, restricted_access):
        monkeypatch.setattr(module, "note_restricted_access", note_restricted_access)
    monkeypatch.setattr(copy_rules.pg_validation, "published_reads", published_reads)
    monkeypatch.setattr(copy_rules, "get_client", lambda: state.ch)
    monkeypatch.setattr(copy_rules, "naive_utc_now", lambda: NOW)
    return state


def _rule(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": "runbooks",
        "revision": 3,
        "owner": "alice",
        "enabled": False,
        "from_namespace": SOURCE,
        "conditions": CONDITIONS,
        "created_at": NOW,
        "updated_at": NOW,
        "tombstoned_at": None,
        "version": 7,
        "schedule_hours": 0,
        "schedule_revision": 0,
        "schedule_consented_at": None,
    }
    return {**fields, **over}


async def run(auth: Any = WRITER, rule_id: str = "runbooks", **over: Any) -> Any:
    with acting_as(auth):
        return await copy_rules.handle_copy_rule_run(
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id=rule_id, **over)
        )


def _rows(out: Any) -> dict[tuple[str, str, str], tuple[str, str]]:
    """Each listed row's status and reason, by key, agent and session."""
    return {(r.memory_key, r.agent, r.session_id): (r.status, r.reason) for r in out.rows}


# ---------------------------------------------------------------- over the fixture table


@needs_clickhouse
async def test_a_preview_names_every_selected_row_in_key_order(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run()
    assert [(r.memory_key, r.agent, r.session_id, r.status, r.reason) for r in out.rows] == [
        ("a/new", "writer", "-", "would_apply", ""),
        ("c/removed", "writer", "-", "refused", "removed"),
        ("d/edited", "writer", "-", "noop", "diverged"),
        ("e/taken", "writer", "-", "refused", "collision"),
        ("f/high", "writer", "-", "refused", "sensitive"),
        ("g/proposed", "writer", "-", "refused", "pending_review"),
        ("i/of-a-session", "writer", "s1", "would_apply", ""),
        ("j/twice", "planner", "-", "would_apply", ""),
        ("j/twice", "writer", "-", "refused", "collision"),
        ("k/a-copy", "writer", "-", "refused", "is_a_copy"),
        ("l/redacted", "writer", "-", "refused", "redacted"),
        ("m/definition", "writer", "-", "refused", "type_not_copied"),
        ("n/expired", "writer", "-", "refused", "not_served"),
    ]
    assert out.model_dump(exclude={"rows"}) == {
        "rule_id": "runbooks",
        "revision": 3,
        "from_namespace": SOURCE,
        "conditions_sha256": copy_rules.hashlib.sha256(CONDITIONS.encode()).hexdigest(),
        # A preview is refused to a caller who cannot read the source, so it withholds
        # no count.
        "source_counts": "served",
        "matched": 14,
        "would_apply": 3,
        "noop": 1,
        "refused": 9,
        "already_copied": 1,
        "truncated": False,
        "reasons": {
            "removed": 1,
            "diverged": 1,
            "collision": 2,
            "sensitive": 1,
            "pending_review": 1,
            "is_a_copy": 1,
            "redacted": 1,
            "type_not_copied": 1,
            "not_served": 1,
        },
        "dry_run": True,
        "applied": 0,
        "failed": 0,
        "pending": 0,
        # A preview is no run: it records none and names no outcome.
        "outcome": None,
        "reason": None,
    }
    by_key = {(r.memory_key, r.agent): r for r in out.rows}
    # A row names its source memory, and the destination's copy where one is held.
    assert by_key["a/new", "writer"].memory_id == mid("a/new")
    assert by_key["a/new", "writer"].content_sha256 == H1
    assert by_key["a/new", "writer"].target_memory_id == ""
    for key in ("c/removed", "d/edited"):
        held = str(uuid.uuid5(uuid.NAMESPACE_URL, f"{TEAM}/{key}"))
        assert by_key[key, "writer"].target_memory_id == held
    # The source was read as a viewer, on a paused rule, inside the published reads.
    assert preview.asked == [(SOURCE, Role.VIEWER)]
    assert preview.published == [(ORG, [SOURCE, TEAM])]
    assert [(auth, named) for auth, named in preview.restricted] == [
        (WRITER, {"op": "memory.copy_rule.run", "org": ORG, "namespace": SOURCE, "transport": "op"})
    ]


@needs_clickhouse
async def test_a_row_filed_under_a_user_is_never_a_candidate(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run()
    assert "h/of-a-user" not in {r.memory_key for r in out.rows}
    # It is in no count either: 15 source rows carry the tag, and 14 matched.
    assert out.matched == 14 == out.would_apply + out.noop + out.refused + out.already_copied


@needs_clickhouse
async def test_a_row_filed_under_a_session_is_a_candidate(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    assert _rows(await run())["i/of-a-session", "writer", "s1"] == ("would_apply", "")


@needs_clickhouse
async def test_a_high_row_shows_no_hash(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run()
    hashes = {r.memory_key: r.content_sha256 for r in out.rows}
    assert hashes["f/high"] == ""
    # Every other listed row carries its hash, so a blank one is the grade's doing.
    assert {h for key, h in hashes.items() if key != "f/high"} == {H1, H2}


@needs_clickhouse
async def test_two_sources_of_one_key_the_first_keeps_it(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    rows = _rows(await run())
    assert rows["j/twice", "planner", "-"] == ("would_apply", "")
    assert rows["j/twice", "writer", "-"] == ("refused", "collision")


@needs_clickhouse
async def test_the_answer_holds_at_most_limit_rows_and_counts_all(preview: Any) -> None:
    preview.ch = LocalCH(*_NAMESPACES)
    out = await run(limit=2)
    assert [r.memory_key for r in out.rows] == ["a/new", "c/removed"]
    assert (out.matched, out.would_apply, out.noop, out.refused, out.already_copied) == (
        14,
        3,
        1,
        9,
        1,
    )
    assert sum(out.reasons.values()) == out.noop + out.refused


def _others(key: str, *deleted: bool) -> list[str]:
    """The destination's rows at `key` under three identities that are not a copy's,
    each deleted where `deleted` says so. The first two sort before a copy's identity in
    the table's order and the live one of a mixed key sorts last, so a read that kept
    a key's first two rows in that order would cut the copy or the live row."""
    identities: tuple[dict[str, str], ...] = (
        {"agent": "!bot"},
        {"agent": "#bot", "user_id": "u1"},
        {"session_id": "s1"},
    )
    return [
        _source(
            key,
            namespace=TEAM,
            memory_id=str(uuid.uuid4()),
            tombstoned_at=_PAST if gone else None,
            **identity,
        )
        for identity, gone in zip(identities, deleted, strict=True)
    ]


@needs_clickhouse
async def test_the_destination_read_answers_two_rows_a_key_and_the_same_outcome() -> None:
    """A key held under many identities answers two rows: the row at the copy's identity
    first, then rows of other identities, live ones before deleted ones. Each outcome is
    the one every row of the key gives."""
    setup = _setup(
        _copy("p/copied"),
        *_others("p/copied", False, False, False),
        _copy("q/removed", tombstoned_at=_PAST),
        *_others("q/removed", True, True, False),
        *_others("r/taken", True, True, False),
        *_others("s/free", True, True, True),
    )
    keys = ["p/copied", "q/removed", "r/taken", "s/free"]
    held = await copy_rules.memory_repo.rows_at_keys(ORG, TEAM, keys, ch=LocalCH(*setup))
    at_key: dict[str, list[dict[str, Any]]] = {key: [] for key in keys}
    for row in held:
        at_key[row["memory_key"]].append(row)
    assert {key: len(rows) for key, rows in at_key.items()} == dict.fromkeys(keys, 2)

    def outcome(key: str, sha256: str = H1) -> tuple[str, str]:
        source = SimpleNamespace(memory_id=mid(key), namespace=SOURCE, content_sha256=sha256)
        judged = destination_outcome(source, at_key[key])
        return judged.status, judged.reason

    # The copy is one of the two rows, whatever else holds the key.
    assert outcome("p/copied") == ("already_copied", "")
    assert outcome("p/copied", H2) == ("noop", "diverged")
    # An edited source over its removed copy would be written, so the one live row of
    # another identity is the other row read, and refuses it.
    assert outcome("q/removed") == ("refused", "removed")
    assert outcome("q/removed", H2) == ("refused", "collision")
    assert outcome("r/taken") == ("refused", "collision")
    assert outcome("s/free") == ("would_apply", "")


def _bulk(count: int) -> tuple[str, ...]:
    """`count` source memories tagged `runbook`, keyed `bulk/0000` upward."""
    return (
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_type, value, version, tags, content_sha256) "
        f"SELECT '{ORG}', '{SOURCE}', 'writer', '-', '-', "
        "concat('bulk/', leftPad(toString(number), 4, '0')), 'semantic', '\"x\"', 1, "
        f"['runbook'], '{H1}' FROM numbers({count})",
    )


@needs_clickhouse
async def test_more_than_1000_matches_answer_truncated(preview: Any) -> None:
    preview.ch = LocalCH(*_bulk(MAX_CANDIDATES + 1))
    out = await run(limit=1000)
    # A run would propose the rule's bound of them and defer the rest.
    assert (out.truncated, out.matched, out.would_apply) == (True, 1000, MAX_PENDING)
    assert out.reasons == {"deferred": 1000 - MAX_PENDING}
    # The first 1000 by key were evaluated: the 1001st is in no row and no count.
    assert [out.rows[0].memory_key, out.rows[-1].memory_key] == ["bulk/0000", "bulk/0999"]
    preview.ch = LocalCH(*_bulk(MAX_CANDIDATES))
    whole = await run()
    assert (whole.truncated, whole.matched, len(whole.rows)) == (False, 1000, 100)


# ---------------------------------------------------------------- refusals: nothing is read


async def test_a_rule_this_build_cannot_parse_previews_nothing(preview: Any) -> None:
    """A condition a later build added, text that is no JSON object, and conditions that
    select nothing by themselves each answer 422 before the source is asked for."""
    for stored in ('{"tags_all":["runbook"],"min_age_hours":2}', "not json", '{"agent":"a"}'):
        preview.rules["runbooks"] = _rule(conditions=stored)
        with pytest.raises(ValidationError, match="cannot evaluate the conditions"):
            await run()
    assert (preview.asked, preview.published, preview.restricted) == ([], [], [])


async def test_a_deleted_rule_is_not_found(preview: Any) -> None:
    preview.rules["runbooks"] = _rule(tombstoned_at=NOW)
    for rule_id in ("runbooks", "absent"):
        with pytest.raises(NotFoundError, match=f"no copy rule '{rule_id}' in this namespace"):
            await run(rule_id=rule_id)
    assert (preview.asked, preview.published) == ([], [])


async def test_a_caller_who_cannot_read_the_source_is_refused_before_any_read(
    preview: Any,
) -> None:
    with pytest.raises(AuthInsufficientError) as refused:
        await run(OUTSIDER)
    # The source is named only to a reader of it.
    assert str(refused.value) == "the caller cannot read the source of copy rule 'runbooks'"
    assert preview.asked == [(SOURCE, Role.VIEWER)]
    assert (preview.published, preview.restricted) == ([], [])


async def test_a_projection_that_is_behind_fails_the_call(
    preview: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    @asynccontextmanager
    async def behind(org: str, namespaces: list[str]) -> Any:
        raise ProjectionBehindError("the projection is behind")
        yield

    monkeypatch.setattr(copy_rules.pg_validation, "published_reads", behind)
    with pytest.raises(ProjectionBehindError):
        await run()


# ---------------------------------------------------------------- over stubbed reads


def _memory(key: str, version: int = 1, **over: Any) -> MemoryRow:
    fields: dict[str, Any] = {
        "memory_id": mid(key),
        "org": ORG,
        "namespace": SOURCE,
        "agent": "writer",
        "user_id": "-",
        "session_id": "-",
        "memory_key": key,
        "memory_type": "semantic",
        "value": "text",
        "confidence": 1.0,
        "version": version,
        "pinned": False,
        "created_at": NOW,
        "updated_at": NOW,
        "expires_at": None,
        "tags": ["runbook"],
        "content_sha256": H1,
    }
    return MemoryRow(**{**fields, **over})


@pytest.fixture
def stubbed(preview: Any, monkeypatch: pytest.MonkeyPatch) -> Any:
    """The handler over reads that answer `preview.read`, `preview.held` and
    `preview.copies`."""
    preview.read, preview.held, preview.calls = [], [], []
    preview.copies = {"pending": 0, "stopped": 0, "stopped_rows": []}

    async def candidates(org: str, source: str, conditions: Any, **named: Any) -> list[Any]:
        preview.calls.append(("candidates", org, source, named["limit"], named["scope"].scope))
        return list(preview.read)

    async def rows_at_keys(org: str, namespace: str, keys: list[str], **_: Any) -> list[Any]:
        preview.calls.append(("rows_at_keys", org, namespace, list(keys)))
        return list(preview.held)

    async def copies(
        org: str, namespace: str, rule_id: str, source: str, ids: Any, **named: Any
    ) -> Any:
        preview.calls.append(
            ("copies", org, namespace, rule_id, source, list(ids), named["listed"])
        )
        return dict(preview.copies)

    monkeypatch.setattr(copy_rules.repo, "candidates", candidates)
    monkeypatch.setattr(copy_rules.memory_repo, "rows_at_keys", rows_at_keys)
    monkeypatch.setattr(copy_rules.repo, "copies", copies)
    return preview


async def test_the_destination_is_read_once_at_the_keys_that_are_not_excluded(
    stubbed: Any,
) -> None:
    stubbed.read = [_memory("a"), _memory("b", sensitivity="high"), _memory("c")]
    out = await run()
    assert stubbed.calls == [
        ("candidates", ORG, SOURCE, MAX_CANDIDATES + 1, "namespace"),
        ("rows_at_keys", ORG, TEAM, ["a", "c"]),
        # Every candidate's id, an excluded one included: its copy has not stopped matching.
        ("copies", ORG, TEAM, "runbooks", SOURCE, [mid("a"), mid("b"), mid("c")], STOPPED_LISTED),
    ]
    assert (out.matched, out.would_apply, out.reasons) == (3, 2, {"sensitive": 1})


async def test_a_newer_head_is_evaluated_while_it_still_matches(
    stubbed: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority the head replaces the row ClickHouse holds: a newer
    one that still meets the conditions is judged as it is now, and one that left them,
    was deleted or is gone is no candidate."""
    from server.memory.store import lifecycle

    stubbed.read = [_memory(key) for key in ("kept", "edited", "untagged", "deleted", "gone")]
    heads = [
        stubbed.read[0],
        _memory("edited", version=2, content_sha256=H2, sensitivity="high"),
        _memory("untagged", version=2, tags=[]),
        _memory("deleted", version=2, tombstoned_at=NOW),
        None,
    ]

    async def authority_heads(rows: list[Any]) -> list[Any]:
        assert rows == stubbed.read
        return heads

    monkeypatch.setattr(lifecycle, "authority_heads", authority_heads)
    out = await run()
    assert _rows(out) == {
        ("kept", "writer", "-"): ("would_apply", ""),
        ("edited", "writer", "-"): ("refused", "sensitive"),
    }
    assert out.matched == 2


async def test_the_audit_row_records_counts_and_no_memory(stubbed: Any) -> None:
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op

    stubbed.read = [_memory("runbook/deploy"), _memory("runbook/secret", status="proposed")]
    out = await run()
    body = out.model_dump(mode="json")
    subject = op.audit_subject(
        MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="runbooks"), body
    )
    assert subject == {
        "rule_id": "runbooks",
        "revision": 3,
        "conditions_sha256": copy_rules.hashlib.sha256(CONDITIONS.encode()).hexdigest(),
        "from_namespace": SOURCE,
        "dry_run": True,
        "matched": 2,
        "would_apply": 1,
        "applied": 0,
        "failed": 0,
        "noop": 0,
        "refused": 1,
        "already_copied": 0,
        "pending": 0,
        "truncated": False,
        "reasons": {"pending_review": 1},
        "applied_rows": [],
    }
    recorded = json.dumps(subject)
    for row in body["rows"]:
        for value in (row["memory_key"], row["memory_id"], row["content_sha256"]):
            assert value and value not in recorded


def test_the_op_is_a_writers_audited_preview_reachable_by_name_over_mcp() -> None:
    from server.identity.domain.read_scope import honours_read_scope
    from server.memory.api.ops_copy_rules import memory_copy_rule_run as op
    from server.operations.toolsets import _MCP_HIDDEN_OPS, listed_under_all

    assert (op.required_role, op.idempotent, op.audit, op.maturity) == (
        Role.WRITER,
        False,
        True,
        "experimental",
    )
    assert op.audit_subject is copy_rules.run_audit_subject
    assert op.name not in _MCP_HIDDEN_OPS and not listed_under_all(op)
    # A token narrowed below the namespace is refused the op.
    assert not honours_read_scope(op.name)
    fields = {"org", "namespace", "rule_id", "limit", "dry_run", "revision"}
    assert set(MemoryCopyRuleRunInput.model_fields) == fields
    # A call that names neither previews.
    assert MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="r").dry_run is True
    for limit in (0, 1001):
        with pytest.raises(ValueError, match="limit"):
            MemoryCopyRuleRunInput(org=ORG, namespace=TEAM, rule_id="r", limit=limit)
