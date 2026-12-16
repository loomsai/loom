"""memory.import_curated reports a section a required regression suite refused and
writes the sections after it."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import ChecksRequiredError
from server.memory.api.models_bulk import MemoryImportCuratedInput
from server.memory.app import curation
from server.memory.domain.suite_gate import Held

_DOC = """## Coffee preference

Black, no sugar.

## Deploy window

Any weekday before noon.

## Backup discipline

Nightly, to another region.
"""


async def test_a_held_section_is_reported_and_the_next_section_is_written(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the refusal of one section ends the import after the sections before
    it were written, or when the row does not say which suite holds it and under which
    hash to record results."""
    written: list[str] = []

    async def _set(input: Any) -> Any:
        if input.memory_key.startswith("deploy"):
            identity = (input.org, input.namespace, "-", "-", "-", input.memory_key)
            held = Held(
                input.memory_key, "deploys", 3, "missing", 0, 0, 0, "c" * 64, False, identity
            )
            raise ChecksRequiredError([held]).mark_value_carried()
        written.append(input.memory_key)
        return SimpleNamespace(duplicate_of="")

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", _set)
    out = await curation.handle_memory_import_curated(
        MemoryImportCuratedInput(org="o", namespace="n", content=_DOC)
    )

    assert [(r.section_heading, r.verdict) for r in out.rows] == [
        ("Coffee preference", "written"),
        ("Deploy window", "rejected_checks_required"),
        ("Backup discipline", "written"),
    ]
    assert (out.written, out.rejected, out.skipped, out.merged) == (2, 1, 0, 0)
    held = out.rows[1]
    assert held.bytes_written == 0 and held.memory_key not in written
    assert f"'{held.memory_key}' is held by required regression suite 'deploys'" in (
        held.rejection_reason
    )
    assert "content hash " + "c" * 64 in held.rejection_reason
    assert len(written) == 2
