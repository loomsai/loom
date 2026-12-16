"""The reference a row keeps of the document revisions it cites.

One reference is one cited revision of one document:
`{kind, namespace, key, version, sha256, doc_sha256, recheck, missed}`. `namespace` is
the resolved name of the namespace that holds the document. `sha256` is the quote
check's hash of the text it compared and `doc_sha256` the document row's
`content_sha256`; both are empty when no citation to the revision read `found`.
`recheck` holds the token of each citation that read `found`, and `missed` counts the
citations that did not. A reference holds no quoted text: a token names a place and a
hash, and a citation that could not be tied to a text leaves a count.

A memory row graded `cited` stores its references in `evidence` as
`{"citations": [...]}` (`wrap`). `parse` reads that column as untrusted text: a row of
another grade, a transcript quote and a value of another shape hold no reference. No
count is stored: a reader's counts come from checking the tokens again under the
reader's own token (`rechecks`, `summarize`).
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from server.core.errors import ValidationError
from server.core.naming import NAMESPACE_MAX_LEN
from server.memory.domain.grounding import CITED

# The stored references of one row, in UTF-8 bytes of their JSON text.
MAX_STORED_BYTES = 16 * 1024  # not a setting: bounds one column value of one row
# The references of one row, and the tokens they hold: what one quote check takes.
MAX_REFERENCES = 50  # not a setting: the quote check's bound on one call
MAX_TOKENS = 50  # not a setting: the quote check's bound on one call
MAX_KIND_CHARS = 32  # not a setting: the quote check's bound on a reference's kind

VERDICTS = ("found", "not_in_cited_revision", "unchecked")
_WORST_FIRST = ("not_in_cited_revision", "unchecked", "found")

# The reasons of `unchecked` the check gives after it read the document's head under
# the caller's token: the cited revision was replaced, or its text is too large to
# compare. Every other reason leaves open whether the caller reads a document there.
_HEAD_READ = frozenset({"superseded", "too_large"})

_HASH = re.compile(r"(?:[0-9a-f]{64})?")
# The quote check's `start:length:sha256`, with its digit bounds.
_TOKEN = re.compile(r"[0-9]{1,8}:[0-9]{1,5}:[0-9a-f]{64}")
_REQUIRED = frozenset({"kind", "key", "version", "sha256", "recheck"})
_FIELDS = _REQUIRED | {"namespace", "doc_sha256", "missed"}


def pointer(kind: str, key: str, version: int, found: Sequence[Any]) -> dict[str, Any]:
    """What is kept of the citations to one revision that read `found`: the revision,
    the hash of the text they stand in and the token of each. `found` holds the quote
    check's answers for them, in order."""
    return {
        "kind": kind,
        "key": key,
        "version": version,
        "sha256": found[0].text_sha256 if found else "",
        "recheck": [a.recheck for a in found],
    }


def build(
    citations: Sequence[Any], answers: Sequence[Any], namespaces: Sequence[str]
) -> list[dict[str, Any]]:
    """The references of `citations`, one per `(kind, namespace, key, version)` in order
    of first citation. `answers` holds the quote check's answer for each citation and
    `namespaces` the resolved namespace each names."""
    grouped: dict[tuple[str, str, str, int], list[Any]] = {}
    for citation, answer, namespace in zip(citations, answers, namespaces, strict=True):
        ref = citation.ref
        grouped.setdefault((ref.kind, namespace, ref.key, ref.version), []).append(answer)
    references = []
    for (kind, namespace, key, version), of_revision in grouped.items():
        found = [a for a in of_revision if a.verdict == "found"]
        references.append(
            {
                **pointer(kind, key, version, found),
                "namespace": namespace,
                "doc_sha256": found[0]._doc_sha256 if found else "",
                "missed": len(of_revision) - len(found),
            }
        )
    return references


def oversized(keys: Iterable[str]) -> bool:
    """Whether cited keys alone are past what a row stores."""
    return sum(len(key.encode("utf-8", "surrogatepass")) for key in set(keys)) > MAX_STORED_BYTES


def refuse_oversized(keys: Iterable[str]) -> None:
    """Refuse cited keys that alone are past what a row stores, before any read."""
    if oversized(keys):
        raise _too_large()


def wrap(references: Sequence[Mapping[str, Any]]) -> str:
    """The text a row stores for `references`: canonical JSON, keys sorted, no spaces."""
    stored = json.dumps(
        {"citations": list(references)}, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    )
    if len(stored.encode("utf-8", "surrogatepass")) > MAX_STORED_BYTES:
        raise _too_large()
    return stored


def _too_large() -> ValidationError:
    return ValidationError(
        f"the citations take more than {MAX_STORED_BYTES} bytes to keep; cite fewer "
        "documents or shorter addresses",
        reason="citations_too_large",
    )


def parse(grounding: str, evidence: object, namespace: str) -> list[dict[str, Any]]:
    """The references of a row graded `grounding` whose `evidence` column holds
    `evidence`, stored in `namespace`; empty for a row that cites nothing. Never
    raises: the column also holds transcript quotes and text a bulk write chose."""
    if grounding != CITED or not isinstance(evidence, str) or not evidence:
        return []
    if len(evidence.encode("utf-8", "surrogatepass")) > MAX_STORED_BYTES:
        return []
    try:
        stored = json.loads(evidence)
    except (ValueError, RecursionError):
        return []
    if not isinstance(stored, dict) or set(stored) != {"citations"}:
        return []
    return listed(stored["citations"], namespace)


