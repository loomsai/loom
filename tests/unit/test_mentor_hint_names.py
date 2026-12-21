"""A mentor hint names no repository, and a tracker source is reported only in the org
the tracker sources belong to.

`code_index_unused` gives the number of indexed repositories the agent can read and
points at `code.repos`, which lists to each caller the repositories it can read. A
profile holds that number and no repository or code namespace name, so nothing a profile
hint reaches carries one: a response's hint on both transports, the `mentor` section of
`context.pack`, the mentor line of the MCP handshake, and `mentor.brief` as JSON and as
the CLI's table.

The tracker sources belong to the org their namespace entries name. A profile of that
org lists the configured sources that have a credential. A profile of any other org, and
every profile while no entry names an org, lists none: `tracker_unused` stays quiet, the
`tracker` plane is not available and the per-call rules name no tracker op.

Profiles are read through the fake store of `tests.unit.test_mentor`; the tracker
registry is the real one, fed by settings. No ClickHouse."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import Response

import tests.unit.test_mentor as tm
from server.code.domain.index import repos as code_repos
from server.core import ch as core_ch
from server.core import ttl_cache
from server.insights.api.models_mentor import MentorBriefInput, MentorBriefOutput
from server.insights.app import mentor as m
from server.insights.app import mentor_brief as handler
from server.insights.app import mentor_rules
from server.memory.api.models_context import ContextPackInput
from server.memory.app import context_pack
from server.observability import ledger
from server.operations.registry import OPERATIONS_BY_NAME
from server.settings import settings
from server.transport import http, mcp_outcome, mcp_tools
from tests.unit._tracker_config import tracker_credentials_json, tracker_sources_json

_NAMESPACE, _AGENT = "team", "bot"
_REPO, _CODE_NAMESPACE = "acme/vault-ledger", "code-vault"
# In the repository's name and in its code namespace's, and in nothing else a case reads.
_NAMED = "vault"
_SOURCE = "acme-triage"
_CODE_OPS = ("code.search", "code.symbol", "code.callers", "code.grep", "code.repos")
# Three frame lines under an exception head.
_TRACE = (
    "Traceback (most recent call last):\n"
    '  File "app/jobs.py", line 41, in run\n'
    '  File "app/store.py", line 12, in load\n'
    '  File "app/rows.py", line 7, in window\n'
    "KeyError: 'window'\n"
)


@pytest.fixture(autouse=True)
def _fresh(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    m.reset_cache()
    monkeypatch.setattr(settings, "mentor_ttl_seconds", 3600, raising=False)
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 6, raising=False)
    # No tracker source until a case configures one.
    for name in ("tracker_sources_json", "tracker_credentials_json"):
        monkeypatch.setattr(settings, name, "", raising=False)
    monkeypatch.setattr(settings, "tracker_self_service_enabled", False, raising=False)
    yield
    m.reset_cache()
    ledger.set_hint_context("")


def _wired(monkeypatch: pytest.MonkeyPatch, store: dict[str, Any], *entries: Any) -> None:
    """One fake store behind the profile read and the reads `mentor.brief` makes, and
    the code entries the server is configured with, each listed to the caller as
    readable."""
    ch = tm._CH({**tm._EVIDENCE_ROWS, tm.M_RETENTION: [{"retention_days": 0}], **store})
    monkeypatch.setattr(core_ch, "get_client", lambda: ch)
    monkeypatch.setattr(handler, "get_client", lambda: ch)
    monkeypatch.setattr(code_repos, "configured_repos", lambda: list(entries))
    tm.gate_lists(monkeypatch)


def _profile(org: str = "acme") -> mentor_rules.MentorProfile:
    """The profile of the agent in `org`, read and cached."""
    profile = asyncio.run(m.mentor_profile(org, _NAMESPACE, _AGENT, auth=None))
    assert profile is not None
    return profile


def _here(org: str = "acme") -> dict[str, Any]:
    return {"org": org, "namespace": _NAMESPACE, "agent": _AGENT}


def _call(
    op: str, args: dict[str, Any], result: dict[str, Any], *, org: str = "acme"
) -> tuple[str, str]:
    """The hint a call under the agent in `org` is told."""
    hint = m.call_hint(op, args, result, session_key="s1", **_here(org))
    assert hint is not None
    return hint


def _brief(org: str = "acme") -> MentorBriefOutput:
    return asyncio.run(handler.handle_mentor_brief(MentorBriefInput(**_here(org))))


def _planes(out: MentorBriefOutput) -> dict[str, bool | None]:
    return {p.plane: p.available for p in out.planes}


# --- a repository ---------------------------------------------------------------------


@pytest.fixture
def code_profile(monkeypatch: pytest.MonkeyPatch) -> mentor_rules.MentorProfile:
    """The cached profile of an agent. The org has one indexed repository, in a code
    namespace that is not org-readable and that the gate lists to the caller as
    readable."""
    _wired(
        monkeypatch,
        tm._store(tm._usage(memory__set=40, memory__search=30), 5),
        SimpleNamespace(
            org="acme",
            namespace=_CODE_NAMESPACE,
            repo=_REPO,
            classification="standard",
            org_readable=False,
        ),
    )
    profile = _profile()
    assert profile.facts["repos"] == 1 and profile.hint("code_index_unused") is not None
    return profile


def test_a_profile_holds_no_repository_name_and_no_code_namespace_name(
    code_profile: mentor_rules.MentorProfile,
) -> None:
    held = repr(code_profile)
    assert _REPO not in held and _CODE_NAMESPACE not in held and _NAMED not in held, held
    assert "repo_names" not in code_profile.facts
    counted = {k: code_profile.facts[k] for k in ("repos", "repo_entries")}
    assert counted == {"repos": 1, "repo_entries": 1}


def test_the_code_index_hint_counts_the_repositories_and_points_at_code_repos(
    code_profile: mentor_rules.MentorProfile,
) -> None:
    hint = code_profile.hint("code_index_unused")
    assert hint is not None
    assert hint.text == (
        "1 indexed repo and 0 code.* calls: code.repos lists the ones you can read; "
        "code.search for a concept, code.symbol for a definition, code.callers for callers, "
        "code.grep for a literal. (call code.repos via loom_op)"
    )
    assert (hint.ops, hint.evidence, hint.severity) == (_CODE_OPS, {"repos": 1}, "warning")
    assert len(hint.text) <= mentor_rules.HINT_CHARS
    tm._assert_rendered_cleanly(hint.text)


def test_the_code_index_hint_is_whole_for_a_count_of_four_digits() -> None:
    (hint,) = [
        h
        for h in mentor_rules.evaluate_rules({"memory.set": 40}, 1, {"repos": 1234})
        if h.code == "code_index_unused"
    ]
    assert hint.text.startswith("1234 indexed repos and 0 code.* calls: code.repos lists")
    assert hint.text.endswith("code.grep for a literal. (call code.repos via loom_op)")
    assert len(hint.text) <= mentor_rules.HINT_CHARS and "…" not in hint.text
    tm._assert_rendered_cleanly(hint.text)


def test_a_call_under_the_agent_is_told_the_count_and_code_repos(
    code_profile: mentor_rules.MentorProfile,
) -> None:
    code, text = _call("memory.list", {}, {"items": []})
    assert code == "code_index_unused"
    assert "1 indexed repo and 0 code.* calls" in text and "code.repos" in text
    assert _NAMED not in text


@pytest.mark.parametrize("transport", ["http", "mcp"])
def test_a_response_hint_names_no_repository(
    code_profile: mentor_rules.MentorProfile, transport: str
) -> None:
    if transport == "mcp":
        told = mcp_outcome._mentor_hint(
            "memory.list", _here(), {"items": []}, "mcp-session-1", mcp_tools.mentor_namer(None)
        )
        assert told is not None
        code, text = told
    else:
        response = Response()
        asked = {**_here(), "session_id": "s1"}
        http._mentor_headers(OPERATIONS_BY_NAME["memory.list"], asked, {"items": []}, response)
        code, text = response.headers["X-Loom-Hint-Code"], response.headers["X-Loom-Hint"]
    assert code == "code_index_unused" and ledger.current_hint_code() == code
    assert "code.repos" in text and _NAMED not in text


def test_the_mentor_section_of_a_pack_names_no_repository(
    code_profile: mentor_rules.MentorProfile,
) -> None:
    put: dict[str, tuple[str, dict[str, Any]]] = {}

    def _put(name: str, body: str, **meta: Any) -> None:
        put[name] = (body, meta)

    asked = ContextPackInput(**_here(), mode="startup")
    asyncio.run(context_pack._advisory_mentor(asked, lambda _name: True, _put))
    body, meta = put["mentor"]
    assert "code_index_unused" in meta["extra_meta"]["shown"]
    assert "code_index_unused: 1 indexed repo and 0 code.* calls" in body
    assert _NAMED not in body and _NAMED not in repr(meta)


def test_the_handshake_mentor_line_names_no_repository(
    code_profile: mentor_rules.MentorProfile,
) -> None:
    line = m.top_hint_line("acme", _NAMESPACE, _AGENT, auth=None)
    assert "`code_index_unused`: 1 indexed repo and 0 code.* calls" in line
    assert "code.repos" in line and _NAMED not in line


def test_the_brief_names_no_repository_and_reports_the_code_index_available(
    code_profile: mentor_rules.MentorProfile,
) -> None:
    out = _brief()
    (hint,) = [h for h in out.hints if h.code == "code_index_unused"]
    assert (hint.ops, hint.evidence) == (list(_CODE_OPS), {"repos": 1})
    assert _NAMED not in out.model_dump_json()
    assert _NAMED not in handler.render_table(out)
    assert _planes(out)["code index"] is True


def test_a_registry_that_could_not_be_read_leaves_the_code_index_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mentor cannot tell whether the agent reads an indexed repository: the plane
    answers null, `skipped` names the fact and no hint speaks of the code index. A
    registry that was read and holds no entry of the org answers false."""
    _wired(monkeypatch, tm._store(tm._usage(memory__set=40, memory__search=30), 5))
    # Read, with no entry of the org: the plane is known not to be available.
    assert _planes(_brief())["code index"] is False
    m.reset_cache()

    def _unread() -> list[Any]:
        raise code_repos.RegistryUnread("the registry of repositories is not read yet")

    monkeypatch.setattr(code_repos, "configured_repos", _unread)
    out = _brief()
    assert _planes(out)["code index"] is None
    assert out.skipped == ["repos: RegistryUnread"]
    assert "code_index_unused" not in {h.code for h in out.hints}
    profile = m.cached_profile("acme", _NAMESPACE, _AGENT, auth=None)
    assert profile is not None and "repos" not in profile.facts
    # A search that abstains on an identifier is not pointed at the code index either.
    code, _text = _call("memory.search", {"query": "Ledger::merge"}, {"abstain": True})
    assert code not in ("search_abstain_code", "search_identifier_query"), code


