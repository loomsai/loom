"""A decision's claims and outcome digests (`server.memory.domain.decision_digest`): what
moves each, and what neither reads."""

from __future__ import annotations

import re
from typing import Any

from server.memory.domain.decision_digest import claims_digest, normalize, outcome_digest

RECORD: dict[str, Any] = {
    "category": "deploy",
    "scenario": "How releases roll out",
    "outcome": "Blue-green behind the proxy",
    "reasoning": "A failed release rolls back in seconds.",
    "alternatives": ["canary — rejected: no traffic split yet", "in place — rejected: downtime"],
    "confidence": 0.8,
    "decision_maker": "human:ana",
    "run_id": "r1",
    "tags": ["deploy"],
}
HEX32 = re.compile(r"[0-9a-f]{32}")


def test_normalize_folds_width_and_whitespace_and_keeps_case() -> None:
    assert normalize("ﬁle  Retry\n") == "file Retry"
    assert normalize(None) == ""
    assert normalize(3) == "3"


def test_claims_ignore_stage_tags_and_order_of_alternatives() -> None:
    other = RECORD | {
        "confidence": 0.3,
        "decision_maker": "human:bo",
        "run_id": "r2",
        "tags": ["deploy", "decision:proposed"],
        "alternatives": list(reversed(RECORD["alternatives"])),
        "scenario": "  How releases\troll out ",
    }
    assert claims_digest(other) == claims_digest(RECORD)
    # Alternatives stored as the record's lines read as the list.
    lines = RECORD | {"alternatives": "\n".join(RECORD["alternatives"])}
    assert claims_digest(lines) == claims_digest(RECORD)


def test_claims_move_with_scenario_outcome_reasoning_or_an_alternative() -> None:
    changed = [
        RECORD | {"scenario": "How hotfixes roll out"},
        RECORD | {"outcome": "Canary behind the proxy"},
        RECORD | {"reasoning": "Rollback is cheap."},
        RECORD | {"alternatives": [*RECORD["alternatives"], "manual — rejected: slow"]},
    ]
    digests = {claims_digest(r) for r in changed}
    assert len(digests) == 4
    assert claims_digest(RECORD) not in digests
    # Case is a claim.
    assert claims_digest(RECORD | {"outcome": "blue-green behind the proxy"}) != claims_digest(
        RECORD
    )


def test_outcome_digest_reads_realized_outcome_and_success() -> None:
    done = RECORD | {"realized_outcome": "Rolled out to all regions"}
    digests = [outcome_digest(done | {"success": s}) for s in (True, False, None)]
    assert len(set(digests)) == 3
    assert all(HEX32.fullmatch(d) for d in digests)
    assert HEX32.fullmatch(claims_digest(done))
    # The outcome is outside the claims, and the claims outside the outcome.
    assert claims_digest(done) == claims_digest(RECORD)
    assert outcome_digest(RECORD | {"scenario": "other"}) == outcome_digest(RECORD)
    # A success that is not a boolean reads as none.
    assert outcome_digest(done | {"success": "yes"}) == digests[2]
