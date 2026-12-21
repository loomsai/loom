"""Private calls leave mentor advice and its deferred profile work untouched."""

from __future__ import annotations

import contextvars
from contextlib import contextmanager
from types import SimpleNamespace

import pytest

from server.core import diagnostics, request_work
from server.insights.app import mentor
from server.settings import settings
from tests.unit.mentor_seed import seed_profile


@pytest.fixture
def world(monkeypatch):
    inspected, warmed, evaluated = [], [], []

    class Result:
        def model_dump(self):
            inspected.append("result")
            return {"content": "PRIVATE-CONTENT"}

    def rule(op, arguments, result, facts, state):
        evaluated.append((op, arguments, result))
        return "test-advice", "Use the ordinary advice"

    monkeypatch.setattr(settings, "mentor_ttl_seconds", 3600)
    monkeypatch.setattr(settings, "mentor_max_hints_per_session", 10)
    mentor._cache.clear()
    mentor._reads.clear()
    mentor._sessions.clear()
    monkeypatch.setattr(mentor, "CALL_RULES", (rule,))
    monkeypatch.setattr(mentor, "warm_profile", lambda *identity, **_k: warmed.append(identity))

    def call():
        return mentor.call_hint(
            "knowledge.get",
            {"document_id": "PRIVATE-ID"},
            Result(),
            session_key="session-a",
            org="org-a",
            namespace="team-a",
            agent="reader",
        )

    return SimpleNamespace(call=call, inspected=inspected, warmed=warmed, evaluated=evaluated)


def cache_state():
    """How many profiles are cached, and the reader's profile and shown codes."""
    key = ("org-a", "team-a", "reader", mentor.WINDOW_SECONDS_DEFAULT, None, "")
    kept = mentor._cache.get(key)
    return len(mentor._cache), kept and (kept.profile, set(kept.shown))


@contextmanager
def privacy(kind):
    if kind == "private":
        with diagnostics.private_work():
            yield
    elif kind == "http_owner":
        with request_work.http_owner({"type": "http"}):
            request_work.begin()
            assert request_work.mark_mirrored()
            request_work.begin()
            assert not request_work.mirror_marked() and request_work.http_mirror_marked()
            yield
    else:
        yield


@pytest.mark.parametrize("kind", ["ordinary", "private", "http_owner"])
@pytest.mark.parametrize("cached", [False, True])
def test_mentor_never_inspects_or_warms_private_request_advice(world, kind, cached):
    if cached:
        profile = SimpleNamespace(facts={}, hints=(), hint=lambda code: None)
        seed_profile(("org-a", "team-a", "reader"), 1000.0, profile)
    original_cache = cache_state()

    def exercise():
        with privacy(kind):
            result = world.call()
        if kind == "ordinary":
            assert result == ("test-advice", "Use the ordinary advice")
            assert world.inspected == ["result"] and len(world.evaluated) == 1
            assert world.warmed == ([] if cached else [("org-a", "team-a", "reader")])
            session = mentor._sessions.get(("org-a", "team-a", "", "-", "session-a"))
            assert session is not None
            assert session["shown"] == {"test-advice"} and session["count"] == 1
        else:
            assert result is None
            assert world.inspected == world.evaluated == world.warmed == []
            assert len(mentor._sessions) == 0
        assert cache_state() == original_cache

    contextvars.copy_context().run(exercise)


def test_unavailable_privacy_decision_drops_advice_before_any_state_change(monkeypatch, world):
    def unavailable():
        raise RuntimeError("private classification unavailable")

    monkeypatch.setattr(request_work, "http_mirror_marked", unavailable)
    assert world.call() is None
    assert world.inspected == world.evaluated == world.warmed == []
    assert len(mentor._cache) == len(mentor._sessions) == 0
