"""Writer principal + source class are decided by the server."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.auth.context import set_current_auth
from server.core.errors import ValidationError
from server.memory.app.provenance import writer_actor
from server.memory.domain import provenance as prov
from server.memory.domain.delete_marks import amend_trace, move_trace, set_aside_trace


def test_writer_actor_kind_comes_from_the_token() -> None:
    set_current_auth(SimpleNamespace(org="o", subject="alice", is_service_account=False))
    assert writer_actor() == "human:alice"
    set_current_auth(SimpleNamespace(org="o", subject="ci-bot", is_service_account=True))
    assert writer_actor() == "process:ci-bot"
    set_current_auth(None)
    assert writer_actor() == ""
    assert writer_actor(fallback="process:consolidation") == "process:consolidation"


_SECRET = "s3" * 16


def _memory_row(**kw: Any) -> Any:
    from datetime import datetime

    from server.memory.store.rows import MemoryRow

    fields: dict[str, Any] = {
        "memory_id": "m1",
        "org": "o",
        "namespace": "n",
        "agent": "agent",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "fact",
        "memory_type": "semantic",
        "value": "old",
        "confidence": 1.0,
        "version": 1,
        "pinned": False,
        "created_at": datetime(2026, 1, 1),
        "expires_at": None,
        "content_sha256": "a" * 64,
    }
    return MemoryRow(**(fields | kw))


def test_capture_origin_is_signed_and_a_first_write_ignores_the_body_value() -> None:
    from datetime import UTC, datetime

    from server.auth.jwt import TokenError, mint_token, verify_token
    from server.memory.app.provenance import capture_origin
    from server.memory.store.rows import build_first_version_row

    token = mint_token(
        "sa:claude", "o", ["n"], ["writer"], capture_origin="claude-code", secret=_SECRET
    )
    auth = verify_token(token, secret=_SECRET)
    assert auth.capture_origin == "claude-code"
    with pytest.raises(TokenError):
        mint_token("sa:claude", "o", ["n"], ["writer"], capture_origin="fake", secret=_SECRET)
    with pytest.raises(TokenError, match="service-account"):
        mint_token(
            "alice",
            "o",
            ["n"],
            ["writer"],
            is_service_account=False,
            capture_origin="claude-code",
            secret=_SECRET,
        )
    set_current_auth(auth)
    try:
        row = build_first_version_row(
            {
                "memory_key": "fact",
                "value": "{}",
                "content_sha256": "a" * 64,
                "capture_origin": "codex",
                "capture_sha256": "b" * 64,
            },
            now=datetime(2026, 1, 1, tzinfo=UTC),
            capture_origin=capture_origin(),
        )
    finally:
        set_current_auth(None)
    assert (row["capture_origin"], row["capture_sha256"]) == ("claude-code", "a" * 64)


@pytest.mark.parametrize("change", ["unknown-origin", "user-token", "list", "object"])
def test_a_capture_origin_claim_outside_a_captured_credential_refuses_the_token(
    change: str,
) -> None:
    import jwt

    from server.auth.jwt import TokenError, mint_token, verify_token

    token = mint_token("sa:codex", "o", ["n"], ["writer"], capture_origin="codex", secret=_SECRET)
    claims = jwt.decode(token, options={"verify_signature": False})
    if change == "unknown-origin":
        claims["capture_origin"] = "cursor"
    elif change == "list":
        claims["capture_origin"] = ["codex"]
    elif change == "object":
        claims["capture_origin"] = {"codex": True}
    else:
        claims["sa"] = False
    with pytest.raises(TokenError, match="capture_origin"):
        verify_token(jwt.encode(claims, _SECRET, algorithm="HS256"), secret=_SECRET)


def test_a_stored_origin_holds_only_for_the_value_it_was_stamped_on() -> None:
    from server.memory.store.rows import _bound_capture, build_memory_version_row

    stamped = {"capture_origin": "codex", "capture_sha256": "a" * 64}
    assert _bound_capture(stamped | {"content_sha256": "a" * 64})["capture_origin"] == "codex"
    # The FixedString(64) column as the client reads it back.
    assert _bound_capture(stamped | {"content_sha256": b"a" * 64})["capture_origin"] == "codex"
    # A build that does not know the columns carries both over its own revision.
    assert _bound_capture(stamped | {"content_sha256": "b" * 64}) == {
        "capture_origin": "",
        "capture_sha256": "",
    }
    assert _bound_capture({"capture_origin": "codex", "content_sha256": ""})["capture_origin"] == ""
    carried = build_memory_version_row(_memory_row(**stamped), version=2)
    assert (carried["capture_origin"], carried["capture_sha256"]) == ("codex", "a" * 64)


def test_content_changes_take_the_verified_writer_origin_and_copies_keep_the_old_one() -> None:
    from server.auth.jwt import mint_token, verify_token
    from server.memory.app.provenance import revision_capture_origin
    from server.memory.store.rows import build_revision_row

    token = mint_token(
        "sa:claude", "o", ["n"], ["writer"], capture_origin="claude-code", secret=_SECRET
    )
    row = _memory_row(capture_origin="codex", capture_sha256="a" * 64)
    set_current_auth(verify_token(token, secret=_SECRET))
    try:
        assert revision_capture_origin("a" * 64, "a" * 64) is None
        origin = revision_capture_origin("a" * 64, "b" * 64)
    finally:
        set_current_auth(None)
    assert origin == "claude-code"
    same = build_revision_row(row, {"value": '"old"', "content_sha256": "a" * 64})
    assert (same["capture_origin"], same["capture_sha256"]) == ("codex", "a" * 64)
    replacement = {"value": '"new"', "content_sha256": "b" * 64, "capture_origin": "codex"}
    revised = build_revision_row(row, replacement, capture_origin=origin)
    assert (revised["capture_origin"], revised["capture_sha256"]) == ("claude-code", "b" * 64)
    by_caller = build_revision_row(row, replacement, capture_origin="")
    assert (by_caller["capture_origin"], by_caller["capture_sha256"]) == ("", "")


@pytest.mark.parametrize(
    ("winner_origin", "retired_origin", "winner_user", "threshold", "expected"),
    [
        ("claude-code", "codex", "u1", 0.70, True),
        ("", "codex", "u1", 0.70, False),
        ("claude-code", "", "u1", 0.70, False),
        ("claude-code", "codex", "u1", 0.90, False),
        ("claude-code", "codex", "u2", 0.70, False),
    ],
)
def test_captured_settlement_requires_owner_policy_trusted_same_subject_update(
    winner_origin: str,
    retired_origin: str,
    winner_user: str,
    threshold: float,
    expected: bool,
) -> None:
    from server.memory.domain.conflict_resolution import captured_update_eligible

    assert (
        captured_update_eligible(
            policy="resolver_update",
            verdict="update",
            confidence=0.80,
            threshold=threshold,
            same_entity=True,
            same_attribute=True,
            winner_origin=winner_origin,
            retired_origin=retired_origin,
            winner_agent="agent",
            retired_agent="agent",
            winner_user_id=winner_user,
            retired_user_id="u1",
            cross_session=False,
        )
        is expected
    )
    assert not captured_update_eligible(
        policy="resolver_update",
        verdict="contradiction",
        confidence=0.99,
        threshold=0.50,
        same_entity=True,
        same_attribute=True,
        winner_origin="claude-code",
        retired_origin="codex",
        winner_agent="agent",
        retired_agent="agent",
        winner_user_id="u1",
        retired_user_id="u1",
        cross_session=False,
    )


def test_trace_conventions_imply_a_class() -> None:
    assert prov.class_from_trace("pipeline:set_from_messages|prompt=x") == "extracted"
    assert prov.class_from_trace("conversation:abc") == "extracted"
    assert prov.class_from_trace("observe.record") == "observed"
    assert prov.class_from_trace("consolidate.dense") == "derived"
    assert prov.class_from_trace("okf:root/path.md") == "imported"
    assert prov.class_from_trace("memory:team-a/deploy-window") == "imported"
    # An app's address is no memory source, and keeps the class of its op.
    for app in ("memory://x/y", "memory:/x", "memory:"):
        assert prov.class_from_trace(app) == ""
        assert prov.classify_trace(app).kind != "memory"
    assert prov.classify_trace("memory://x/y").kind == "app"
    assert prov.class_from_trace("clickgap://finding/detected") == ""
    assert prov.class_from_trace("") == ""


def test_a_set_aside_or_moved_trace_implies_its_writers_class() -> None:
    """memory.move writes a set-aside decision's destination with memory.set_aside's prefix
    and maybe a move marker; the class is the one the writer's trace implies."""
    moved = move_trace("conversation:t1", "11111111-1111-1111-1111-111111111111", "old")
    assert prov.class_from_trace(set_aside_trace("conversation:t1")) == "extracted"
    assert prov.class_from_trace(set_aside_trace(moved)) == "extracted"
    assert prov.class_from_trace(set_aside_trace("observe.record")) == "observed"
    assert prov.class_from_trace(amend_trace("observe.record")) == "observed"
    assert prov.class_from_trace(set_aside_trace("clickgap://finding")) == ""