def listed(held: object, namespace: str) -> list[dict[str, Any]]:
    """The references of `held`, the decoded list a row in `namespace` stores; empty
    when it is not a list of 1 to `MAX_REFERENCES` references, or holds more tokens
    than one quote check takes. Never raises, and holds no size: its caller does."""
    if not isinstance(held, list) or not 1 <= len(held) <= MAX_REFERENCES:
        return []
    references = [_reference(item, namespace) for item in held]
    if any(r is None for r in references):
        return []
    kept = [r for r in references if r is not None]
    return kept if sum(len(r["recheck"]) for r in kept) <= MAX_TOKENS else []


def _whole(value: object, most: int) -> bool:
    """Whether `value` is an integer from 0 to `most`; a JSON `true` is not one."""
    return isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= most


def _encodes(text: str) -> bool:
    """Whether `text` is UTF-8 text: a JSON escape can spell a lone surrogate."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _reference(item: object, namespace: str) -> dict[str, Any] | None:
    """`item` as a reference, with the defaults of a field it does not carry: the row's
    namespace, no `doc_sha256`, nothing missed. None for any other shape."""
    if not isinstance(item, dict) or not _REQUIRED <= set(item) <= _FIELDS:
        return None
    ref = {"namespace": namespace, "doc_sha256": "", "missed": 0, **item}
    texts = (ref["kind"], ref["namespace"], ref["key"], ref["sha256"], ref["doc_sha256"])
    if not all(isinstance(text, str) for text in texts):
        return None
    tokens = ref["recheck"]
    well_formed = (
        bool(ref["kind"] and ref["key"] and ref["namespace"])
        # `@me` is the reader's own collection: a stored reference names the resolved one.
        and not ref["namespace"].startswith("@")
        # Within what the quote check takes: one reference it refuses would fail the
        # check of every row read with it.
        and len(ref["kind"]) <= MAX_KIND_CHARS
        and len(ref["namespace"]) <= NAMESPACE_MAX_LEN
        and all(_encodes(text) for text in texts)
        and _whole(ref["version"], 2**63 - 1)
        and _whole(ref["missed"], MAX_TOKENS)
        and _HASH.fullmatch(ref["sha256"]) is not None
        and _HASH.fullmatch(ref["doc_sha256"]) is not None
        and isinstance(tokens, list)
        and all(isinstance(t, str) and _TOKEN.fullmatch(t) is not None for t in tokens)
    )
    return ref if well_formed else None


def rechecks(references: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """One citation of the quote check per stored token, in order: the reference with
    its text hash, and the token in place of the quote."""
    return [
        {
            "ref": {
                "kind": r["kind"],
                "namespace": r["namespace"],
                "key": r["key"],
                "version": r["version"],
                "sha256": r["sha256"],
            },
            "recheck": token,
        }
        for r in references
        for token in r["recheck"]
    ]


def read_head(answer: Any) -> bool:
    """Whether the check that gave `answer` read the document's head under the caller's
    token, so the caller may be told which document it is: every verdict but
    `unchecked`, and `unchecked` as `superseded` or `too_large`."""
    return answer.verdict != "unchecked" or answer.reason in _HEAD_READ


def worst(answers: Sequence[Any]) -> Any:
    """The answer a group of tokens reads as: one not there, then one not compared,
    then `found`; the first of them among equals."""
    return min(answers, key=lambda a: _WORST_FIRST.index(a.verdict))


def summarize(references: Sequence[Mapping[str, Any]], answers: Sequence[Any]) -> dict[str, Any]:
    """What a reader is told of `references`, from the quote check's `answers` for their
    tokens in the order of `rechecks`: `verdict_counts` with the three verdicts,
    `reason_counts`, and `documents`, one line per document the check read.

    A token counts under its answer. The citations a reference counts as `missed` are
    added to `not_in_cited_revision`: no token was kept for them, so they cannot be
    checked again and never read `found`. A document is named only when the check read
    its head under the caller's token: every token read `found`,
    `not_in_cited_revision`, or `unchecked` as `superseded` or `too_large`. A reference
    with no token names none."""
    verdict_counts = dict.fromkeys(VERDICTS, 0)
    reason_counts: dict[str, int] = {}
    documents = []
    rest = iter(answers)
    for r in references:
        own = [next(rest) for _ in r["recheck"]]
        for answer in own:
            verdict_counts[answer.verdict] += 1
            if answer.reason:
                reason_counts[answer.reason] = reason_counts.get(answer.reason, 0) + 1
        verdict_counts["not_in_cited_revision"] += r["missed"]
        if own and all(read_head(a) for a in own):
            # The line reads as its worst token.
            line = worst(own)
            documents.append(
                {
                    "namespace": r["namespace"],
                    "key": r["key"],
                    "revision": r["version"],
                    "verdict": line.verdict,
                    "reason": line.reason,
                    "missed": r["missed"],
                }
            )
    return {
        "verdict_counts": verdict_counts,
        "reason_counts": reason_counts,
        "documents": documents,
    }
