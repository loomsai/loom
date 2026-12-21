"""Who asked for a removal for good, and why: the requester the server stores and the
audit log names, and the reasons every caller offers."""

from __future__ import annotations

from pathlib import Path

import pytest

from server.core.errors import BadConfigError
from server.erasure.domain.person_hash import person_hash
from server.knowledge.domain.removal_request import audit_requester, requester_of
from server.knowledge.domain.removals import PRIVACY_REMOVAL_MIGRATION, REASONS

_ROOT = Path(__file__).resolve().parents[2]


def test_requesters_are_stored_case_folded_and_named_as_the_audit_log_names_them() -> None:
    assert requester_of("", "Human:Ana@Example.com") == "human:ana@example.com"
    assert requester_of(" USER:U-1 ", "human:x") == "user:u-1"
    assert requester_of("ada@example.com", "") == "ada@example.com"
    for bad in ("ada", "ada@localhost", "a b@example.com", "team:ops", "x" * 300 + "@example.com"):
        with pytest.raises(BadConfigError) as refused:
            requester_of(bad, "human:x")
        assert refused.value.to_detail()["reason"] == "requester_invalid"
    assert audit_requester("acme", " Process:Sync ") == {"requester": "process:sync"}
    # An address only as the org-salted hash an erasure's audit row gives a person.
    hashed = person_hash("acme", "email", "ada@example.com")
    assert audit_requester("acme", "Ada@Example.com") == {"requester_person_sha256": hashed}
    assert audit_requester("other", "ada@example.com") != {"requester_person_sha256": hashed}
    # None sent: the caller asked, whom the row's actor names; a refused one wrote nothing.
    assert audit_requester("acme", "") == audit_requester("acme", "the legal team") == {}


def test_every_caller_offers_the_reasons_the_server_takes() -> None:
    from loom.cli_source_rules import REASONS as SDK_REASONS

    assert REASONS == SDK_REASONS


def test_the_fleet_gate_waits_for_the_migration_that_adds_the_requester() -> None:
    [path] = (_ROOT / "schemas" / "migrations").glob(f"{PRIVACY_REMOVAL_MIGRATION}_*.sql")
    sql = path.read_text()
    for table in ("knowledge_source_rules", "knowledge_source_changes"):
        assert f"loom.{table}" in sql
    assert sql.count("ADD COLUMN IF NOT EXISTS requester") == 2
