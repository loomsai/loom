"""`instruction_lines.host_loads` passes every case of the fixture the plugins' copy also
passes, so the server and the plugins agree on which files a host loads by itself."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from server.memory.domain.instruction_lines import HOST_LOADED, host_loads, loaded_path

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "host_loaded_paths.json"
_CASES = json.loads(_FIXTURE.read_text(encoding="utf-8"))["cases"]


def test_the_fixture_names_every_client() -> None:
    """Fails when a client is added to HOST_LOADED and the fixture says nothing of it."""
    for case in _CASES:
        assert set(case) == {"path", *HOST_LOADED}


@pytest.mark.parametrize("case", _CASES, ids=[c["path"] or "<empty>" for c in _CASES])
def test_host_loads_matches_the_fixture(case: dict[str, object]) -> None:
    """Fails when a client loads a path the fixture says it does not, or the reverse, or
    an unknown client does not load what either client loads."""
    path = str(case["path"])
    for client in HOST_LOADED:
        assert host_loads(client, path) is case[client], client
    either = any(case[client] for client in HOST_LOADED)
    assert host_loads("", path) is either
    assert host_loads("other", path) is either
    assert loaded_path(path) is either
