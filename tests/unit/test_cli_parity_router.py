"""The server's `loom` hands `loom parity` to the SDK's command, and `loom migrate` stays the
server's schema migration: the family's name does not take the server's command."""

from __future__ import annotations

import loom.cli
import loom.cli_parity
import pytest

from server import cli
from server.cli import app
from server.cli.login import SDK_COMMANDS


def test_parity_reaches_the_sdk_command(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[list[str]] = []
    monkeypatch.setattr(app, "run_sdk_command", lambda argv: seen.append(argv) or 0)
    assert app.main(["parity", "run", "--help"]) == 0
    assert seen == [["parity", "run", "--help"]]


def test_migrate_still_runs_schema_migration(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def migrate(argv: list[str] | None = None, **kwargs: object) -> int:
        calls.append(list(argv or []))
        return 0

    monkeypatch.setattr("server.core.schema.migrate.main", migrate)
    monkeypatch.setattr(app, "run_sdk_command", lambda argv: pytest.fail(f"handed {argv}"))
    assert cli.main(["migrate", "--status"]) == 0
    assert calls == [["--status"]]


def test_the_family_is_in_both_command_lists() -> None:
    assert "parity" in SDK_COMMANDS and len(SDK_COMMANDS["parity"]) <= 200
    assert dict(loom.cli.FAMILIES)["parity"] is loom.cli_parity
