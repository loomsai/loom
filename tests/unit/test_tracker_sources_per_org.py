"""Each org has its own tracker sources and namespaces: an operator source serves the one
org its namespace entries name, a registry row serves its own org, and nothing collides
across orgs. Within an org, the operator's source wins by name and its entry by
namespace."""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest

import server.tracker.domain.namespaces as qn
import server.tracker.domain.sources as qs
from server.settings import Settings, settings

A, B = "acme", "globex"
ENDPOINT = {"host": "a.example.com", "database": "record_a"}


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    sources: dict[str, Any],
    namespaces: dict[str, Any],
    credentials: dict[str, Any] | None = None,
) -> None:
    monkeypatch.setattr(
        settings, "tracker_sources_json", json.dumps({"sources": sources, "namespaces": namespaces})
    )
    monkeypatch.setattr(settings, "tracker_credentials_json", json.dumps(credentials or {}))


def _row(org: str, name: str, namespaces: dict[str, Any], **over: Any) -> qs.DbSource:
    fields: dict[str, Any] = {
        "org": org,
        "name": name,
        "host": f"{org}.example.com",
        "port": 8443,
        "secure": True,
        "database": f"record_{org}",
        "user": f"{org}_ro",
        "password": "pw",
        "namespaces": namespaces,
    }
    return qs.DbSource(**{**fields, **over})


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.setattr(settings, "tracker_self_service_enabled", True)
    qs.reset_for_tests()
    qs.set_registered([])
    yield
    qs.set_registered([])
    qs.reset_for_tests()


def test_each_org_reads_only_the_sources_and_namespaces_its_entries_name(monkeypatch) -> None:
    _configure(
        monkeypatch,
        {"rec-a": ENDPOINT, "rec-b": {"host": "b.example.com", "database": "record_b"}},
        {
            "tracker-a": {"org": A, "source": "rec-a", "repos": ["acme/widgets"]},
            "tracker-b": {"org": B, "source": "rec-b", "repos": ["globex/gears"]},
        },
        {"rec-a": {"user": "a_ro", "password": "x"}, "rec-b": {"user": "b_ro", "password": "y"}},
    )
    assert set(qs.endpoints_for(A)) == {"rec-a"} and set(qs.endpoints_for(B)) == {"rec-b"}
    assert qs.endpoints_for(A)["rec-a"].org == A
    assert qs.key_for(A, "rec-a") == "rec-a" and qs.key_for(B, "rec-a") is None
    assert set(qs.namespace_entries_for(A)) == {"tracker-a"}
    assert qs.namespace_entry(B, "tracker-a") is None
    assert qs.credentials_for("rec-b") == ("b_ro", "y")
    assert qs.operator_orgs() == {A, B}
    assert qn.tracker_namespace(A, "tracker-a") is not None
    assert qn.tracker_namespace(B, "tracker-a") is None
    assert qn.repo_namespaces(A) == {"acme/widgets": "tracker-a"}
    assert qn.repo_namespaces(B) == {"globex/gears": "tracker-b"}


def test_two_orgs_may_name_the_same_namespace(monkeypatch) -> None:
    """The operator's entry binds org A's `tracker-x`, and org B's registry row binds a
    `tracker-x` of its own."""
    _configure(
        monkeypatch,
        {"rec-a": ENDPOINT},
        {"tracker-x": {"org": A, "source": "rec-a", "repos": ["acme/widgets"]}},
    )
    qs.set_registered([_row(B, "rec-b", {"tracker-x": {"repos": ["globex/gears"]}})])
    a, b = qn.tracker_namespace(A, "tracker-x"), qn.tracker_namespace(B, "tracker-x")
    assert a is not None and b is not None
    assert (a.credential, a.repos) == ("rec-a", ("acme/widgets",))
    assert (b.credential, b.repos) == (qs.registry_key(B, "rec-b"), ("globex/gears",))
    assert [(c.org, c.namespace) for c in qn.configured_namespaces()] == [
        (A, "tracker-x"),
        (B, "tracker-x"),
    ]


def test_an_entry_that_names_no_org_does_not_serve_and_is_logged_once(monkeypatch, caplog) -> None:
    _configure(
        monkeypatch,
        {"rec-a": ENDPOINT},
        {
            "tracker-a": {"org": A, "source": "rec-a"},
            "tracker-orgless": {"source": "rec-a", "repos": ["acme/hidden"]},
            "tracker-blank": {"org": " ", "source": "rec-a"},
        },
    )
    with caplog.at_level(logging.ERROR):
        assert set(qs.namespace_entries()) == {(A, "tracker-a")}
        monkeypatch.setattr(settings, "tracker_credentials_json", '{"rec-a": {}}')
        assert set(qs.namespace_entries()) == {(A, "tracker-a")}
    said = [r.getMessage() for r in caplog.records]
    assert sum("'tracker-orgless' names no org" in m for m in said) == 1
    assert sum("'tracker-blank' names no org" in m for m in said) == 1
    assert not any("acme/hidden" in m for m in said)


