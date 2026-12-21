"""The two scopes in which diagnostics are not public, for unit tests.

    @pytest.mark.parametrize("kind", NOT_PUBLIC)
    def test_x(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
        lines = unfiltered_lines(monkeypatch, module.log)
        with not_public(kind):
            ...
        assert lines == []

`public_diagnostics()` is false under private work (`private_work`) and while the HTTP
owner of a request a mirror leg marked is bound, outside private work. `not_public` runs
its block in either: for the second, the mark is set under one request bag and the block
runs under a later bag of the same owner, as a request's next leg would.

`unfiltered_lines` reads what a logger wrote there. `caplog` cannot: private work puts the
`public_log` filter on the root's handlers, pytest's capture included, so a line written
where diagnostics are not public never reaches `caplog.records`.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Literal

import pytest

from server.core import request_work
from server.core.diagnostics import private_work

type NotPublic = Literal["private_work", "mirror_marked_owner"]
NOT_PUBLIC: tuple[NotPublic, ...] = ("private_work", "mirror_marked_owner")


@contextmanager
def not_public(kind: NotPublic) -> Iterator[None]:
    """Run the block under private work (`private_work`) or under a mirror-marked HTTP
    owner outside it (`mirror_marked_owner`)."""
    if kind == "private_work":
        with private_work():
            yield
        return
    with request_work.http_owner({"type": "http"}):
        with request_work.bind(request_work.RequestWork()):
            marked = request_work.mark_mirrored()
            assert marked
        with request_work.bind(request_work.RequestWork()):
            yield


class _Lines(logging.Handler):
    def __init__(self, lines: list[str]) -> None:
        super().__init__(logging.WARNING)
        self.lines = lines

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())


def unfiltered_lines(monkeypatch: pytest.MonkeyPatch, logger: logging.Logger) -> list[str]:
    """The messages of the WARNING and worse records `logger` writes from here on, kept by
    a handler on `logger` itself, which carries no `public_log` filter."""
    lines: list[str] = []
    monkeypatch.setattr(logger, "handlers", [*logger.handlers, _Lines(lines)])
    return lines
