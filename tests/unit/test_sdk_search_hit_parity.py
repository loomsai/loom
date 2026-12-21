"""`MemorySearchHit` carries exactly the fields the server's search hit
serves, so a field added on the server cannot be dropped by the SDK unnoticed."""

from __future__ import annotations

from dataclasses import fields

from loom.memory import MemorySearchHit, _parse_search_hit

from server.memory.api.models_search import _MemorySearchHit

_POSITIONAL_HIT_FIELDS = (
    "memory_key memory_type content_excerpt distance similarity namespace code_state "
    "rank_score below_threshold temporal_anchor temporal_confidence valid_at source "
    "parent_memory_key via_path tags score_components explanation status superseded_by "
    "superseded_at resolved_from version created_at source_class source_resource_id "
    "verified user_id session_id speaker about_other entities derived_from body_truncated "
    "next reinforcement_count used_count used_cited_count harm_count evidence_count acted_count pinned"
).split()


def test_hit_positional_constructor_preserves_user_and_session() -> None:
    defaults = MemorySearchHit("key", "semantic", "content")
    values = {name: getattr(defaults, name) for name in _POSITIONAL_HIT_FIELDS}
    values.update(user_id="case-user", session_id="case-session", speaker="assistant")
    hit = MemorySearchHit(*(values[name] for name in _POSITIONAL_HIT_FIELDS))
    assert (hit.user_id, hit.session_id, hit.speaker, hit.agent) == (
        "case-user",
        "case-session",
        "assistant",
        "",
    )


def test_hit_positional_pattern_preserves_existing_fields() -> None:
    assert MemorySearchHit.__match_args__ == tuple(_POSITIONAL_HIT_FIELDS)
    hit = MemorySearchHit("key", "semantic", "content", agent="writer")
    assert hit.agent == "writer"


def test_hit_fields_match_the_server_hit() -> None:
    assert {f.name for f in fields(MemorySearchHit)} == set(_MemorySearchHit.model_fields)


def test_hit_keeps_source_role_decision_stage_and_user_contradiction() -> None:
    base = {
        "memory_key": "k",
        "memory_type": "semantic",
        "content_excerpt": "x",
        "distance": 0.1,
        "similarity": 0.9,
    }
    hit = _parse_search_hit(
        base | {"said_by": "mixed", "stage": "undecided", "contradicted_by_user": "2026-11-18"}
    )
    assert (hit.said_by, hit.stage, hit.contradicted_by_user) == (
        "mixed",
        "undecided",
        "2026-11-18",
    )
    bare = _parse_search_hit(base)
    assert (bare.said_by, bare.stage, bare.contradicted_by_user) == ("", "", "")


def test_hit_keeps_scope_and_out_of_date_event() -> None:
    base = {
        "memory_key": "k",
        "memory_type": "semantic",
        "content_excerpt": "x",
        "distance": 0.1,
        "similarity": 0.9,
    }
    event = {"ref": "#12", "kind": "pr", "state": "merged", "at": "2026-01-02T00:00:00Z"}
    scoped = base | {
        "fact_scope": "branch",
        "fact_branch": "feat/x",
        "fact_scope_label": "(branch feat/x merged)",
        "fact_scope_ended": True,
        "event": event | {"cue": "merged"},
    }
    hit = _parse_search_hit(scoped)
    assert (hit.fact_scope, hit.fact_branch, hit.fact_scope_label, hit.fact_scope_ended) == (
        "branch",
        "feat/x",
        "(branch feat/x merged)",
        True,
    )
    assert hit.event == event | {"cue": "merged"}
    # The server leaves an unscoped row's scope fields and an absent event off the wire.
    bare = _parse_search_hit(base)
    assert (bare.fact_scope, bare.fact_branch, bare.fact_scope_label) == ("everywhere", "", "")
    assert (bare.fact_scope_ended, bare.event) == (False, None)


def test_superseded_and_chunk_fields_round_trip() -> None:
    base = {"memory_key": "k", "memory_type": "semantic", "content_excerpt": "x"}
    base |= {"distance": 0.1, "similarity": 0.9}
    hit = _parse_search_hit(
        base
        | {
            "parent_memory_key": "fact/1",
            "status": "superseded",
            "superseded_by": "k2",
            "superseded_at": "2026-09-01T00:00:00Z",
        }
    )
    assert (hit.parent_memory_key, hit.superseded_by, hit.superseded_at) == (
        "fact/1",
        "k2",
        "2026-09-01T00:00:00Z",
    )
    bare = _parse_search_hit(base)
    assert (bare.parent_memory_key, bare.superseded_by, bare.superseded_at) == ("", None, None)


def test_relocated_code_links_round_trip() -> None:
    base = {"memory_key": "k", "memory_type": "semantic", "content_excerpt": "x"}
    base |= {"distance": 0.1, "similarity": 0.9}
    link = {
        "code_namespace": "code-a",
        "path": "src/reader.py",
        "symbol": "reader::load_rows",
        "start_line": 12,
        "end_line": 40,
        "state": "moved",
        "was_path": "src/reader.py",
        "was_symbol": "reader::fetch_rows",
    }
    assert _parse_search_hit(base | {"code_moved": [link]}).code_moved == [link]
    assert _parse_search_hit(base).code_moved == []


def test_the_exact_revision_reaches_the_hit() -> None:
    base = {"memory_key": "k", "memory_type": "semantic", "content_excerpt": "x"}
    base |= {"distance": 0.1, "similarity": 0.9}
    assert _parse_search_hit(base | {"version_text": "9007199254740993"}).version_text == (
        "9007199254740993"
    )
    assert _parse_search_hit(base).version_text == ""


def test_an_upstream_change_reaches_the_hit() -> None:
    base = {"memory_key": "k", "memory_type": "semantic", "content_excerpt": "x"}
    base |= {"distance": 0.1, "similarity": 0.9}
    change = {"key": "fact/base", "change": "revised", "changed_at": "2026-01-02T00:00:00Z"}
    hit = _parse_search_hit(base | {"upstream_changed": True, "upstream_change": change})
    assert (hit.upstream_changed, hit.upstream_change) == (True, change)
    # The server leaves both off the wire when nothing the row rests on changed.
    bare = _parse_search_hit(base)
    assert (bare.upstream_changed, bare.upstream_change) == (None, None)


def test_decision_confirmation_and_kind_state_reach_the_hit() -> None:
    base = {"memory_key": "k", "memory_type": "decision", "content_excerpt": "x"}
    base |= {"distance": 0.1, "similarity": 0.9}
    confirmation = {
        "state": "confirmed",
        "by": [{"actor": "user", "at": "2026-01-02T00:00:00Z", "participant": True}],
    }
    kind_state = {
        "kind": "decision",
        "status": "decided",
        "set_aside": {"reason": "scope", "on": "2026-01-03"},
    }
    hit = _parse_search_hit(base | {"confirmation": confirmation, "kind_state": kind_state})
    assert (hit.confirmation, hit.kind_state) == (confirmation, kind_state)
    bare = _parse_search_hit(base)
    assert (bare.confirmation, bare.kind_state) == (None, None)
