"""code.draft_doc's fleet gate is the later of the two readers its drafts need: every
replica reads a code draft of a new address, and serves the rests_on links of the
decisions a document lists. It names a migration that exists, so a renumbered file
cannot open the gate early."""

from __future__ import annotations

from server.code.app.draft_doc import CODE_DRAFT_GATE_MIGRATION
from server.core.paths import MIGRATIONS_DIR
from server.knowledge.app.code_drafts import CODE_DRAFT_READER_MIGRATION
from server.knowledge.domain.decision_links import DECISION_LINKS_MIGRATION


def test_the_gate_is_the_later_of_the_two_readers() -> None:
    assert CODE_DRAFT_GATE_MIGRATION == max(DECISION_LINKS_MIGRATION, CODE_DRAFT_READER_MIGRATION)


def test_the_gate_names_a_merged_migration() -> None:
    named = [p.name for p in MIGRATIONS_DIR.glob(f"{CODE_DRAFT_GATE_MIGRATION:03d}_*.sql")]
    assert len(named) == 1, named
