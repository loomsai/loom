"""With LOOM_CH_LOG_COMMENT_SEQ_SITE a sequentially consistent read's `log_comment` ends
with `seq@<module.function>`: the code that entered the innermost scope, or that asked
for the setting in its own statement. Off by default, no statement carries it."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import ExitStack

import pytest

from server.core import ch
from server.core.ch import query_tag_var, statement_settings
from server.settings import Settings, settings

_READ = "SELECT 1 FROM loom.documents WHERE org = 'o'"
_HERE = "tests.unit.test_ch_sequential_site"


@pytest.fixture
def tagged(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "ch_log_comment_seq_site", True)
    token = query_tag_var.set("knowledge.get rid-1")
    yield
    query_tag_var.reset(token)


def _scoped_read() -> str:
    with ch.sequential_reads():
        return str(statement_settings(_READ)["log_comment"])


def _own_write_read() -> str:
    with ch.own_write_reads():
        return str(statement_settings(_READ)["log_comment"])


def _own_write_then_scoped() -> str:
    with ch.own_write_reads():
        return _scoped_read()


def _scoped_then_own_write() -> str:
    with ch.sequential_reads():
        return _own_write_read()


def _stacked_read() -> str:
    with ExitStack() as stack:
        stack.enter_context(ch.own_write_reads())
        return str(statement_settings(_READ)["log_comment"])


def test_a_read_in_a_scope_names_the_function_that_entered_it(tagged: None) -> None:
    assert _scoped_read() == f"knowledge.get rid-1 seq@{_HERE}._scoped_read"
    assert _own_write_read() == f"knowledge.get rid-1 seq@{_HERE}._own_write_read"
    assert _stacked_read() == f"knowledge.get rid-1 seq@{_HERE}._stacked_read"


def test_a_nested_scope_of_either_kind_names_its_own_site(tagged: None) -> None:
    # Fails when an inner scope's reads name the outer scope, or the outer scope's
    # later reads keep the inner site.
    assert _own_write_then_scoped() == f"knowledge.get rid-1 seq@{_HERE}._scoped_read"
    assert _scoped_then_own_write() == f"knowledge.get rid-1 seq@{_HERE}._own_write_read"
    with ch.sequential_reads():
        _own_write_read()
        after = statement_settings(_READ)["log_comment"]
    outer = "test_a_nested_scope_of_either_kind_names_its_own_site"
    assert after == f"knowledge.get rid-1 seq@{_HERE}.{outer}"


def test_a_statement_that_asks_for_the_setting_names_its_server_caller(tagged: None) -> None:
    scope: dict[str, object] = {"__name__": "server.memory.app.example", "ch": ch}
    exec(  # a caller in a server module, as the site is read from its frame
        "def read():\n"
        "    sql = 'SELECT 1 FROM loom.memory SETTINGS select_sequential_consistency = 1'\n"
        "    return ch.statement_settings(sql)['log_comment']\n",
        scope,
    )
    read = scope["read"]
    assert callable(read)
    assert read() == "knowledge.get rid-1 seq@memory.app.example.read"


def test_a_read_outside_any_scope_names_no_site(tagged: None) -> None:
    assert statement_settings(_READ)["log_comment"] == "knowledge.get rid-1"


def test_off_by_default_no_read_names_its_site(monkeypatch: pytest.MonkeyPatch) -> None:
    default = Settings.model_fields["ch_log_comment_seq_site"].default
    monkeypatch.setattr(settings, "ch_log_comment_seq_site", default)
    token = query_tag_var.set("knowledge.get rid-1")
    try:
        assert _scoped_read() == "knowledge.get rid-1"
    finally:
        query_tag_var.reset(token)
