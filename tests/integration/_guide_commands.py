"""The `loom call` commands a documentation page prints, run as printed.

A page prints a command on a line of a code block, with or without the `$ ` prompt, or
in an inline code span. `printed_calls` reads them from the page, so a test never holds a
copy of a command, and `LoomCall.run` hands one to the command's entry point.
"""

from __future__ import annotations

import asyncio
import json
import re
import shlex
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]

_PRINTED = re.compile(r"(?:^[ \t]*(?:\$ )?|`)loom (call (\S+)[^`\n]*)", re.MULTILINE)
_PLACEHOLDER = re.compile(r"<([^<>]+)>")


def printed_calls(page: str, ops: frozenset[str] | None = None) -> list[list[str]]:
    """The arguments after `loom` of every `loom call <op> ...` the page prints, in page
    order, split as a shell splits them; a `#` comment after a command is dropped. `ops`
    keeps the calls of those ops alone."""
    text = (ROOT / page).read_text(encoding="utf-8")
    return [
        shlex.split(m.group(1), comments=True)
        for m in _PRINTED.finditer(text)
        if ops is None or m.group(2) in ops
    ]


def filled(argv: list[str], values: dict[str, str]) -> list[str]:
    """`argv` with each `<placeholder>` replaced by its value; one with no value fails."""

    def value(match: re.Match[str]) -> str:
        assert match.group(1) in values, f"no value for <{match.group(1)}> in {argv}"
        return values[match.group(1)]

    return [_PLACEHOLDER.sub(value, arg) for arg in argv]


class LoomCall:
    """The `loom` command with the server's address and a token in its environment, and
    no stored sign-in."""

    def __init__(
        self,
        url: str,
        token: str,
        monkeypatch: pytest.MonkeyPatch,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setenv("LOOM_BASE_URL", url)
        monkeypatch.setenv("LOOM_API_KEY", token)
        monkeypatch.delenv("LOOM_PROFILE", raising=False)
        monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
        monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp_path / "token")
        self._capsys = capsys

    async def run(self, argv: list[str]) -> Any:
        """The answer the command prints; a non-zero exit fails."""
        from loom import cli

        self._capsys.readouterr()
        # The command runs its own event loop.
        code = await asyncio.to_thread(cli.main, argv, "loom")
        printed = self._capsys.readouterr()
        assert code == 0, f"loom {' '.join(argv)}: exit {code}: {printed.err[:400]}"
        return json.loads(printed.out)
