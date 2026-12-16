"""The text a read serves of a document whose original hid passages, counted.

`served` is `hidden_text.served` for one op, and `served_slice` its form for a slice of
the text: they count a person's opted-in read (`loom.knowledge.hidden_reads`) and stored
spans that did not verify against the text (`loom.knowledge.hidden_spans_stale`);
`count_marked` counts the passages a write stored as its caller marked them: an ingest's,
a source sync's or an instance import's (`loom.knowledge.hidden_passages_marked`), not a
head's a write of the same text keeps.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Sequence

from server.knowledge.domain import hidden_text
from server.observability import metrics


def served(
    content: str,
    hidden_json: str,
    visible: Collection[str],
    *,
    op: str,
    include: bool = False,
) -> hidden_text.Served:
    """`hidden_text.served` for one read of `op`, counted."""
    s = hidden_text.served(content, hidden_json, visible, include=include)
    if s.stale or (include and s.passages):
        metrics.record_hidden_read(op=op, stale=s.stale)
    return s


def served_slice(
    body: str, hidden_json: str, visible: Collection[str], *, offset: int, op: str
) -> hidden_text.Served:
    """`hidden_text.served_slice` for one read of `op`, its stale spans counted."""
    s = hidden_text.served_slice(body, hidden_json, visible, offset=offset)
    if s.stale:
        metrics.record_hidden_read(op=op, stale=True)
    return s


def count_marked(spans: Sequence[hidden_text.HiddenSpan], visible: Collection[str] = ()) -> None:
    """Count the hidden passages one write stored as its caller marked them; one a person
    shows (`visible`) is not excluded."""
    if spans:
        metrics.record_hidden_marked(
            Counter((s.reason, hidden_text.excluded(s, visible)) for s in spans)
        )