# --- a tracker source -----------------------------------------------------------------


@pytest.fixture
def tracker_of_acme(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tracker sources belong to org `acme`: one source with a credential. The agent
    made 40 writes, 12 of them tagged as test results, in an org with no code entry."""
    monkeypatch.setattr(
        settings,
        "tracker_sources_json",
        tracker_sources_json({"acme/widgets": "tracker-acme"}, org="acme", source=_SOURCE),
    )
    monkeypatch.setattr(
        settings, "tracker_credentials_json", tracker_credentials_json(source=_SOURCE)
    )
    _wired(monkeypatch, tm._store(tm._usage(memory__set=40), 5, tracker_tagged_sets=12))


def test_a_profile_of_the_sources_org_lists_its_sources(tracker_of_acme: None) -> None:
    profile = _profile("acme")
    assert profile.facts["tracker_sources"] == [_SOURCE]
    hint = profile.hint("tracker_unused")
    assert hint is not None and f"the tracker source ('{_SOURCE}') answers" in hint.text
    assert hint.evidence == {"tracker_tagged_sets": 12, "sources": [_SOURCE]}


def test_a_profile_of_another_org_lists_no_tracker_source(tracker_of_acme: None) -> None:
    profile = _profile("zeta")
    assert profile.facts["tracker_sources"] == []
    assert profile.facts["tracker_tagged_sets"] == 12
    assert "tracker_unused" not in tm._codes(profile)
    assert _SOURCE not in repr(profile)
    # The fact was read, not skipped: the plane is known not to be available.
    assert [s for s in profile.skipped if s.startswith("tracker_sources")] == []


def test_no_profile_lists_a_tracker_source_whose_entries_name_no_org(
    tracker_of_acme: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    unowned = json.loads(settings.tracker_sources_json)
    for entry in unowned["namespaces"].values():
        del entry["org"]
    monkeypatch.setattr(settings, "tracker_sources_json", json.dumps(unowned))
    profile = _profile("acme")
    assert profile.facts["tracker_sources"] == []
    assert "tracker_unused" not in tm._codes(profile)
    assert _SOURCE not in repr(profile)
    assert [s for s in profile.skipped if s.startswith("tracker_sources")] == []


def test_a_write_in_another_org_is_pointed_at_no_tracker_op(tracker_of_acme: None) -> None:
    _profile("zeta")
    code, text = _call(
        "memory.set", {"memory_key": "crash/1", "value": _TRACE}, {"memory_id": "1"}, org="zeta"
    )
    assert code == "set_stack_trace"
    assert "context.offload" in text and "tracker." not in text
    code, text = _call(
        "memory.set",
        {"memory_key": "note", "value": "CI is red on #81234"},
        {"memory_id": "2"},
        org="zeta",
    )
    assert code == "set_issue_reference"
    assert "memory_schema.register" in text and "tracker." not in text


def test_a_stack_trace_written_in_the_sources_org_is_pointed_at_tracker_similar(
    tracker_of_acme: None,
) -> None:
    _profile("acme")
    code, text = _call(
        "memory.set", {"memory_key": "crash/1", "value": _TRACE}, {"memory_id": "1"}, org="acme"
    )
    assert code == "set_stack_trace" and "tracker.similar" in text


def test_the_brief_of_another_org_names_no_tracker_source_and_reports_no_tracker(
    tracker_of_acme: None,
) -> None:
    out = _brief("zeta")
    assert out.sessions == 5 and out.usage == {"memory.set": 40}
    assert _SOURCE not in out.model_dump_json()
    assert _SOURCE not in handler.render_table(out)
    assert _planes(out)["tracker"] is False


def test_a_removed_tracker_source_leaves_the_profile_when_the_profile_is_read_again(
    tracker_of_acme: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A profile is kept for `LOOM_MENTOR_TTL_SECONDS`: until then it lists a source the
    configuration no longer holds and sends no statement, and the next read lists none."""
    clock = [1000.0]
    frozen = SimpleNamespace(monotonic=lambda: clock[0])
    monkeypatch.setattr(ttl_cache, "time", frozen)
    monkeypatch.setattr(m, "time", frozen)
    assert _profile().facts["tracker_sources"] == [_SOURCE]
    monkeypatch.setattr(settings, "tracker_sources_json", "", raising=False)
    monkeypatch.setattr(settings, "tracker_credentials_json", "", raising=False)
    sent = len(core_ch.get_client().sqls)
    clock[0] += settings.mentor_ttl_seconds - 1
    assert _profile().facts["tracker_sources"] == [_SOURCE]
    assert len(core_ch.get_client().sqls) == sent
    clock[0] += 2
    assert _profile().facts["tracker_sources"] == []
    assert len(core_ch.get_client().sqls) > sent
