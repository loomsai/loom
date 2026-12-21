"""A fail-open code-plane read warns once per process, then goes quiet. Where diagnostics
are not public the warning is dropped, so it keeps no key."""

from __future__ import annotations

import logging

import pytest

from server.core.diagnostics import public_log
from server.llm.customer import ModelCallsDisabled
from server.memory.app import code_grounding as mcg
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines


def test_warn_once_then_debug(caplog) -> None:
    mcg._WARNED.discard("pr-fact grounding failed")
    with caplog.at_level(logging.DEBUG, logger=mcg.logger.name):
        mcg._warn_once("pr-fact grounding failed: %s", RuntimeError("code 47"))
        mcg._warn_once("pr-fact grounding failed: %s", RuntimeError("code 47"))
    levels = [r.levelno for r in caplog.records if "pr-fact grounding failed" in r.getMessage()]
    assert levels[:1] == [logging.WARNING]
    assert levels[1:] == [logging.DEBUG]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_failure_where_diagnostics_are_not_public_keeps_no_key(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch, kind: NotPublic
) -> None:
    """A marked `memory.ask`'s code search, held under private work or later in a marked
    request, writes no warning and keeps no key: the next ordinary failure warns."""
    monkeypatch.setattr(mcg, "_WARNED", set())
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, mcg.logger)  # what caplog's filter would hide
    with caplog.at_level(logging.WARNING, logger=mcg.logger.name):
        with not_public(kind):
            mcg._warn_once("code-context search fallback failed: %s", ModelCallsDisabled("off"))
        assert lines == []
        mcg._warn_once("code-context search fallback failed: %s", RuntimeError("code 47"))
    assert [r.getMessage() for r in caplog.records] == [
        "code-context search fallback failed: code 47 (further occurrences logged at debug)"
    ]
