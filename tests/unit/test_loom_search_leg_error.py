"""A loom_search leg that failed says why in its section, code first, and the unified
search page says how each failed leg answers."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest

from server.core.errors import EmbedTimeoutError
from server.memory.app.loom_search.sections import failed, note_dropped
from server.observability import degradations

ROOT = Path(__file__).resolve().parents[2]
_STATEMENT = "Code: 60. DB::Exception: Table loom.memory does not exist. (UNKNOWN_TABLE) SELECT * FROM loom.memory"


def test_a_failed_leg_leads_with_a_loom_errors_code():
    assert failed("memory", EmbedTimeoutError("no answer")).value["error"] == (
        "EMBED_TIMEOUT: no answer"
    )
    assert failed("memory", EmbedTimeoutError()).value["error"] == "EMBED_TIMEOUT"


def test_a_store_error_names_its_kind_and_logs_the_text(caplog: pytest.LogCaptureFixture):
    degradations.begin()
    result = failed("knowledge", RuntimeError(_STATEMENT))
    assert result.value["error"] == "RuntimeError"
    assert not caplog.text and not degradations.current(), "noted only once reported"
    with caplog.at_level(logging.WARNING, logger="server.memory.app.loom_search.sections"):
        note_dropped([result])
    assert _STATEMENT in caplog.text
    assert "knowledge" in caplog.text
    assert degradations.current() == ["loom_search: knowledge_leg_dropped (RuntimeError)"]


def test_the_unified_search_page_says_how_a_failed_leg_answers():
    # Fails when the page does not name the `<leg>_leg_dropped` and `tracker_dropped`
    # entries a failed leg adds to `degraded`, or the `Degraded:` line that lists them.
    text = " ".join((ROOT / "docs/features/unified-search.md").read_text().split())
    assert "`loom_search: <leg>_leg_dropped`" in text
    assert "`loom_search: tracker_dropped`" in text
    assert "`Degraded:`" in text
