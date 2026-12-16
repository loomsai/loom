"""The refs of the document check's findings: pinned, and each one that names an op names
a registered op."""

from __future__ import annotations

from server.knowledge.app.document_checks import CHECKS
from server.knowledge.domain.check_rules import CODES
from server.operations.registry import ALL_OPERATIONS

_PINNED_REFS = {
    "anchor_broken": [
        "knowledge.update_metadata",
        "confirm",
        "covers",
        "<!-- loom:covers -->",
        "missing",
        "unresolved",
    ],
    "anchor_invalid": [
        "anchor_warnings",
        "bad_syntax",
        "no_repository_scope",
        "limit_exceeded",
        "repository_unknown",
        "loom-repo",
        "document_repo",
        "namespace.register",
    ],
    "document_link_broken": ["knowledge:<namespace>/<source_uri>", "knowledge.list"],
    "derived_from_gone": ["derived_from", "knowledge.upsert", "knowledge.get"],
    "anchor_precision_low": [
        "code.repo.set_documents",
        "auto_anchors",
        "auto_anchor_exclude",
        "body_marks",
        "document_auto_anchors",
    ],
    "near_duplicate_sections": ["knowledge.update_metadata", "check", "loom-check"],
    "document_over_budget": [
        "document_budget_bytes",
        "knowledge.update_metadata",
        "check",
        "loom-check",
    ],
    "section_over_budget": [
        "section_budget_bytes",
        "knowledge.update_metadata",
        "check",
        "loom-check",
    ],
}


def test_each_document_checks_refs_list_is_pinned() -> None:
    assert list(CHECKS) == list(CODES)
    assert {code: check.refs for code, check in CHECKS.items()} == _PINNED_REFS


def test_every_ref_naming_an_op_is_registered() -> None:
    ops = {op.name for op in ALL_OPERATIONS}
    planes = ("knowledge.", "code.", "namespace.")
    named = [r for check in CHECKS.values() for r in check.refs if r.startswith(planes)]
    assert named and all(r in ops for r in named if " " not in r), named