def test_a_source_named_by_two_orgs_serves_neither(monkeypatch, caplog) -> None:
    _configure(
        monkeypatch,
        {"shared": ENDPOINT, "rec-a": {"host": "own.example.com", "database": "own"}},
        {
            "tracker-a": {"org": A, "source": "shared"},
            "tracker-b": {"org": B, "source": "shared"},
            "tracker-own": {"org": A, "source": "rec-a"},
        },
        {"shared": {"user": "ro", "password": "pw"}},
    )
    with caplog.at_level(logging.ERROR):
        assert set(qs.endpoints()) == {"rec-a"}
        assert set(qs.namespace_entries()) == {(A, "tracker-own")}
    assert not qs.credential_configured("shared")
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "source 'shared' is named by namespaces of orgs 'acme' and 'globex'" in said


def test_a_source_name_with_a_slash_does_not_serve(monkeypatch, caplog) -> None:
    _configure(monkeypatch, {"acme/rec": ENDPOINT}, {"tracker-a": {"org": A, "source": "acme/rec"}})
    with caplog.at_level(logging.ERROR):
        assert qs.endpoints() == {} and qs.namespace_entries() == {}
    said = " ".join(r.getMessage() for r in caplog.records)
    assert "source 'acme/rec'" in said and 'a source name has no "/"' in said


def test_a_registry_row_of_another_org_keeps_its_own_key_and_credential(monkeypatch) -> None:
    """Org B registers `rec` while the operator's `rec` serves org A: each org reads its
    own, under keys that cannot collide."""
    _configure(
        monkeypatch,
        {"rec": ENDPOINT},
        {"tracker-a": {"org": A, "source": "rec"}},
        {"rec": {"user": "a_ro", "password": "x"}},
    )
    qs.set_registered([_row(B, "rec", {"tracker-b": {"repos": ["globex/gears"]}})])
    key = qs.registry_key(B, "rec")
    assert key == "globex/rec" and qs.key_for(B, "rec") == key and qs.key_for(A, "rec") == "rec"
    assert qs.key_name(key) == qs.key_name("rec") == "rec"
    assert qs.endpoint(key) == qs.endpoints_for(B)["rec"]
    assert (qs.endpoint(key).name, qs.endpoint(key).org, qs.endpoint(key).host) == (
        "rec",
        B,
        "globex.example.com",
    )
    assert qs.credentials_for(key) == ("globex_ro", "pw")
    assert qs.credentials_for("rec") == ("a_ro", "x")
    assert qs.namespace_entry(B, "tracker-b").source == key
    assert qs.source_origin(key) == "registry" and qs.source_origin("rec") == "config"
    # a registry row is no operator org: a cell's configured orgs count the operator's
    assert qs.operator_orgs() == {A}


def test_within_an_org_the_operator_wins_by_name_and_by_namespace(monkeypatch) -> None:
    _configure(
        monkeypatch,
        {"rec": ENDPOINT},
        {"tracker-a": {"org": A, "source": "rec", "repos": ["acme/operator"]}},
        {"rec": {"user": "a_ro", "password": "x"}},
    )
    row = _row(
        A,
        "rec",
        {"tracker-a": {"repos": ["acme/row"]}, "tracker-extra": {"repos": ["acme/extra"]}},
    )
    qs.set_registered([row])
    assert set(qs.endpoints()) == {"rec"}
    assert qs.credentials_for("rec") == ("a_ro", "x")
    assert qs.namespace_entry(A, "tracker-a").repos == ("acme/operator",)
    # the row's other namespace reads the operator's source of the name
    assert qs.namespace_entry(A, "tracker-extra").source == "rec"


def test_a_new_registry_snapshot_is_read_at_once(monkeypatch) -> None:
    _configure(monkeypatch, {}, {})
    assert qs.endpoints_for(B) == {}
    qs.set_registered([_row(B, "rec", {"tracker-b": {}})])
    assert set(qs.endpoints_for(B)) == {"rec"}
    qs.set_registered([])
    assert qs.endpoints_for(B) == {}
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False)
    qs.set_registered([_row(B, "rec", {"tracker-b": {}})])
    assert qs.endpoints_for(B) == {}


def test_the_operator_orgs_of_a_candidate_configuration_are_read_quietly(caplog) -> None:
    text = json.dumps(
        {
            "sources": {"rec": ENDPOINT},
            "namespaces": {
                "tracker-a": {"org": A, "source": "rec"},
                "tracker-b": {"org": B, "source": "nowhere"},
                "tracker-orgless": {"source": "rec"},
            },
        }
    )
    config = Settings(_env_file=None, tracker_sources_json=text)
    with caplog.at_level(logging.ERROR):
        assert qs.operator_orgs_for(config) == {A, B}
        assert qs.operator_orgs_for(Settings(_env_file=None, tracker_sources_json="")) == set()
    assert caplog.records == []
