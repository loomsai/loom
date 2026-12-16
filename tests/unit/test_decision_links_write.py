"""How a write resolves a document's `decisions:` entries for its writer
(`knowledge.app.decision_links.resolve_for_write`): what links, what warns, what the
closed gate stores and which decision parts close. The key-state reads are faked."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import pytest

from server.code.domain.index import repo_documents
from server.core.errors import ValidationError
from server.knowledge.api.models_knowledge import KnowledgeAddInput
from server.knowledge.app import decision_links, writes
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import EdgeFacts, LinkWarning
from server.knowledge.domain.marks import Mark
from server.knowledge.store.documents import DocumentRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import KeyState, Ref, Resolution
from server.observability import invocation

ORG, NS = "acme", "team"
A = "decision:" + "a" * 16
B = "decision:" + "b" * 16
C = "decision:" + "c" * 16
AT = datetime(2026, 11, 3, 12, 0)


def _state(key: str, **over: Any) -> KeyState:
    fields: dict[str, Any] = {
        "key": key,
        "exists": True,
        "live": True,
        "stage": "decided",
        "ordinal": 2,
        "claims": "1" * 32,
        "outcome": "2" * 32,
        "success": None,
        "team_live": True,
        "last_user_id": "-",
        "departure": None,
        "changed_at": AT,
        "successor_key": "",
        "lagging": False,
        "fingerprint": "f" * 16,
    }
    return KeyState(**(fields | over))


@dataclass
class _Reads:
    """`decision_targets.resolve_refs` as a fake: each (namespace, key) answers as
    `answers` holds (linkable by default), and every call is kept."""

    answers: dict[Ref, Resolution] = field(default_factory=dict)
    calls: list[tuple[str, list[Ref], bool]] = field(default_factory=list)

    async def resolve_refs(
        self,
        org: str,
        refs: Sequence[Ref],
        *,
        home_ns: str,
        may_read_ns: Callable[[str], Awaitable[bool]] | None,
        bare: Sequence[Ref] = (),
        scope: object = None,
    ) -> dict[Ref, Resolution]:
        wanted = list(refs)
        self.calls.append((home_ns, wanted, may_read_ns is None))
        return {r: self.answers.get(r, Resolution("linkable", _state(r[1]))) for r in wanted}


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> _Reads:
    fake = _Reads()
    monkeypatch.setattr(decision_targets, "resolve_refs", fake.resolve_refs)
    return fake


@pytest.fixture
def request_call() -> Iterator[None]:
    """The write is a request's (a transport bound), not a worker's."""
    with invocation.bind({"transport": "http"}):
        yield


def _doc(source_uri: str = "kb/spec.md", tags: Sequence[str] = (), actor: str = "human:ada"):
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=source_uri,
        doc_id="d1",
        content="",
        version=1,
        ingested_at=AT,
        actor=actor,
        revision=2,
        tags=list(tags),
    )


def _edge(edge_id: str, ns: str, key: str, **over: Any) -> EdgeFacts:
    fields: dict[str, Any] = {
        "edge_id": edge_id,
        "kind": "rests_on",
        "target_namespace": ns,
        "target_uri": key,
        "target_key": rules.target_key(ORG, ns, key),
        "target_revision": 2,
        "target_sha256": "3" * 64,
        "target_user_id": "-",
        "state": "live",
        "target_revision_now": 2,
        "declared_by": "frontmatter",
        "row_version": 1,
    }
    return EdgeFacts(**(fields | over))


_PART_STATE: dict[str, marks.PartState] = {"superseded": "deleted", "revised": "revised"}


def _mark(*parts: tuple[str, str]) -> Mark:
    """An open decision mark with one part per (key, change kind)."""
    changes = [
        marks.PartChange(
            key=key,
            kind="decision",
            channel="frontmatter",
            declared="",
            state=_PART_STATE.get(kind, "gone"),
            change_kind=kind,
            commit="",
            author="",
            place=None,
            was=None,
            revision_used=2,
            revision_now=3,
        )
        for key, kind in parts
    ]
    mark = marks.raise_parts(
        None,
        changes,
        namespace=NS,
        source_uri="kb/spec.md",
        cause="decision",
        section_key="",
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m-decision",
    )
    assert mark is not None
    return mark


def _new_edges(plan: decision_links.DecisionPlan) -> list[str]:
    return [
        f"{w.fields['target_namespace']}/{w.fields['target_uri']}"
        for w in plan.diff.writes
        if w.prior is None
    ]


@pytest.mark.usefixtures("request_call")
async def test_gate_closed_answers_not_linked_yet_with_verified(reads: _Reads) -> None:
    """Fails when, before every replica reads rests_on edges, a write links one, or does
    not record that the writer's grants allowed the link (a worker's parse after the gate
    opens could then not link a cross-namespace key the writer read)."""
    reads.answers[("other", B)] = Resolution("unknown")
    plan = await decision_links.resolve_for_write(
        ORG,
        _doc(),
        [A, f"other/{B}"],
        current=[],
        open_mark=None,
        verified=(),
        gate_open=False,
    )
    assert plan.diff.empty() and (plan.dropped, plan.gone) == ((), ())
    assert plan.warnings == (
        LinkWarning("not_linked_yet", "decisions", A, "verified"),
        LinkWarning("not_linked_yet", "decisions", f"other/{B}", ""),
    )


async def test_a_worker_keeps_a_requests_verification_while_the_gate_is_closed(
    reads: _Reads,
) -> None:
    """Fails when a worker's parse while the gate is closed reads the decisions (it has
    no grant to check), or drops the verification a request stored."""
    plan = await decision_links.resolve_for_write(
        ORG,
        _doc(),
        [A, f"other/{B}"],
        current=[],
        open_mark=None,
        verified={f"other/{B}"},
        gate_open=False,
    )
    assert reads.calls == []
    assert [w.detail for w in plan.warnings] == ["", "verified"]


async def test_worker_parse_links_verified_and_own_namespace_only(reads: _Reads) -> None:
    """Fails when a worker's parse of a Loom-held document links a cross-namespace key no
    request verified (it has no writer's grant to check), does not link one a request
    verified, or reads either namespace in a writer's scope."""
    plan = await decision_links.resolve_for_write(
        ORG,
        _doc(),
        [A, f"other/{B}", f"third/{C}"],
        current=[],
        open_mark=None,
        verified={f"other/{B}"},
        gate_open=True,
    )
    assert _new_edges(plan) == [f"{NS}/{A}", f"other/{B}"]
    assert plan.warnings == (LinkWarning("unknown", "decisions", f"third/{C}", "unverified"),)
    assert sorted(reads.calls) == [("other", [("other", B)], True), (NS, [(NS, A)], True)]


@pytest.mark.parametrize("request_bound", [False, True])
async def test_repository_document_links_only_its_namespace(
    reads: _Reads, request_bound: bool
) -> None:
    """Fails when a repository's document links a decision of another namespace (its
    text is the repository's, whoever saved it), or reads that namespace."""
    doc = _doc(
        repo_documents.address("0123456789", "docs/spec.md"),
        tags=[repo_documents.KIND_TAG],
        actor="process:repo-documents",
    )

    async def resolve() -> decision_links.DecisionPlan:
        return await decision_links.resolve_for_write(
            ORG,
            doc,
            [A, f"other/{B}"],
            current=[],
            open_mark=None,
            verified={f"other/{B}"},
            gate_open=True,
        )

    if request_bound:
        with invocation.bind({"transport": "http"}):
            plan = await resolve()
    else:
        plan = await resolve()
    assert _new_edges(plan) == [f"{NS}/{A}"]
    assert plan.warnings == (LinkWarning("own_namespace_only", "decisions", f"other/{B}"),)
    assert [ns for ns, _, _ in reads.calls] == [NS]


@pytest.mark.usefixtures("request_call")
async def test_a_request_resolves_with_the_writers_grants_and_words_each_failure(
    reads: _Reads,
) -> None:
    """Fails when a request write reads decisions outside its caller's grants, links a
    key that left, or stores no reason for an entry it did not link."""
    reads.answers[(NS, A)] = Resolution(
        "not_live", _state(A, live=False, departure="superseded", successor_key=B)
    )
    reads.answers[("other", B)] = Resolution("unknown")
    reads.answers[(NS, C)] = Resolution("unknown", elsewhere=("code-shop",))
    plan = await decision_links.resolve_for_write(
        ORG,
        _doc(),
        [A, "not a key", f"other/{B}", C],
        current=[],
        open_mark=None,
        verified=(),
        gate_open=True,
    )
    assert plan.diff.empty()
    assert plan.warnings == (
        LinkWarning("not_live", "decisions", A, "superseded"),
        LinkWarning("not_a_key", "decisions", "not a key"),
        LinkWarning("unknown", "decisions", f"other/{B}"),
        LinkWarning("unknown", "decisions", C),
    )
    assert plan.hints == {C: ("code-shop",)}
    ((home, refs, whole),) = reads.calls
    assert (home, set(refs), whole) == (NS, {(NS, A), ("other", B), (NS, C)}, False)


async def test_still_names_changed_for_departed_kept_keys_only(reads: _Reads) -> None:
    """Fails when a revision still naming a superseded decision does not say so (the
    document stays marked until the list changes), says so for a revised one, or reads
    or rewrites a kept edge."""
    plan = await decision_links.resolve_for_write(
        ORG,
        _doc(),
        [A, B],
        current=[_edge("e1", NS, A, state="deleted"), _edge("e2", NS, B, state="revised")],
        open_mark=_mark((f"{NS}/{A}", "superseded"), (f"{NS}/{B}", "revised")),
        verified=(),
        gate_open=True,
    )
    assert plan.warnings == (LinkWarning("still_names_changed", "decisions", A, "superseded"),)
    assert plan.diff.empty() and reads.calls == []
    assert (plan.dropped, plan.gone) == ((), ())


async def test_dropped_and_gone_closes(reads: _Reads) -> None:
    """Fails when a part whose decision the text no longer names is not closed dropped,
    or one still named with no edge left (an erasure deleted it), or one whose key an
    erasure scrubbed, is not closed gone."""
    reads.answers[(NS, B)] = Resolution("unknown")
    plan = await decision_links.resolve_for_write(
        ORG,
        _doc(),
        [B],
        current=[_edge("e1", NS, A)],
        open_mark=_mark((f"{NS}/{A}", "revised"), (f"{NS}/{B}", "revised"), ("erased:2", "")),
        verified=(),
        gate_open=True,
    )
    assert plan.dropped == (f"{NS}/{A}",)
    assert plan.gone == (f"{NS}/{B}", "erased:2")
    assert [(w.prior.edge_id, w.end) for w in plan.diff.writes if w.prior] == [("e1", True)]


def test_the_argument_merges_into_the_text_and_needs_text() -> None:
    """Fails when `decisions` sent with no text stores a document of the list alone, or
    when the merged text or the items not merged are lost before the write."""
    body = KnowledgeAddInput(
        org=ORG, namespace=NS, source_uri="kb/spec.md", content="# Spec\n", decisions=[A, "x"]
    )
    merged, refused = writes._with_decisions(body)
    assert merged.content == f"---\ndecisions:\n  - {A}\n---\n# Spec\n"
    assert merged.decisions == []
    assert [(r.item, r.code) for r in refused] == [("x", "not_a_key")]
    assert writes._with_decisions(merged) == (merged, ())
    with pytest.raises(ValidationError) as e:
        writes._with_decisions(body.model_copy(update={"content": " \n"}))
    assert e.value.to_detail()["reason"] == "decisions_need_text"
