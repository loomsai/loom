"""The passage around each quote a row's stored references name, for one reader.

`passages` checks the stored tokens again under the current principal, as
`citations.recheck_pointers` does, and answers each with the text around its quote. The
passage is cut from the text the check compared, so it exists only beside a `found`
verdict of the same read, and no document is read twice. A reader who cannot read a
document gets its verdict and no text. Nothing is stored.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from server.knowledge.api.models_citations import CitationAnswer
from server.knowledge.app import citations
from server.knowledge.domain import citation_pointer


class Passage(NamedTuple):
    """One stored token as the reader's check answered it: the `answer`, and for a
    `found` one the `passage` of compared text around the quote with the quote's
    `[start, end]` in code points of it. Any other verdict carries neither."""

    answer: CitationAnswer
    passage: str
    quote_spans: list[list[int]]


_OVER_BUDGET = CitationAnswer(verdict="unchecked", reason="over_budget")


async def passages(
    org: str, namespace: str, references: Sequence[Mapping[str, Any]]
) -> list[Passage]:
    """One entry per stored token of `references`, in the order of
    `citation_pointer.rechecks`, from one quote check under the current principal,
    inside that check's limits on a document's size, on the text of one call and on
    the namespaces it names. The check takes `citation_pointer.MAX_TOKENS` tokens: the
    references are taken in order while their tokens fit, and the tokens of every
    reference after them answer `over_budget`. No token, no check."""
    taken: list[Mapping[str, Any]] = []
    held = 0
    for reference in references:
        if held + len(reference["recheck"]) > citation_pointer.MAX_TOKENS:
            break
        held += len(reference["recheck"])
        taken.append(reference)
    answers = await citations.recheck_pointers(org, namespace, taken, passages=True)
    left = sum(len(r["recheck"]) for r in references) - held
    return [
        *(Passage(a, a._passage, a._quote_spans) for a in answers),
        *(Passage(_OVER_BUDGET, "", []) for _ in range(left)),
    ]