def test_server_default_applies_when_trace_says_nothing() -> None:
    assert prov.source_class_for(default="asserted", source_trace="app://x") == "asserted"
    assert (
        prov.source_class_for(default="asserted", source_trace="pipeline:set_from_messages")
        == "extracted"
    )


def test_caller_may_only_downgrade() -> None:
    assert prov.source_class_for(default="asserted", requested="external") == "external"
    assert prov.source_class_for(default="asserted", requested="imported") == "imported"
    # A declared downgrade beats the trace convention too.
    assert (
        prov.source_class_for(
            default="asserted", requested="external", source_trace="pipeline:set_from_messages"
        )
        == "external"
    )
    with pytest.raises(ValidationError):
        prov.source_class_for(default="extracted", requested="asserted")
    # `derived` is a downgrade too (an OKF bundle re-importing
    # loom's own inferences keeps them marked as inferences).
    assert prov.source_class_for(default="asserted", requested="derived") == "derived"
    with pytest.raises(ValidationError):
        prov.source_class_for(default="asserted", requested="observed")
    with pytest.raises(ValidationError):
        prov.source_class_for(default="asserted", requested="verified")


def test_every_class_is_known_and_downgrades_are_a_subset() -> None:
    assert prov.CALLER_DECLARABLE < prov.SOURCE_CLASSES
    assert {
        "asserted",
        "extracted",
        "observed",
        "derived",
        "imported",
        "external",
    } == prov.SOURCE_CLASSES


