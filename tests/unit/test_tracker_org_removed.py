"""No tracker setting names an org; each tracker namespace names its own. The removed
setting's environment variable or settings file key is logged as unknown and does not stop
boot, and only the upgrade notes mention it."""

from __future__ import annotations

import logging
import re
from pathlib import Path

from server.settings import Settings, unknown_env_keys
from server.settings._file import read_settings_file
from tests.unit.tracked_files import ROOT, tracked

# Spelled in two parts so this file is not a hit of its own search
_FIELD = "tracker" + "_org"
_ENV = "LOOM_" + _FIELD.upper()
# Where the removed name is still said: the steps that remove it
_SAYS_TO_REMOVE = {"docs/operations/upgrades.md", "docs/architecture/rolling-upgrades.md"}


def test_settings_have_no_tracker_org() -> None:
    assert _FIELD not in Settings.model_fields


def test_the_old_variable_is_logged_as_unknown_and_ignored(monkeypatch) -> None:
    monkeypatch.setenv(_ENV, "acme")
    assert _ENV in unknown_env_keys(Settings.model_fields, None)
    assert not hasattr(Settings(_env_file=None), _FIELD)


def test_the_old_file_key_is_logged_and_ignored(tmp_path: Path, caplog) -> None:
    path = tmp_path / "settings.yaml"
    path.write_text(f"version: 1\nsettings:\n  {_FIELD}: acme\n  code_org: acme\n")
    with caplog.at_level(logging.WARNING):
        values = read_settings_file(str(path), set(Settings.model_fields))
    assert values == {"code_org": "acme"}
    assert f"no setting is named {_FIELD}; ignored" in caplog.text


def test_nothing_reads_or_documents_the_old_name() -> None:
    named = re.compile(rf"\b(?:{_FIELD}|{_ENV})\b".encode())
    hits = [
        path
        for path in tracked("server", "tests", "deploy", "docs", "sdk")
        if path not in _SAYS_TO_REMOVE
        and (ROOT / path).is_file()
        and named.search((ROOT / path).read_bytes())
    ]
    assert hits == [], f"{_FIELD} or {_ENV} is still named in {hits}"
