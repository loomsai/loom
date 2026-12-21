"""Which document writes a required regression suite holds.

A document's hash is the `content_sha256` its row stores: the hash of its title and
text. New text under an address a required suite covers is held until the suite holds
satisfied checks for that hash at its current revision. A write of the hash the
address's live head already holds stores no new text and passes: a permission, tag or
description change, a re-chunk, a re-embedding. A deletion, a retirement and a
tombstone store no text and need no admission.

Nothing here reads a store: `server/knowledge/app/document_gate.py` reads the suites and
the heads and hands them in, and `server/knowledge/store/documents.py` refuses a live
row its admission does not name."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Protocol

# (source_uri, content_sha256): one text of one address.
Pair = tuple[str, str]
# The one state of a text's checks that lets it be written, and a held file released.
SATISFIED = "satisfied"


class SuiteCheck(Protocol):
    """What a required suite says about one text of an address it covers
    (`server.knowledge.app.suite_checks.Checks`)."""

    @property
    def suite(self) -> str: ...
    @property
    def revision(self) -> int: ...
    @property
    def state(self) -> str: ...
    @property
    def passed(self) -> int: ...
    @property
    def failed(self) -> int: ...
    @property
    def unavailable(self) -> int: ...
    @property
    def drifted(self) -> int: ...


@dataclass(frozen=True)
class HeldDocument:
    """A document text a required suite holds, with what the suite says about it."""

    source_uri: str
    suite: str
    revision: int
    state: str
    passed: int
    failed: int
    unavailable: int
    content_sha256: str
    drifted: int = 0

    def wire(self, *, narrowed: bool) -> dict[str, Any]:
        """The served entry. A narrowed request reads no state and no counts. The hash
        is always served: it is the hash of text the caller sent or can read with
        `knowledge.get`."""
        out: dict[str, Any] = {
            "source_uri": self.source_uri,
            "suite": self.suite,
            "revision": self.revision,
            "state": "" if narrowed else self.state,
        }
        if not narrowed:
            out.update(
                passed=self.passed,
                failed=self.failed,
                unavailable=self.unavailable,
                drifted=self.drifted,
            )
        out["content_sha256"] = self.content_sha256
        return out


def held_record(entry: HeldDocument, *, revision: str) -> dict[str, Any]:
    """What a source's sync state records of a text a required suite holds: the
    upstream revision it was held at ('' where nothing reads one), the address and the
    hash results are recorded under, the suite, its revision and what its results say.
    One mapping for every kind of source: a source's status reads these keys
    (`server.knowledge.domain.sources.sync_of`)."""
    return {
        "revision": revision,
        "source_uri": entry.source_uri,
        "content_sha256": entry.content_sha256,
        "suite": entry.suite,
        "suite_revision": entry.revision,
        "state": entry.state,
        "passed": entry.passed,
        "failed": entry.failed,
        "unavailable": entry.unavailable,
        "drifted": entry.drifted,
    }


@dataclass(frozen=True)
class DocumentAdmission:
    """One read of the required suites for the texts a write would store in one
    namespace: the `(source_uri, content_sha256)` pairs that may be written, and the
    held ones in the order they were asked."""

    org: str
    namespace: str
    passed: frozenset[Pair] = frozenset()
    held: tuple[HeldDocument, ...] = ()

    def admits(self, row: Mapping[str, Any]) -> bool:
        """Whether this admission names the row's text, in the row's own namespace."""
        return (str(row["org"]), str(row["namespace"])) == (self.org, self.namespace) and (
            str(row["source_uri"]),
            str(row["content_sha256"]),
        ) in self.passed


# The admission of a write that stores no live row: tombstones and retired rows.
NO_NEW_TEXT = DocumentAdmission(org="", namespace="")


def decide(
    org: str,
    namespace: str,
    pairs: Iterable[Pair],
    checks: Mapping[Pair, SuiteCheck],
    heads: Mapping[str, str],
) -> DocumentAdmission:
    """The admission of `pairs` in one namespace. `checks` holds the suite's answer for
    each pair a required suite covers and no other; `heads` the hash of the live head
    of each address whose answer is not `satisfied`. A pair passes when no required
    suite covers its address, when its text is `satisfied` at the suite's current
    revision, or when the address's live head already holds its hash."""
    passed: set[Pair] = set()
    held: dict[Pair, HeldDocument] = {}
    for pair in pairs:
        check = checks.get(pair)
        uri, sha = pair
        if check is None or check.state == SATISFIED or heads.get(uri) == sha:
            passed.add(pair)
        elif pair not in held:
            held[pair] = HeldDocument(
                source_uri=uri,
                suite=check.suite,
                revision=check.revision,
                state=check.state,
                passed=check.passed,
                failed=check.failed,
                unavailable=check.unavailable,
                content_sha256=sha,
                drifted=check.drifted,
            )
    return DocumentAdmission(org, namespace, frozenset(passed), tuple(held.values()))
