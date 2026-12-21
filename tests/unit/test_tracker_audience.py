"""A restricted tracker namespace's audience: parsed from the registry and the sources
JSON (a malformed one fails closed, named by field and never by value), declared by an
admin of that namespace (`tracker.source.set_audience`), checked against the source, and
kept by every later write of the registry row."""

from __future__ import annotations

import dataclasses
import json
import logging
import time
from typing import Any

import pytest

import server.tracker.app.registry_sources as rs
import server.tracker.app.sources as h
import server.tracker.domain.sources as qs
from server.auth.context import current_auth_var
from server.core.errors import AuthInsufficientError, ValidationError
from server.tracker.api.models import (
    TrackerSourceRotateInput,
    TrackerSourceSetAudienceInput,
    TrackerSourceSetMappingInput,
)
from server.tracker.app.sources import (
    audience_check,
    handle_tracker_source_add,
    handle_tracker_source_rotate,
    handle_tracker_source_set_audience,
    handle_tracker_source_set_mapping,
)
from server.tracker.domain import contract as rc
from server.tracker.domain.columns import INSTANCES
from server.tracker.domain.scope import Audience, Reach
from server.tracker.store.source import source_health
from tests.unit.test_tracker_source_add import ORG, PRIV, _add_input, _auth, _cfg
from tests.unit.test_tracker_sources import _full_schema

__all__ = ["_cfg"]  # the registry fakes of the source write tests

SOURCE, STANDARD, PRIVATE = "clickstack", "tracker-clickstack", "tracker-stack-private"


def _set(namespace: str = PRIVATE, audience: Any = None, **over: Any) -> Any:
    raw = {"org": ORG, "name": SOURCE, "namespace": namespace, "audience": audience, **over}
    return handle_tracker_source_set_audience(TrackerSourceSetAudienceInput(**raw))


def _stored(ch: Any) -> dict[str, Any]:
    return json.loads(ch.inserted["loom.qa_sources"][-1]["namespaces_json"])


def _deadline() -> float:
    return time.monotonic() + 5.0


