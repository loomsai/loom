"""The dashboard checks a Slack follow item's patterns, and splits a confirmation into
batches, with the server's own bounds: the copies in frontend/src/lib/knowledgeSources.ts
equal the add and update ops' wire contract in server/knowledge/domain/sources.py."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.domain import sources

LIB = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "knowledgeSources.ts"


def _const(text: str, name: str) -> str:
    found = re.search(rf"^export const {name} = (.+);$", text, re.MULTILINE)
    assert found, f"{LIB.name} exports no {name}"
    return found.group(1)


def test_the_dashboard_bounds_equal_the_server_s() -> None:
    text = LIB.read_text(encoding="utf-8")
    assert int(_const(text, "MAX_FOLLOW_GLOBS")) == sources.MAX_FOLLOW_GLOBS
    assert int(_const(text, "MAX_CONFIRM_CHANNELS")) == sources.MAX_CONFIRM_CHANNELS
    # The server matches a whole stripped, lower-cased pattern; the dashboard's regex is
    # anchored at both ends to match the same.
    assert _const(text, "FOLLOW_GLOB_RE") == f"/^{sources._GLOB_RE.pattern}$/"
    assert sources._GLOB_RE.pattern.endswith(f"{{1,{sources.MAX_GLOB_CHARS}}}")
