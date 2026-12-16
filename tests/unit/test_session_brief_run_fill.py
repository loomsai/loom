"""`session.brief_save` with a `run_id` fills the run's change summary.

The fill adds the done items and dead ends the save added to the brief: a brief keyed by
project and branch holds the work of every session on that line, so the items it held
before the save are not the run's. It writes into a run that has no summary or one that
earlier saves wrote, never over one `run.complete` sent.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Sequence
from typing import Any

import pytest

from server.memory.api.models_session_brief import SessionBriefSaveInput
from server.memory.app import session_brief as h
from server.memory.domain import session_brief as sb
from server.tasks.domain.run_summary import brief_summary
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_run_ledger import _run_row
from tests.unit.test_session_brief import (  # noqa: F401 — fixture reuse
    IDENT,
    _MemCH,
    held_brief_claim,
)

# The fill masks its items against the namespace blacklist: no pattern matches here.
pytestmark = pytest.mark.usefixtures("no_blacklisted_values", "held_brief_claim")


def _sections(done: Sequence[str], dead_ends: Sequence[str] = ()) -> sb.BriefSections:
    return sb.BriefSections(
        done=[sb.BriefDone(what=d) for d in done],
        dead_ends=[sb.BriefDeadEnd(tried=t, why_not="no") for t in dead_ends],
    )


@pytest.fixture
def stores(monkeypatch: pytest.MonkeyPatch) -> tuple[_MemCH, RecordingCH]:
    """The brief store, and a run ledger whose run `r1` in the brief's namespace has no
    summary yet."""
    from server.knowledge.store import conversations as conversation_repo

    briefs = _MemCH()
    briefs.recording = True

    async def recording(org: str, namespace: str, ch_: Any = None) -> bool:
        return bool(briefs.recording)

    monkeypatch.setattr(h, "get_client", lambda: briefs)
    monkeypatch.setattr(conversation_repo, "namespace_logging_enabled", recording)
    runs = RecordingCH(strict=False).on(
        "FROM loom.agent_runs FINAL", [_run_row(namespace="ns", version=5)]
    )
    runs.install(monkeypatch, "server.tasks.app.run")
    return briefs, runs


def _save(**kw: Any) -> Any:
    body = {**IDENT, "brief_key": "auto/app/main", "trigger": "model", **kw}
    return asyncio.run(h.handle_session_brief_save(SessionBriefSaveInput(**body)))


def _summaries(runs: RecordingCH) -> list[dict[str, Any]]:
    return [json.loads(r["summary"]) for r in runs.inserted("agent_runs")]


def test_a_save_under_a_run_fills_its_summary_from_what_the_save_added(stores) -> None:
    briefs, runs = stores
    # An earlier session on the same line of work, under no run.
    _save(sections=_sections(["migrated the schema"], ["a trigger"]))
    assert runs.inserted("agent_runs") == []

    out = _save(
        run_id="r1", sections=_sections(["backfilled 2026-08", "switched reads"], ["views"])
    )
    assert out.changed
    assert _summaries(runs) == [
        {"done": "backfilled 2026-08; switched reads", "dropped": ["views"], "from_brief": True}
    ]
    written = runs.inserted("agent_runs")[0]
    assert (written["namespace"], written["run_id"], written["version"]) == ("ns", "r1", 6)


def _ledger(monkeypatch: pytest.MonkeyPatch, summary: str) -> RecordingCH:
    """A run ledger whose run `r1` in the brief's namespace holds `summary`."""
    runs = RecordingCH(strict=False).on(
        "FROM loom.agent_runs FINAL", [_run_row(namespace="ns", summary=summary, version=5)]
    )
    return runs.install(monkeypatch, "server.tasks.app.run")


def test_a_later_save_adds_to_the_summary_earlier_saves_wrote(
    stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session that compacts saves once a window: each save's items join the summary."""
    _save(sections=_sections(["migrated the schema"], ["a trigger"]))
    runs = _ledger(
        monkeypatch, '{"done":"migrated the schema","dropped":["a trigger"],"from_brief":true}'
    )
    assert _save(run_id="r1", sections=_sections(["switched reads"], ["views"])).changed
    assert _summaries(runs) == [
        {
            "done": "migrated the schema; switched reads",
            "dropped": ["a trigger", "views"],
            "from_brief": True,
        }
    ]


def test_a_summary_the_close_sent_is_left_alone(stores, monkeypatch: pytest.MonkeyPatch) -> None:
    runs = _ledger(monkeypatch, '{"done":"x","dropped":[]}')
    assert _save(run_id="r1", sections=_sections(["more work"])).changed
    assert runs.inserted("agent_runs") == []


def test_a_save_that_adds_nothing_or_names_no_run_writes_no_summary(stores) -> None:
    _, runs = stores
    _save(sections=_sections(["done once"]))
    _save(run_id="r1", sections=_sections(["done once"]))  # already in the brief
    _save(run_id="-", sections=_sections(["named no run"]))
    assert runs.inserted("agent_runs") == []
    assert runs.statements("agent_runs") == []


def test_with_recording_off_an_automatic_save_stores_and_fills_nothing(stores) -> None:
    briefs, runs = stores
    briefs.recording = False
    events = [sb.BriefEvent(kind="user", text="ship it")]
    out = _save(run_id="r1", trigger="session_end", events=events, use_llm=False)
    assert out.reason == "recording_off" and briefs.rows == []
    assert runs.calls == []


def test_a_failed_fill_never_fails_the_save(stores, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.observability import degradations
    from server.tasks.app import run

    async def failing(*_: Any) -> bool:
        raise RuntimeError("ledger unreachable")

    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(run, "fill_summary_from_brief", failing)
    monkeypatch.setattr(degradations, "partial", lambda p, e, r="": noted.append((p, e)))
    briefs, _ = stores
    assert _save(run_id="r1", sections=_sections(["work"])).changed and len(briefs.rows) == 1
    assert noted == [("session.brief_save", "run_summary_failed")]


def test_the_summary_is_cut_to_its_bounds() -> None:
    summary = json.loads(
        brief_summary("", ["a" * 500, "", "b" * 500], [f"{i}" * 300 for i in range(7)])
    )
    assert summary["done"] == "a" * 500 + "; " + "b" * 298
    assert summary["dropped"] == [f"{i}" * 200 for i in range(5)]


def test_a_full_summary_takes_no_more_and_a_close_or_garbled_one_none() -> None:
    full = brief_summary("", ["a" * 800], [f"{i}" for i in range(5)])
    # Past the bounds a save changes nothing, so nothing is written.
    assert brief_summary(full, ["more"], ["6"]) == ""
    # A dropped item the summary holds is not listed twice.
    once = brief_summary("", ["a"], ["views"])
    assert json.loads(brief_summary(once, ["b"], ["views", "cache"]))["dropped"] == [
        "views",
        "cache",
    ]
    for stored in ('{"done":"from the close","dropped":[]}', "{not json", '["a"]'):
        assert brief_summary(stored, ["a"], ["b"]) == "", stored


def test_the_items_a_revision_added_are_read_by_the_merge_key() -> None:
    old = [sb.BriefDone(what="Migrated the schema.")]
    cur = [sb.BriefDone(what="migrated the schema"), sb.BriefDone(what="switched reads")]
    assert [d.what for d in sb.added_history(old, cur, "what")] == ["switched reads"]
