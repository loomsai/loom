"""The capability words each native kind is proven to keep by a release, not by a report
of its own: CI runs the conformance harness over recorded client fixtures for each kind
(`tests/integration/native_conformance.py`), and a native source's card reads the words
proven there. A word a kind declares (`source_contract.NATIVE_WORDS`) without a CI proof
stays unproven, and the modes it would lift stay closed."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from server.knowledge.domain.source_contract import NATIVE_WORDS, Word

# The words of each native kind its CI adapter proves on every run; a unit test keeps each
# a subset of the kind's declared words and each kind one with an adapter.
NATIVE_PROVEN: Final[Mapping[str, frozenset[Word]]] = MappingProxyType(
    {
        "gdrive": frozenset(
            {"listing", "list_changes", "revisions", "removal_evidence", "document_permissions"}
        ),
        "linear": frozenset({"listing", "revisions", "removal_evidence"}),
        "notion": frozenset({"listing", "list_changes", "revisions", "removal_evidence"}),
        "repository": frozenset({"listing", "revisions", "complete_enumeration"}),
        "slack": frozenset({"listing", "removal_evidence"}),
    }
)


def native_digest(kind: str) -> str:
    """The spec digest of a native kind in this release: the SHA-256 of its declared and
    proven words, so a release that changes either is another spec."""
    spec = {
        "kind": kind,
        "declared": sorted(NATIVE_WORDS.get(kind, frozenset())),
        "proven": sorted(NATIVE_PROVEN.get(kind, frozenset())),
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(canonical).hexdigest()
