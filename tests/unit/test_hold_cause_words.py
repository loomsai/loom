"""The cause words of legal holds: the server's literals, the SDK's copy and the
dashboard's copy say the same, and the SDK and the dashboard add the same by-clauses.
The dashboard's literals are read from `frontend/src/lib/legalHolds.ts`."""

from __future__ import annotations

import re
from pathlib import Path

from loom import cli_holds

from server.knowledge.domain import hold_causes

TS = Path(__file__).resolve().parents[2] / "frontend" / "src" / "lib" / "legalHolds.ts"


def _ts_record(name: str) -> dict[str, str]:
    """A `export const NAME: Record<string, string> = {...};` literal of the TS file."""
    text = TS.read_text()
    body = re.search(rf"export const {name}: Record<string, string> = \{{(.*?)\}};", text, re.S)
    assert body, name
    return dict(re.findall(r'^\s*(\w+): "([^"]*)",$', body.group(1), re.M))


def _ts_list(name: str) -> tuple[str, ...]:
    text = TS.read_text()
    body = re.search(rf"export const {name}: readonly string\[\] = \[(.*?)\];", text, re.S)
    assert body, name
    return tuple(re.findall(r'"([^"]+)"', body.group(1)))


def test_the_three_copies_say_the_same() -> None:
    assert dict(cli_holds.CAUSE_WORDS) == dict(hold_causes.CAUSE_WORDS) == _ts_record("CAUSE_WORDS")
    assert dict(cli_holds.STORE_NAMES) == dict(hold_causes.STORE_NAMES) == _ts_record("STORE_NAMES")
    assert (
        tuple(cli_holds.RESTORE_WINDOW_CAUSES)
        == tuple(hold_causes.RESTORE_WINDOW_CAUSES)
        == _ts_list("RESTORE_WINDOW_CAUSES")
    )
    assert dict(cli_holds.CAUSE_BY) == _ts_record("CAUSE_BY")


def test_every_cause_has_words_and_a_store_reads_by_its_kind() -> None:
    assert hold_causes.cause_words("store_deleted", "slack") == "deleted at Slack"
    assert hold_causes.cause_words("store_deleted") == "deleted at the source"
    assert hold_causes.cause_words("something_new") == "something_new"
    assert set(cli_holds.CAUSE_BY) <= set(hold_causes.CAUSE_WORDS)
    assert set(hold_causes.RESTORE_WINDOW_CAUSES) <= set(hold_causes.CAUSE_WORDS)


def test_restore_window_causes_are_the_restorable_causes_the_leg_runs() -> None:
    """A copy the retirement queue deletes once released is no restorable retirement of
    the leg's; every other restorable cause is."""
    from server.knowledge.domain import removals

    assert set(hold_causes.RESTORE_WINDOW_CAUSES) == set(removals.RESTORABLE_CAUSES) - {
        "copy_expired"
    }


def test_cause_word_keys_are_the_removal_causes() -> None:
    """Every removal cause has words in each copy, and the by-clauses name the privacy
    causes `knowledge.restore` answers in `purge_cause`."""
    from server.knowledge.domain import removals

    causes = set(removals.PRIVACY_CAUSES) | set(removals.RESTORABLE_CAUSES)
    assert set(hold_causes.CAUSE_WORDS) == set(cli_holds.CAUSE_WORDS) == causes
    assert set(_ts_record("CAUSE_WORDS")) == causes
    assert set(cli_holds.CAUSE_BY) == set(_ts_record("CAUSE_BY")) == set(removals.PRIVACY_CAUSES)
