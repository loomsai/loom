"""A crawl update's audit row names its delegation proof and item changes, never an address."""

from __future__ import annotations

from server.knowledge.api.models_sources import KnowledgeSourceUpdateInput
from server.knowledge.app import sources
from server.knowledge.app.crawl_sources import audit_hash


def test_a_crawl_update_audits_its_delegation_and_counts_items() -> None:
    update = KnowledgeSourceUpdateInput(org="team", namespace="shared-space", name="workspace")
    proof = {
        "subject_hashes": [audit_hash("person", "person@example.com")],
        "read_scopes": [],
        "write_denials": [],
        "members": 1,
    }
    response = {"name": "workspace", "crawl_proof": proof, "added": [{"id": "a"}], "removed": []}
    row = sources.source_update_audit_subject(update, response)
    assert row["delegation"] == proof
    assert (row["items_added"], row["items_removed"]) == (1, 0)
    assert "person@example.com" not in repr(row).lower()
