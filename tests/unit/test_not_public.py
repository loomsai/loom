"""`not_public` runs its block where diagnostics are not public, and leaves them public
after it; `unfiltered_lines` keeps the lines written there."""

from __future__ import annotations

import logging

import pytest

from server.core.diagnostics import codes_only, public_diagnostics, public_log
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_each_scope_is_not_public_and_ends_with_its_block(kind: NotPublic) -> None:
    assert public_diagnostics()
    with not_public(kind):
        assert not public_diagnostics()
        # Only private work sets the codes-only scope; a marked owner leaves it unset.
        assert codes_only() is (kind == "private_work")
    assert public_diagnostics() and not codes_only()


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_line_written_where_diagnostics_are_not_public_is_kept_where_caplog_drops_it(
    kind: NotPublic, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    log = logging.getLogger("tests.unit.not_public.sample")
    caplog.handler.addFilter(public_log)  # as private work and the server's config put it
    lines = unfiltered_lines(monkeypatch, log)
    with caplog.at_level(logging.WARNING, logger=log.name), not_public(kind):
        log.warning("written while not public")
        log.info("below the bound")
    assert lines == ["written while not public"]
    assert not [r for r in caplog.records if r.name == log.name]
