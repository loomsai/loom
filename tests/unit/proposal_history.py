"""A stand-in for the history read of the proposals listing and of the owner policy, for
the tests of what the two do with a key's graded counts and not of which runs count."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.app import proposals


def no_text_history(monkeypatch: pytest.MonkeyPatch) -> None:
    """No key held other text before: `proposals.text_floors` answers no floor and reads
    nothing, so every graded run of a key counts."""

    async def _no_floors(*_a: Any, **_k: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(proposals, "text_floors", _no_floors)
