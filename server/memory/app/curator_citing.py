"""The facts of a namespace whose cited document changed or is gone.

Three kinds of served, namespace-wide fact are judged, the last written first:

- a fact graded `cited` whose stored references name a shared document of the fact's own
  namespace with the document row's hash: the first such reference, in stored order,
  whose hash is not the one the document's live head stores (`curator.citation_state`);
- a definition, not graded `cited`, whose `source_resource_id` is the address of a
  shared document of the namespace: the document's head, a deleted one included, was
  written after the definition's row. Both versions are nanosecond write stamps. A
  value that is no document's address is not judged;
- a decision mined from a document whose lineage edge is kept: the document was removed
  and the decision stayed, frozen (docs/architecture/decision-lineage.md).

Four reads: the facts, located without their value or evidence, a definition only
when its source is the address of a document row; the documents the `cited` ones name,
extracted from their stored references in the statement; and the heads of the distinct
documents, without a title or text; and the kept lineage edges of the namespace's
served decisions. A namespace with no such fact issues the first and the last read
alone. Nothing is written, and a failed read is raised, copy stamps that cannot
be read among them: the caller decides what to show.
"""

from __future__ import annotations

from dataclasses import dataclass

from server.knowledge.app.document_state import HeadState, head_states
from server.memory.domain import curator as codes
from server.memory.domain.grounding import CITED
from server.memory.domain.temporal_sql import SERVED_STATUSES
from server.memory.store import curator as store
from server.memory.store import decision_sources


@dataclass(frozen=True, slots=True)
class CitingFinding:
    """A fact whose source document changed or is gone: the code, and the document."""

    memory_id: str
    code: str
    ref: str


def _definition_state(version: int, head: HeadState | None) -> str:
    """What a definition written at `version` reads as against its source's head; ''
    when the source names no shared document or the definition is the newer row, also
    over a deleted head: a version of the definition written since takes it off the
    list."""
    if head is None or head.version <= version:
        return ""
    return codes.SOURCE_GONE if head.deleted else codes.SOURCE_CHANGED


async def stale_citing(org: str, namespace: str, cap: int) -> tuple[list[CitingFinding], bool]:
    """The namespace's facts whose cited document changed or is gone, the last written
    first, then its decisions with a kept edge, the newest kept first; and whether the
    list is cut: more than `cap` facts were there to judge, so the findings are those of
    the newest `cap`, or more than `cap` kept edges, of which the newest `cap` are
    listed. Raises what a read raises."""
    rows = await store.citing_rows(org, namespace, statuses=SERVED_STATUSES, limit=cap + 1)
    cut = len(rows) > cap
    rows = rows[:cap]
    cited = await store.cited_evidence(org, namespace, [r for r in rows if r["grounding"] == CITED])
    keys = {key for refs in cited.values() for key, _ in refs}
    keys |= {str(r["source_resource_id"]) for r in rows if r["grounding"] != CITED}
    heads = await head_states(org, namespace, keys) if keys else {}
    findings = []
    for row in rows:
        memory_id = str(row["id"])
        if row["grounding"] != CITED:
            key = str(row["source_resource_id"])
            code = _definition_state(int(row["version"]), heads.get(key))
            if code:
                findings.append(CitingFinding(memory_id, code, codes.document_ref(key)))
            continue
        for key, doc_sha256 in cited.get(memory_id, ()):
            head = heads.get(key)
            live = None if head is None or head.deleted else head.content_sha256
            code = codes.citation_state(doc_sha256, live)
            if code:
                # A fact is listed once, for its first reference that is stale.
                findings.append(CitingFinding(memory_id, code, codes.document_ref(key)))
                break
    listed = {f.memory_id for f in findings}
    kept = await decision_sources.kept_edges(org, namespace, cap + 1)
    cut = cut or len(kept) > cap
    for edge in kept[:cap]:
        if edge.memory_id not in listed:
            listed.add(edge.memory_id)
            ref = (
                codes.document_ref(edge.source_uri)
                if edge.doc_namespace == namespace
                else codes.cited_document_ref(edge.doc_namespace, edge.source_uri)
            )
            findings.append(CitingFinding(edge.memory_id, codes.SOURCE_GONE, ref))
    return findings, cut
