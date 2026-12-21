"""The dashboard's document-check codes are the server's: `DOCUMENT_CHECK_CODES` in
frontend/src/api/knowledge.ts lists `check_rules.CODES` in the same order, so Documents ›
Checks files every code the report runs and says a missing one is not checked."""

from __future__ import annotations

import re
from pathlib import Path

from server.knowledge.domain.check_rules import CODES

KNOWLEDGE_API = Path(__file__).resolve().parents[2] / "frontend/src/api/knowledge.ts"


def test_the_dashboard_lists_the_servers_codes_in_order() -> None:
    m = re.search(
        r"export const DOCUMENT_CHECK_CODES = \[(.*?)\] as const;", KNOWLEDGE_API.read_text(), re.S
    )
    assert m, "DOCUMENT_CHECK_CODES not found in frontend/src/api/knowledge.ts"
    assert tuple(re.findall(r'"(\w+)"', m.group(1))) == CODES
