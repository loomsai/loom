"""Source-profile rule kinds (docs/architecture/source-governance.md#profile-rows): kinds
of a source's rule table reserved for profile rows, which this build neither writes nor
applies. A profile row never keeps an item out, so the exclusion readers skip these kinds
in SQL (`server/knowledge/store/source_rules.py`). Pure: no I/O."""

from __future__ import annotations

from typing import Final

# Never joins source_rules.RULE_KINDS: a rule of that list deletes the items it matches
# for good, a profile rule changes only what is derived from them.
PROFILE_RULE_KINDS: Final = (
    "reference",
    "facet",
    "machine_block",
    "boilerplate",
    "trust",
    "profile",
)


def is_profile_kind(kind: str) -> bool:
    return kind in PROFILE_RULE_KINDS
