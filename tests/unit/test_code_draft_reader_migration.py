"""`CODE_DRAFT_READER_MIGRATION` is the first migration merged after the build that reads a
code draft of a new address as open: the highest migration on origin/main at that merge,
plus one. A replica whose build holds a migration of that number or above reads such a
draft as open, so the code-draft gate counts no replica that would read it as outdated.

This test fails when the constant runs ahead of the migrations the build holds (no file is
numbered one below it), which would leave the gate waiting on a number nothing reaches in
order. That no file holds the number itself is checked right before the merge."""

from __future__ import annotations

import re

from server.core.paths import MIGRATIONS_DIR
from server.knowledge.app.code_drafts import CODE_DRAFT_READER_MIGRATION


def test_the_reader_migration_follows_a_merged_file() -> None:
    numbers = {
        int(m.group(1))
        for path in MIGRATIONS_DIR.glob("*.sql")
        if (m := re.fullmatch(r"(\d{3})_.+\.sql", path.name))
    }
    assert CODE_DRAFT_READER_MIGRATION - 1 in numbers
