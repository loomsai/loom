"""The vector leg's arm: with no request-named model and no deployment twin
default, the served embedder reads its own rows with no shortlist. A default that is not
usable is the served embedder too, and says so once per process."""

from __future__ import annotations

import logging
from unittest.mock import patch

import pytest

from server.code.app.search import vector
from server.code.app.search.vector import _resolve_vector_arm
from server.core.diagnostics import public_log
from server.settings import settings
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines


class _Base:
    model_name, dim = "text-embedding-3-large", 4

    async def embed(self, text):
        return [1.0, 0.0, 0.0, 0.0]


def test_no_model_and_no_twin_default_is_the_served_embedder() -> None:
    base = _Base()
    with patch.multiple(
        settings,
        code_search_vector_model_default="",
        code_search_vector_shortlist=500,
    ):
        vec, n, label = _resolve_vector_arm("", None, base, None)
    assert vec is base and n == 0 and label == ""


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_an_unusable_default_met_where_diagnostics_are_not_public_spends_no_warning(
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: NotPublic,
) -> None:
    """A search under private work, or later in a marked request, writes no line and keeps
    no key: the next ordinary search warns."""
    monkeypatch.setattr(vector, "_DEFAULT_VECTOR_MODEL_WARNED", set())
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, vector.logger)  # what caplog's filter would hide
    base = _Base()
    with (
        patch.multiple(
            settings,
            code_search_vector_model_default="static:not-listed",
            code_search_vector_models="",
            code_search_vector_shortlist=500,
        ),
        caplog.at_level(logging.WARNING, logger=vector.logger.name),
    ):
        with not_public(kind):
            assert _resolve_vector_arm("", None, base, None) == (base, 0, "")
        assert lines == []
        assert _resolve_vector_arm("", None, base, None) == (base, 0, "")
        assert _resolve_vector_arm("", None, base, None) == (base, 0, "")
    assert [r.getMessage() for r in caplog.records] == [
        "code.search: LOOM_CODE_SEARCH_VECTOR_MODEL_DEFAULT='static:not-listed' is not usable "
        "(not allow-listed or not the served model's prefix); vector leg falls back to the "
        "full scan"
    ]