_CANDIDATE = "0b7e4a52-6a39-4d0c-9c1e-3f1f5a8d2e11"


@pytest.mark.parametrize(
    ("trace", "kind", "refs"),
    [
        ("", "manual", ()),
        ("conversation:t-1", "conversation", ("t-1",)),
        (f"learning:{_CANDIDATE}", "learning", (_CANDIDATE,)),
        ("run:r-9", "run", ("r-9",)),
        # Both sessions, in the trace's order.
        ("contrast:s-bad<s-good", "contrast", ("s-bad", "s-good")),
        # The address ends at the first `#`.
        ("curated_doc://team/runbook.md#Deploys#Rollback", "document", ("team/runbook.md",)),
        ("extract:batch-4", "extracted", ()),
        ("pipeline:set_from_messages|prompt=v2", "extracted", ()),
        ("observe.record", "observed", ()),
        ("observe.extract:hint", "observed", ()),
        ("consolidate.dense", "consolidated", ()),
        ("memory.consolidate", "consolidated", ()),
        ("profile.fold:preferences", "consolidated", ()),
        ("myapp://finding/detected", "app", ()),
        # The namespace ends at the first `/`; the key keeps the rest.
        ("memory:team-a/deploy/window", "memory", ("team-a/deploy/window",)),
        ("memory:team-a/https://x", "memory", ("team-a/https://x",)),
        ("  conversation:t-1  ", "conversation", ("t-1",)),
    ],
)
def test_each_trace_convention_maps_to_its_kind_and_refs(
    trace: str, kind: str, refs: tuple[str, ...]
) -> None:
    """Fails when a trace convention reads another kind, loses a reference, or serves
    the references in another order than the trace names them."""
    assert prov.classify_trace(trace) == prov.TraceSource(kind, refs)


@pytest.mark.parametrize("trace", ["decision", "okf:root/path.md", "copy_rule:r1@3", "amend:x"])
def test_an_unknown_trace_is_other_with_state_none(trace: str) -> None:
    """Fails when a trace of no convention is given a kind Loom could look up, or a
    state that says it could not be read."""
    source = prov.classify_trace(trace)
    assert source == prov.TraceSource("other", ())
    assert prov.settled_state(source) == "none"


def test_no_trace_is_not_recorded() -> None:
    """Fails when a row with no trace reads as one whose source cannot be read."""
    for trace in ("", "   "):
        source = prov.classify_trace(trace)
        assert source.kind == "manual"
        assert prov.settled_state(source) == "not_recorded"
    # A trace with a reference is settled by a read, not by its text.
    assert prov.settled_state(prov.classify_trace("run:r-9")) is None


@pytest.mark.parametrize(
    ("trace", "kind"),
    [
        ("conversation:", "conversation"),
        ("conversation:   ", "conversation"),
        ("learning:", "learning"),
        # A candidate id is a UUID.
        ("learning:not-a-uuid", "learning"),
        ("run:", "run"),
        ("contrast:s-bad", "contrast"),
        ("contrast:s-bad<", "contrast"),
        ("contrast:<s-good", "contrast"),
        # The session `-` is the row of no session.
        ("contrast:-<s-good", "contrast"),
        # The address a curated import stores when its caller named none.
        (f"curated_doc://{prov.CURATED_DOC_UNNAMED}#Deploys", "document"),
        ("curated_doc://#Deploys", "document"),
        ("conversation:" + "t" * 513, "conversation"),
        ("contrast:s-bad<" + "s" * 513, "contrast"),
        ("memory:team-a", "memory"),
        ("memory:team-a/", "memory"),
        ("memory:team-a/" + "k" * 512, "memory"),
    ],
)
def test_a_trace_that_names_nothing_has_no_reference(trace: str, kind: str) -> None:
    """Fails when an empty id, a contrast with one session, the placeholder address or
    a reference over 512 characters is served as a reference, or reads `unavailable`
    in place of `none`."""
    source = prov.classify_trace(trace)
    assert source == prov.TraceSource(kind, ())
    assert prov.settled_state(source) == "none"
    assert prov.classify_trace("conversation:" + "t" * 512).refs == ("t" * 512,)
