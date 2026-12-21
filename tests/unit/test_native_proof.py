"""The words a native kind's release proves: a subset of what the kind declares, each
kind proven by a CI adapter, and nothing a missing proof would lift. The adapters'
recordings hold invented people only."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import MappingProxyType

import pytest

from server.knowledge.app import conformance
from server.knowledge.domain import modes, native_proof
from server.knowledge.domain.native_proof import NATIVE_PROVEN, native_digest
from server.knowledge.domain.source_contract import NATIVE_WORDS, DataSet
from server.knowledge.domain.sources import KnowledgeSource

_TESTS = Path(__file__).resolve().parents[1]
_ADAPTERS = _TESTS / "integration" / "native_conformance.py"
_RECORDINGS = _TESTS / "fixtures" / "native_conformance"
_ADDRESS = re.compile(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)")
# The names reserved for examples and tests, which no person's address can use.
_RESERVED = re.compile(
    r"(?:^|\.)(?:example\.(?:com|net|org)|example|test|invalid|localhost)$", re.I
)


def _adapter_kinds() -> set[str]:
    """The keys of `ADAPTERS`, read without importing the adapters' module."""
    for node in ast.parse(_ADAPTERS.read_text()).body:
        if isinstance(node, ast.AnnAssign) and getattr(node.target, "id", "") == "ADAPTERS":
            assert isinstance(node.value, ast.Dict)
            return {ast.literal_eval(key) for key in node.value.keys if key is not None}
    raise AssertionError("ADAPTERS is not assigned in the adapters' module")


def test_a_kind_proves_only_words_it_declares() -> None:
    for kind, proven in NATIVE_PROVEN.items():
        assert proven <= NATIVE_WORDS[kind], kind


def test_every_proven_kind_has_its_ci_adapter() -> None:
    assert set(NATIVE_PROVEN) <= _adapter_kinds()


@pytest.mark.parametrize("kind", sorted(NATIVE_WORDS))
def test_an_unproven_removal_lifts_no_index(kind: str) -> None:
    src = KnowledgeSource(org="acme", namespace="team", name=kind, kind=kind, source_id="s-1")
    caps = conformance.capabilities_for(src, {}, admin=True)
    held = NATIVE_PROVEN.get(kind, frozenset())
    ceiling = modes.capability_ceiling(
        caps, DataSet("documents", NATIVE_WORDS[kind]), team_namespace=False, permissioned=False
    )
    if not held & {"removal_evidence", "complete_enumeration"} or "list_changes" not in held:
        assert ceiling.name != "index"


def test_the_native_digest_moves_with_the_release_proof(monkeypatch: pytest.MonkeyPatch) -> None:
    before = native_digest("linear")
    assert before == native_digest("linear") and before != native_digest("notion")
    proven = {**NATIVE_PROVEN, "linear": NATIVE_PROVEN["linear"] | {"list_changes"}}
    monkeypatch.setattr(native_proof, "NATIVE_PROVEN", MappingProxyType(proven))
    assert native_digest("linear") != before


def test_the_recordings_address_reserved_domains_only() -> None:
    files = sorted(_RECORDINGS.rglob("*.json"))
    assert files
    for path in files:
        for domain in _ADDRESS.findall(path.read_text()):
            assert _RESERVED.search(domain), (path.relative_to(_TESTS), domain)