@pytest.fixture()
def present(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    """The source carries rows of `acme/a` only; each read is kept."""
    calls: list[Any] = []

    async def _present(credential, database, report, containers, *, max_execution_s):
        calls.append(sorted(containers))
        return {"acme/a"} & set(containers)

    monkeypatch.setattr(source_health, "containers_present", _present)
    return calls


# ---------------------------------------------------------------- parsing


def test_the_registry_keeps_a_valid_audience_and_drops_a_malformed_one(caplog) -> None:
    raw = json.dumps(
        {
            "tracker-a": {"repos": ["acme/a"], "restricted": True, "audience": {"values": [" v "]}},
            "tracker-b": {
                "repos": ["acme/b"],
                "restricted": True,
                "audience": {"containers": ["acme/zz-hidden#1"]},
            },
        }
    )
    qs.reset_for_tests()
    with caplog.at_level(logging.WARNING):
        out = rs._namespaces_of(raw, org=ORG, name=SOURCE)
        # the next sources refresh parses it again, and says nothing more
        assert rs._namespaces_of(raw, org=ORG, name=SOURCE) == out
    assert out["tracker-a"]["audience"] == {"containers": [], "values": ["v"]}
    assert set(out["tracker-b"]) == {"repos", "restricted", "join_policy"}
    warned = [r.getMessage() for r in caplog.records if "audience" in r.getMessage()]
    assert len(warned) == 1 and "tracker-b" in warned[0] and "zz-hidden" not in warned[0]


def test_the_sources_json_keeps_a_valid_audience_and_ignores_a_standard_ones(caplog) -> None:
    qs.reset_for_tests()
    with caplog.at_level(logging.WARNING):
        ok = qs._entry_from_json(
            ORG,
            "tracker-a",
            "qa",
            {
                "source": "qa",
                "repos": ["acme/a"],
                "restricted": True,
                "audience": {"values": ["v"]},
            },
        )
        bad = qs._entry_from_json(
            ORG,
            "tracker-b",
            "qa",
            {
                "source": "qa",
                "repos": ["acme/b"],
                "restricted": True,
                "audience": {"containers": ["acme/zz-hidden#1"]},
            },
        )
        std = qs._entry_from_json(
            ORG, "tracker-c", "qa", {"repos": ["acme/c"], "audience": {"values": ["v"]}}
        )
    assert ok.audience == Audience(values=["v"])
    assert bad.audience is None and bad.restricted
    assert std.audience is None
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "tracker-b: audience is not valid (containers: " in said
    assert "entry 0 is not a container" in said
    assert "tracker-c is standard; its audience is ignored" in said and "zz-hidden" not in said


def test_a_map_written_before_audiences_serves_nothing_and_keeps_its_types() -> None:
    """A row an older build wrote names three keys: the restricted namespace reads as
    declaring no audience."""
    old = {"tracker-x": {"repos": ["acme/x"], "restricted": True, "join_policy": ""}}
    (spec,) = rs._namespaces_of(json.dumps(old), org=ORG, name=SOURCE).values()
    assert spec == old["tracker-x"]
    entry = qs._entry_from_json(ORG, "tracker-x", "qa", spec)
    assert entry.restricted and entry.audience is None


# ---------------------------------------------------------------- set_audience


async def test_set_audience_refuses_what_it_does_not_apply_to(_cfg) -> None:
    await handle_tracker_source_add(_add_input())
    with pytest.raises(ValidationError) as e:
        await _set(STANDARD, {"containers": ["acme/a"]})
    assert e.value.to_detail()["code"] == "BAD_AUDIENCE"
    with pytest.raises(ValidationError) as e:
        await _set("tracker-missing", {"containers": ["acme/a"]})
    assert e.value.to_detail()["code"] == "NOT_A_NAMESPACE"
    with pytest.raises(ValidationError) as e:
        await handle_tracker_source_set_audience(
            TrackerSourceSetAudienceInput(org=ORG, name="qa", namespace=PRIV, audience=None)
        )
    assert e.value.to_detail()["code"] == "SOURCE_FROM_CONFIG"


async def test_an_admin_of_another_namespace_of_the_source_is_refused(_cfg) -> None:
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    rows = len(ch.inserted["loom.qa_sources"])
    ch.grant_admin("bob", STANDARD)
    token = current_auth_var.set(_auth("bob"))
    try:
        with pytest.raises(AuthInsufficientError, match="does not administer tracker namespace"):
            await _set(PRIVATE, {"containers": ["acme/a"]})
    finally:
        current_auth_var.reset(token)
    assert len(ch.inserted["loom.qa_sources"]) == rows


@pytest.mark.parametrize(
    ("private", "server_s"),
    [
        # the namespace's own classification read failed: the refusal is the server's
        (["failed", "failed"], True),
        # refused outright: the read that failed in the source's check is not this one's
        (["failed", "no"], False),
    ],
    ids=["unreadable", "refused-after-a-failed-read"],
)
async def test_a_refusal_is_the_servers_only_when_the_namespaces_read_failed(
    _cfg, monkeypatch, private, server_s
) -> None:
    from server.auth import fail_closed
    from server.core import request_work

    ch = _cfg
    await handle_tracker_source_add(_add_input())
    rows = len(ch.inserted["loom.qa_sources"])
    outcomes = {STANDARD: iter(["yes"]), PRIVATE: iter(private)}

    async def _admits(auth: Any, org: str, namespace: str, *, flagged: bool) -> bool:
        outcome = next(outcomes[namespace])
        if outcome == "failed":
            fail_closed.note_unreadable()
        return outcome == "yes"

    monkeypatch.setattr(h, "_admits", _admits)
    request_work.begin()
    with pytest.raises(AuthInsufficientError, match="does not administer tracker namespace"):
        await _set(PRIVATE, {"containers": ["acme/a"]})
    assert fail_closed.answered_unverified() is server_s
    assert len(ch.inserted["loom.qa_sources"]) == rows


async def test_an_admin_view_leaves_no_failed_read_noted(_cfg, monkeypatch) -> None:
    """What an answer shows to an admin refuses nothing: a read it could not make is not
    left for a later refusal to count as the server's."""
    from server.auth import fail_closed

    async def _unreadable(auth: Any, org: str, namespace: str, *, flagged: bool) -> bool:
        fail_closed.note_unreadable()
        return False

    monkeypatch.setattr(h, "_admits", _unreadable)
    fail_closed.reset()
    entry = qs.NamespaceEntry(org=ORG, namespace=PRIVATE, source=SOURCE, repos=(), restricted=True)
    assert await h._administered(ORG, [entry]) == set()
    assert not fail_closed.unreadable()


async def test_a_dry_run_checks_and_writes_nothing(_cfg, present) -> None:
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    rows = len(ch.inserted["loom.qa_sources"])
    out = await _set(PRIVATE, {"containers": ["acme/a", "acme/gone"]}, dry_run=True)
    assert out.dry_run and not out.written and len(ch.inserted["loom.qa_sources"]) == rows
    assert out.check.ok and out.check.unmatched_containers == ["acme/gone"]
    assert present == [["acme/a", "acme/gone"]]


async def test_a_write_stores_the_audience_and_leaves_every_other_namespace_as_it_was(
    _cfg, present
) -> None:
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    before = _stored(ch)
    out = await _set(PRIVATE, {"containers": ["acme/a"], "values": ["billing"]})
    assert out.written and out.check.declared
    after = _stored(ch)
    assert after[PRIVATE]["audience"] == {"containers": ["acme/a"], "values": ["billing"]}
    assert json.dumps(after[STANDARD], sort_keys=True) == json.dumps(
        before[STANDARD], sort_keys=True
    )
    # what an older build parses keeps its types
    spec = after[PRIVATE]
    assert isinstance(spec["repos"], list) and spec["restricted"] is True
    assert isinstance(spec["join_policy"], str)
    assert qs.namespace_entries()[(ORG, PRIVATE)].audience == Audience(
        containers=["acme/a"], values=["billing"]
    )
    # null removes it: the namespace then serves nothing
    out = await _set(PRIVATE, None)
    assert "audience" not in _stored(ch)[PRIVATE] and not out.check.ok
    assert qs.namespace_entries()[(ORG, PRIVATE)].audience is None


async def test_a_write_keeps_what_was_written_during_its_check(_cfg, present, monkeypatch) -> None:
    """The check can take seconds: the row written is the one read after it, so a
    rotation or another namespace's edit made meanwhile is kept."""
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    check = h.audience_check

    async def _written_during(*a: Any, **kw: Any) -> Any:
        src = rs.find(ORG, SOURCE)
        assert src is not None
        edited = {**src.namespaces[STANDARD], "repos": ["acme/a", "acme/b"]}
        await rs.insert_source(
            dataclasses.replace(
                src, user="loom_ro2", namespaces={**src.namespaces, STANDARD: edited}
            )
        )
        return await check(*a, **kw)

    monkeypatch.setattr(h, "audience_check", _written_during)
    await _set(PRIVATE, {"containers": ["acme/a"]})
    assert ch.inserted["loom.qa_sources"][-1]["user"] == "loom_ro2"
    stored = _stored(ch)
    assert stored[STANDARD]["repos"] == ["acme/a", "acme/b"]
    assert stored[PRIVATE]["audience"] == {"containers": ["acme/a"], "values": []}


async def test_rotate_and_set_mapping_carry_the_audience_forward(_cfg, present) -> None:
    ch = _cfg
    await handle_tracker_source_add(_add_input())
    await _set(PRIVATE, {"containers": ["acme/a"]})
    await handle_tracker_source_rotate(
        TrackerSourceRotateInput(org=ORG, name=SOURCE, user="loom_ro2", password="n3w")
    )
    assert _stored(ch)[PRIVATE]["audience"] == {"containers": ["acme/a"], "values": []}
    await handle_tracker_source_set_mapping(
        TrackerSourceSetMappingInput(org=ORG, name=SOURCE, mapping=None)
    )
    assert _stored(ch)[PRIVATE]["audience"] == {"containers": ["acme/a"], "values": []}


async def test_an_add_stores_a_private_namespaces_audience_and_refuses_a_public_ones(
    _cfg,
) -> None:
    ch = _cfg
    with pytest.raises(ValidationError) as e:
        await handle_tracker_source_add(
            _add_input(
                namespaces=[
                    {"namespace": STANDARD, "repos": ["acme/a"], "audience": {"values": ["v"]}}
                ]
            )
        )
    assert e.value.to_detail()["code"] == "BAD_AUDIENCE"
    out = await handle_tracker_source_add(
        _add_input(
            namespaces=[
                {"namespace": STANDARD, "repos": ["acme/a"]},
                {
                    "namespace": PRIVATE,
                    "repos": ["acme/b"],
                    "restricted": True,
                    "audience": {"containers": ["acme/b"]},
                },
            ]
        )
    )
    stored = _stored(ch)
    assert stored[PRIVATE]["audience"] == {"containers": ["acme/b"], "values": []}
    assert "audience" not in stored[STANDARD]
    planned = {n["namespace"]: n for n in out.namespaces}
    assert planned[PRIVATE]["audience"] == {"containers": ["acme/b"], "values": []}


async def test_an_add_answers_the_check_of_each_private_namespace_it_names(_cfg, present) -> None:
    """A private namespace added without an audience shows its check failing, by name. One
    with an audience has its containers read once the source is stored; a dry run, before
    there is a stored source to read them with, leaves them unchecked, and says so only to
    a namespace that names containers."""
    other, by_value = f"{PRIVATE}-b", f"{PRIVATE}-c"
    namespaces = [
        {"namespace": STANDARD, "repos": ["acme/a"]},
        {"namespace": PRIVATE, "repos": ["acme/b"], "restricted": True},
        {
            "namespace": other,
            "repos": ["acme/b"],
            "restricted": True,
            "audience": {"containers": ["acme/a", "acme/gone"]},
        },
        {
            "namespace": by_value,
            "repos": ["acme/b"],
            "restricted": True,
            "audience": {"values": ["v"]},
        },
    ]
    dry = await handle_tracker_source_add(_add_input(namespaces=namespaces, dry_run=True))
    none, declared, values_only = dry.audiences
    assert (none.namespace, none.ok) == (PRIVATE, False) and PRIVATE in none.problem
    assert declared.namespace == other and declared.ok
    assert declared.notes == ["containers unchecked: the source is not added yet"]
    assert values_only.namespace == by_value and values_only.ok
    assert not [n for n in values_only.notes if "containers" in n]
    assert present == []
    out = await handle_tracker_source_add(_add_input(namespaces=namespaces))
    assert [(c.namespace, c.ok) for c in out.audiences] == [
        (PRIVATE, False),
        (other, True),
        (by_value, True),
    ]
    assert out.audiences[1].unmatched_containers == ["acme/gone"]
    assert present == [["acme/a", "acme/gone"]]


def test_tracker_namespaces_are_parsed_once_per_configuration(monkeypatch) -> None:
    """Every tracker request builds its namespace: the configuration is parsed once, and
    again only when it changes."""
    from server.tracker.domain import namespaces

    def _configured(later: str) -> str:
        entries = {
            f"tracker-{i}": {"org": ORG, "source": "qa", "repos": [f"acme/r{i}"]} for i in range(20)
        }
        # strips to a name already given: the later entry wins
        entries[" tracker-7"] = {"org": ORG, "source": "qa", "repos": [later]}
        sources = {"qa": {"host": "db.example.com", "database": "loom"}}
        return json.dumps({"sources": sources, "namespaces": entries})

    monkeypatch.setattr(qs.settings, "tracker_sources_json", _configured("acme/later"))
    qs.reset_for_tests()
    parsed: list[str] = []
    parse = qs._entry_from_json

    def _counted(org: str, ns: str, source: str, raw: Any) -> Any:
        parsed.append(ns)
        return parse(org, ns, source, raw)

    monkeypatch.setattr(qs, "_entry_from_json", _counted)
    built = namespaces.tracker_namespace(ORG, "tracker-7")
    assert built is not None and built.repos == ("acme/later",)
    assert len(parsed) == 20
    for _ in range(3):
        assert namespaces.tracker_namespace(ORG, "tracker-7") == built
    assert namespaces.tracker_namespace(ORG, "tracker-missing") is None
    assert namespaces.tracker_namespace("another-org", "tracker-7") is None
    assert built == namespaces.org_namespaces(ORG)["tracker-7"]
    assert len(parsed) == 20
    monkeypatch.setattr(qs.settings, "tracker_sources_json", _configured("acme/changed"))
    changed = namespaces.tracker_namespace(ORG, "tracker-7")
    assert changed is not None and changed.repos == ("acme/changed",)
    assert len(parsed) == 40


def test_a_remembered_duplicate_check_is_not_replayed_once_an_audience_it_read_changes(
    monkeypatch,
) -> None:
    from server.tracker.app import dupcheck
    from tests.unit import _tracker_statements as ts

    spec = {"repos": ["acme/a"], "restricted": True, "audience": {"containers": ["acme/a"]}}
    ts.configure(monkeypatch, {PRIVATE: spec})
    monkeypatch.setattr("server.auth.context.current_caller", lambda: ("alice", ts.ORG))
    draft = "reader crash after the widget upgrade"
    dupcheck._RECENT.clear()
    try:
        dupcheck.remember_answer(ts.ORG, "code-a", draft, "answer", read=[PRIVATE])
        assert dupcheck.recent_answer(ts.ORG, "code-a", draft, "") == "answer"
        ts.configure(monkeypatch, {PRIVATE: {**spec, "audience": {"containers": ["acme/b"]}}})
        assert dupcheck.recent_answer(ts.ORG, "code-a", draft, "") is None
    finally:
        dupcheck._RECENT.clear()


# ---------------------------------------------------------------- the check


async def test_without_an_audience_the_check_fails_naming_the_namespace() -> None:
    out = await audience_check(SOURCE, "db", None, PRIVATE, None, deadline=_deadline())
    assert not out.ok and not out.declared
    assert out.problem == (
        f"private namespace {PRIVATE} declares no audience; it serves nothing until a "
        "namespace admin declares one"
    )


async def test_unmatched_containers_are_named_to_an_admin_and_counted_for_anyone(present) -> None:
    report = rc.diff(SOURCE, "db", _full_schema())
    aud = Audience(containers=["acme/a", "acme/gone"], values=["v"])
    admin = await audience_check(SOURCE, "db", report, PRIVATE, aud, deadline=_deadline())
    assert admin.ok and admin.unmatched_containers == ["acme/gone"] and admin.unmatched_count == 1
    assert (admin.containers, admin.values) == (2, 1)
    assert admin.tables["support_cases"] == "containers+values"
    assert admin.tables[INSTANCES] == "values"
    entry = qs.NamespaceEntry(
        org=ORG, namespace=PRIVATE, source=SOURCE, repos=(), restricted=True, audience=aud
    )
    (viewer,) = await h.audience_checks(
        SOURCE, "db", report, [entry], admin=set(), deadline=_deadline()
    )
    assert viewer.unmatched_containers == [] and viewer.unmatched_count == 1


async def test_the_namespaces_of_a_source_are_checked_with_one_read_of_their_containers(
    present,
) -> None:
    report = rc.diff(SOURCE, "db", _full_schema())
    entries = [
        qs.NamespaceEntry(
            org=ORG,
            namespace=f"tracker-{c}",
            source=SOURCE,
            repos=(),
            restricted=True,
            audience=Audience(containers=[f"acme/{c}"]),
        )
        for c in ("a", "b", "c")
    ]
    checks = await h.audience_checks(
        SOURCE, "db", report, entries, admin={"tracker-b"}, deadline=_deadline()
    )
    assert present == [["acme/a", "acme/b", "acme/c"]]
    assert [(c.namespace, c.unmatched_count, c.unmatched_containers) for c in checks] == [
        ("tracker-a", 0, []),
        ("tracker-b", 1, ["acme/b"]),
        ("tracker-c", 1, []),
    ]


def test_the_check_words_what_admits_each_table() -> None:
    cases = [
        (Reach(containers=True), "containers"),
        (Reach(values=True), "values"),
        (Reach(containers=True, values=True), "containers+values"),
        (Reach(whole=True), "configured container"),
        (Reach(), "not covered"),
    ]
    for r, words in cases:
        assert h._reach_words(r) == words, r


async def test_values_on_a_table_without_the_column_are_noted() -> None:
    described = _full_schema()
    del described["support_cases"]["audience"]
    report = rc.diff(SOURCE, "db", described)
    out = await audience_check(
        SOURCE, "db", report, PRIVATE, Audience(values=["v"]), deadline=_deadline()
    )
    assert "values match nothing in support_cases: it has no audience column" in out.notes
    assert out.tables["support_cases"] == "not covered"


async def test_a_failed_read_is_a_note_and_the_verdict_follows_the_declaration(
    monkeypatch,
) -> None:
    async def _fails(*a: Any, **k: Any) -> set[str]:
        raise RuntimeError("upstream text that must not show")

    monkeypatch.setattr(source_health, "containers_present", _fails)
    report = rc.diff(SOURCE, "db", _full_schema())
    aud = Audience(containers=["acme/a"])
    out = await audience_check(SOURCE, "db", report, PRIVATE, aud, deadline=_deadline())
    assert out.ok and out.notes == ["containers unchecked: RuntimeError"]
    unreachable = await audience_check(SOURCE, "db", None, PRIVATE, aud, deadline=_deadline())
    assert unreachable.ok and unreachable.notes == [
        "containers unchecked: the source did not answer"
    ]


def test_a_customer_part_the_audience_refused_is_named_and_never_counted() -> None:
    from server.tracker.app import router

    sec = router.Section(
        template="customer_state",
        title="Customer: escalations, instances, incidents",
        access="restricted",
        params={},
        why="",
        status="served",
        rows={"org_name": "Example Corp", "escalations": []},
        parts_not_provided={
            "instances": [f"audience:{INSTANCES}"],
            "incidents": ["audience:slack_incidents"],
        },
    )
    ans = router.TrackerAnswer(
        intent="customer_state", anchors={}, namespace=PRIVATE, sections=[sec]
    )
    assert router.render_lines(ans) == [
        "Customer Example Corp: 0 escalation(s) in the window.",
        f"{sec.title}: instances not provided, it needs audience:{INSTANCES} "
        "(template customer_state).",
        f"{sec.title}: incidents not provided, it needs audience:slack_incidents "
        "(template customer_state).",
    ]
