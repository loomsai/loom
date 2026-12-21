"""The source-profile rule kinds: rows of the rules table that never keep an item out, so
no kind is both a profile kind and an exclusion kind."""

from __future__ import annotations

import re

from server.knowledge.domain.source_profile import PROFILE_RULE_KINDS, is_profile_kind
from server.knowledge.domain.source_rules import RULE_KINDS


def test_no_profile_kind_is_an_exclusion_kind() -> None:
    assert not set(PROFILE_RULE_KINDS) & set(RULE_KINDS)


def test_each_profile_kind_is_a_lower_case_word() -> None:
    assert all(re.fullmatch(r"[a-z_]+", kind) for kind in PROFILE_RULE_KINDS)
    assert len(set(PROFILE_RULE_KINDS)) == len(PROFILE_RULE_KINDS)


def test_a_profile_kind_is_told_from_an_exclusion_kind() -> None:
    assert is_profile_kind("reference") and is_profile_kind("profile")
    assert not is_profile_kind("document") and not is_profile_kind("future_kind")
