"""The two digests that say whether a decision changed for the documents resting on it:
its claims (scenario, outcome, reasoning, alternatives) and its recorded outcome
(realized outcome, success). Stage, tags, pin, verification, confidence, decision maker,
run and whitespace are outside both, so a change to them changes neither."""

from __future__ import annotations

import hashlib
import json
import unicodedata
from collections.abc import Mapping
from typing import Any, Final

from server.memory.domain.decision_statement import alternatives

DIGEST_HEX: Final = 32  # not a setting: half of a sha256, per digest; an edge holds both
_CLAIM_FIELDS: Final = ("scenario", "outcome", "reasoning")


def normalize(text: Any) -> str:
    """`text` as compared: NFKC, every whitespace run one space, stripped; case kept.
    None reads as '', any other non-string as its `str`."""
    if text is None:
        return ""
    return " ".join(unicodedata.normalize("NFKC", str(text)).split())


def _digest(value: object) -> str:
    body = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:DIGEST_HEX]


def claims_digest(record: Mapping[str, Any]) -> str:
    """32 hex over the record's normalized scenario, outcome and reasoning and its
    alternatives, normalized and sorted (their order is no claim)."""
    alts = sorted(normalize(a) for a in alternatives(dict(record)))
    return _digest([*(normalize(record.get(f)) for f in _CLAIM_FIELDS), alts])


def outcome_digest(record: Mapping[str, Any]) -> str:
    """32 hex over the normalized realized outcome and `success` (true, false or null)."""
    success = record.get("success")
    return _digest(
        [normalize(record.get("realized_outcome")), success if isinstance(success, bool) else None]
    )


# The outcome digest of a record with no outcome: a re-record that drops an outcome marks
# nothing.
NO_OUTCOME: Final = outcome_digest({})
