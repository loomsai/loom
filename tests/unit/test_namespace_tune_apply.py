"""namespace.tune_apply — the drafts a person selected, applied by id.

A proposal names a draft and never a value; the server computes the drafts again and
writes only one it still proposes, at the revision sent, through the draft's own handler;
a target this op does not apply is answered without a read; a target that could not be
read is `failed`, not `not_proposed`; one proposal's outcome never stops the next; and
neither the answer nor the audit subject holds guide or category text. The two inner
handlers are fakes that change what tune reads next, so a repeat sees the first call's
writes. The writes themselves are checked live, in the integration test.
"""

from __future__ import annotations

import json
from typing import Any, get_args

import pydantic
import pytest

from server.core.errors import OverloadedError, PreconditionFailedError
from server.identity.api.models_namespace_catalog import NamespaceRegisterCategoryOutput
from server.identity.api.models_namespace_guide import NamespaceGuideSetOutput
from server.identity.api.models_namespace_tune import (
    NamespaceTuneApplyInput,
    NamespaceTuneInput,
    TuneApplyProposal,
    TuneTarget,
)
from server.identity.app import namespace_tune as tune
from server.identity.app import namespace_tune_apply as apply
from server.operations.registry import OPERATIONS_BY_NAME
from tests.unit.test_namespace_tune import World, _guide

_FOUR_READS = ["tags", "categories", "guide", "key_prefixes"]


class Writes:
    """The two inner handlers over the `World`: a write changes what the next read
    answers, as the stored guide and categories would."""

    def __init__(self, world: World) -> None:
        self.world = world
        # Each inner call, as (op, the name or the expected revision).
        self.calls: list[tuple[str, Any]] = []
        # An error a category's next write raises, by name, once.
        self.raise_once: dict[str, Exception] = {}
        self.embedded = True

    async def guide_set(self, inp: Any) -> NamespaceGuideSetOutput:
        self.calls.append(("namespace.guide_set", inp.expected_revision))
        guide = self.world.guide
        current = int(guide.revision)
        if guide.found and guide.content == inp.content:
            return NamespaceGuideSetOutput(written=False, revision=current)
        if inp.expected_revision != current:
            return NamespaceGuideSetOutput(
                written=False, conflict=True, revision=current, current=guide
            )
        self.world.guide = _guide(found=True, revision=current + 1, content=inp.content)
        return NamespaceGuideSetOutput(written=True, revision=current + 1)

    async def register_category(self, inp: Any) -> NamespaceRegisterCategoryOutput:
        self.calls.append(("namespace.register_category", inp.name))
        assert inp.if_match_sha256 == "absent"
        if inp.name in self.raise_once:
            raise self.raise_once.pop(inp.name)
        if inp.name in self.world.categories:
            return NamespaceRegisterCategoryOutput(
                category_id="c" * 32, embedded=True, written=False
            )
        self.world.categories.append(inp.name)
        return NamespaceRegisterCategoryOutput(
            category_id="c" * 32, embedded=self.embedded, written=True
        )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    w = World()
    w.install(monkeypatch)
    return w


@pytest.fixture
def writes(world: World, monkeypatch: pytest.MonkeyPatch) -> Writes:
    w = Writes(world)
    monkeypatch.setattr(apply, "handle_namespace_guide_set", w.guide_set)
    monkeypatch.setattr(apply, "handle_namespace_register_category", w.register_category)
    return w


async def _drafts(**kw: Any) -> dict[str, list[dict[str, Any]]]:
    """What `namespace.tune` answers now, as the proposals a client sends back, by target."""
    out = await tune.handle_namespace_tune(NamespaceTuneInput(org="o", namespace="ns", **kw))
    by_target: dict[str, list[dict[str, Any]]] = {}
    for p in out.proposals:
        by_target.setdefault(p.target, []).append(
            {"target": p.target, "id": p.id, "current_revision": p.current_revision}
        )
    return by_target


async def _send(proposals: list[dict[str, Any]], **kw: Any) -> Any:
    return await apply.handle_namespace_tune_apply(
        NamespaceTuneApplyInput(org="o", namespace="ns", proposals=proposals, **kw)
    )


def _statuses(out: Any) -> list[str]:
    return [r.status for r in out.results]


def test_a_proposal_has_no_field_for_a_value() -> None:
    """A field that carries a value or an argument, or an unknown key that is accepted,
    would let a caller send a plan wider than the one a person reviewed."""
    assert set(TuneApplyProposal.model_fields) == {"target", "id", "current_revision"}
    named = {"target": "namespace.guide", "id": "0" * 16}
    for extra in ({"proposed": "x"}, {"args": {"content": "x"}}, {"apply": {}}, {"value": 1}):
        with pytest.raises(pydantic.ValidationError, match="extra_forbidden|Extra inputs"):
            TuneApplyProposal(**named, **extra)
        with pytest.raises(pydantic.ValidationError):
            NamespaceTuneApplyInput(org="o", namespace="ns", proposals=[{**named, **extra}])
    # An id is the 16 hex characters a draft carries, nothing longer.
    with pytest.raises(pydantic.ValidationError):
        TuneApplyProposal(target="namespace.guide", id="0" * 16 + "; x")


def test_an_id_sent_twice_is_a_422() -> None:
    """The transport answers a model's validation error as a 422, before the handler."""
    twice = [{"target": "namespace.guide", "id": "a" * 16}] * 2
    with pytest.raises(pydantic.ValidationError, match="named twice"):
        NamespaceTuneApplyInput(org="o", namespace="ns", proposals=twice)
    for proposals in ([], [{"target": "namespace.guide", "id": f"{n:016x}"} for n in range(21)]):
        with pytest.raises(pydantic.ValidationError):
            NamespaceTuneApplyInput(org="o", namespace="ns", proposals=proposals)


def test_the_ops_role_is_at_least_that_of_every_op_it_calls() -> None:
    """An op below the role of a write it makes would let its caller write what the
    write's own op refuses them."""
    op = OPERATIONS_BY_NAME["namespace.tune_apply"]
    assert set(apply.INNER_OPS) == {"namespace.guide", "namespace.category"}
    for inner in apply.INNER_OPS.values():
        assert op.required_role >= OPERATIONS_BY_NAME[inner].required_role, inner
    assert op.audit and op.idempotent and not op.read_only and op.maturity == "experimental"
    assert op.audit_subject is apply.audit_subject


@pytest.mark.asyncio
async def test_selected_drafts_are_written_through_their_own_handlers(
    world: World, writes: Writes
) -> None:
    drafts = await _drafts()
    out = await _send(drafts["namespace.category"] + drafts["namespace.guide"])
    assert _statuses(out) == ["applied", "applied"]
    assert writes.calls == [("namespace.register_category", "billing"), ("namespace.guide_set", 0)]
    category, guide = out.results
    assert (category.revision, category.undo, category.code) == (None, None, "")
    assert category.detail == "Corrected by registering the category again; it is not removed."
    # The undo names the revision to restore (0: there was no guide) and the one to expect.
    assert guide.revision == 1 and guide.undo is not None
    assert guide.undo.model_dump() == {
        "op": "namespace.guide_set",
        "restore_revision": 0,
        "expected_revision": 1,
    }
    assert (out.applied, out.noop, out.refused, out.not_proposed, out.failed) == (2, 0, 0, 0, 0)


@pytest.mark.asyncio
async def test_an_unembedded_category_says_when_search_finds_it(
    world: World, writes: Writes
) -> None:
    writes.embedded = False
    out = await _send((await _drafts())["namespace.category"])
    assert out.results[0].detail == (
        "Corrected by registering the category again; it is not removed. "
        "Category search finds it once it is embedded."
    )


@pytest.mark.asyncio
async def test_an_id_no_longer_proposed_writes_nothing(world: World, writes: Writes) -> None:
    """A draft the server would not propose now is not written, whatever the caller read."""
    drafts = await _drafts()
    # The category was registered after the drafts were read.
    world.categories.append("billing")
    never = {"target": "namespace.category", "id": "0" * 16}
    out = await _send([*drafts["namespace.category"], never, *drafts["namespace.guide"]])
    assert _statuses(out) == ["not_proposed", "not_proposed", "applied"]
    assert out.results[0].detail == (
        "No draft of this target has this id now; read the drafts again."
    )
    # The guide's write landed; no category write was made.
    assert writes.calls == [("namespace.guide_set", 0)]
    assert (out.not_proposed, out.applied) == (2, 1)
    # A guide draft's id names no category draft.
    world.categories.clear()
    as_category = {**(await _drafts())["namespace.category"][0], "target": "namespace.guide"}
    assert _statuses(await _send([as_category])) == ["not_proposed"]


@pytest.mark.asyncio
async def test_a_changed_guide_is_not_proposed(world: World, writes: Writes) -> None:
    """A guide written since the drafts were read gives another draft: the reviewed one
    is not applied over it."""
    world.guide = _guide(found=True, revision=4, content="# ns\n\nKeys: `billing/<id>`.")
    drafts = await _drafts()
    world.guide = _guide(found=True, revision=5, content="# ns\n\nRewritten by a person.")
    out = await _send(drafts["namespace.guide"] + drafts["namespace.category"])
    assert _statuses(out) == ["not_proposed", "applied"]
    assert writes.calls == [("namespace.register_category", "billing")]
    assert world.guide.revision == 5


@pytest.mark.asyncio
async def test_a_guide_at_a_newer_revision_with_the_same_text_is_refused(
    world: World, writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A guide changed and changed back holds the reviewed text at a revision the
    reviewer did not read: the id still matches, the revision does not."""
    content = "# ns\n\nKeys: `billing/<id>`."
    world.guide = _guide(found=True, revision=4, content=content)
    drafts = await _drafts()
    world.guide = _guide(found=True, revision=6, content=content)
    out = await _send(drafts["namespace.guide"] + drafts["namespace.category"])
    assert _statuses(out) == ["refused", "applied"]
    guide = out.results[0]
    assert guide.code == "PRECONDITION_FAILED" and guide.undo is None
    assert guide.detail == (
        "The guide is at another revision than the draft was read at; read the drafts again."
    )
    # The category's write landed; the guide's was never made.
    assert writes.calls == [("namespace.register_category", "billing")]
    assert world.guide.revision == 6

    # The guide moved between this call's read and its write: the write's own guard.
    drafts = await _drafts()

    async def moved(inp: Any) -> NamespaceGuideSetOutput:
        return NamespaceGuideSetOutput(written=False, conflict=True, revision=7, current=None)

    monkeypatch.setattr(apply, "handle_namespace_guide_set", moved)
    (late,) = (await _send(drafts["namespace.guide"])).results
    assert (late.status, late.code, late.revision) == ("refused", "PRECONDITION_FAILED", 7)


@pytest.mark.asyncio
async def test_a_category_sent_with_a_revision_is_refused(world: World, writes: Writes) -> None:
    (category,) = (await _drafts())["namespace.category"]
    out = await _send([{**category, "current_revision": 3}])
    assert _statuses(out) == ["refused"] and out.results[0].code == "PRECONDITION_FAILED"
    assert writes.calls == []


@pytest.mark.asyncio
async def test_a_setting_proposal_is_not_applicable_and_computes_nothing(
    world: World, writes: Writes
) -> None:
    """A read made for a target this op never applies would be the start of applying it."""
    targets = [
        "extraction_instructions.request",
        "namespace.ontology",
        "settings.knowledge_chunking",
        "settings.document_extractors_json",
    ]
    out = await _send([{"target": t, "id": f"{n:016x}"} for n, t in enumerate(targets)])
    assert _statuses(out) == ["not_applicable"] * 4 and out.not_applicable == 4
    assert [r.detail for r in out.results] == [
        "Not applied here: each writer sends these instructions with its own extraction requests.",
        "Not applied here: an admin of the namespace accepts or rejects it with "
        "namespace.register_ontology, the draft's own write.",
        "Not applied here: a platform admin changes this deployment setting on the settings route.",
        "Not applied here: this deployment setting is read at startup and is changed in the "
        "deployment's environment.",
    ]
    assert world.reads == [] and writes.calls == []
    # Every target the drafts can carry is applied here or says where it is applied.
    assert set(get_args(TuneTarget)) == set(apply.INNER_OPS) | set(apply._NOT_APPLIED_HERE)


@pytest.mark.asyncio
async def test_a_section_that_could_not_be_read_answers_failed_not_not_proposed(
    world: World, writes: Writes
) -> None:
    """`not_proposed` for a section that was never read would tell the caller the draft
    is gone when nothing is known about it."""
    drafts = await _drafts()
    both = drafts["namespace.category"] + drafts["namespace.guide"]
    # With no guide, the drafted guide lists the tags: both targets need them.
    world.fail = {"tags"}
    out = await _send(both)
    assert _statuses(out) == ["failed", "failed"] and out.failed == 2
    assert [(r.detail, r.code) for r in out.results] == [("tags: RuntimeError", "")] * 2
    assert writes.calls == []

    world.fail = {"categories"}
    out = await _send(both)
    assert _statuses(out) == ["failed", "applied"]
    assert out.results[0].detail == "categories: RuntimeError"

    world.guide = _guide(found=True, revision=4, content="# ns\n\nKeys: `billing/<id>`.")
    drafts = await _drafts()
    for read in ("guide", "key_prefixes"):
        world.fail = {read}
        out = await _send(drafts["namespace.guide"])
        assert [(r.status, r.detail) for r in out.results] == [("failed", f"{read}: RuntimeError")]
    assert world.guide.revision == 4


@pytest.mark.asyncio
async def test_an_unpublished_projection_fails_the_call_before_any_read_or_write(
    world: World, writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres memory authority a projection that is behind fails the whole
    call: drafts computed from rows ClickHouse does not hold yet are never applied."""
    from server.memory.app.pg_admission import ProjectionBehindError
    from server.memory.app.search import pg_validation

    drafts = await _drafts()

    async def behind(*_: object) -> bool:
        raise ProjectionBehindError()

    monkeypatch.setattr(pg_validation, "admit", behind)
    world.reads.clear()
    with pytest.raises(ProjectionBehindError):
        await _send(drafts["namespace.category"] + drafts["namespace.guide"])
    assert world.reads == [] and writes.calls == []


@pytest.mark.asyncio
async def test_a_draft_previewed_with_another_min_rows_applies_when_the_call_names_it(
    world: World, writes: Writes
) -> None:
    """The drafts are computed with the values the call names: a draft read at another
    threshold is proposed again only at that threshold."""
    world.categories = ["billing"]
    (rare,) = (await _drafts(min_rows=2))["namespace.category"]
    assert not (await _drafts()).get("namespace.category")
    assert _statuses(await _send([rare])) == ["not_proposed"]
    assert writes.calls == []
    assert _statuses(await _send([rare], min_rows=2)) == ["applied"]
    assert writes.calls == [("namespace.register_category", "rare")]
    # The cap on category drafts is the call's too.
    world.categories = ["billing"]
    assert _statuses(await _send([rare], min_rows=2, max_category_proposals=0)) == ["not_proposed"]


@pytest.mark.asyncio
async def test_one_failing_proposal_does_not_stop_the_next(
    world: World, writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each proposal gets its own status: a write that raises, is overloaded or is
    refused by its guard leaves the ones after it applied."""
    from server.core.logging_config import request_id_var

    world.tags = [("billing", 12), ("ops", 11), ("sre", 10), ("urgent", 9)]
    drafts = await _drafts()
    assert len(drafts["namespace.category"]) == 4
    writes.raise_once = {
        "billing": RuntimeError("INSERT INTO loom.categories VALUES ('stored text')"),
        "ops": OverloadedError("another registration of this category is being saved"),
        "sre": PreconditionFailedError("category 'sre' is already registered"),
    }
    token = request_id_var.set("req-1")
    try:
        out = await _send(drafts["namespace.category"] + drafts["namespace.guide"])
    finally:
        request_id_var.reset(token)
    assert _statuses(out) == ["failed", "failed", "refused", "applied", "applied"]
    raised, overloaded, refused = out.results[:3]
    # An error that is not Loom's shows its kind and the request id, never its text.
    assert raised.detail == "RuntimeError: see the server log, request_id=req-1"
    assert raised.code == ""
    assert overloaded.code == "OVERLOADED"
    assert overloaded.detail == ("OVERLOADED: another registration of this category is being saved")
    assert refused.code == "PRECONDITION_FAILED" and "sre" not in refused.detail
    assert (out.failed, out.refused, out.applied) == (2, 1, 2)
    assert world.categories == ["urgent"] and world.guide.revision == 1


@pytest.mark.asyncio
async def test_an_http_refusal_shows_its_code_and_message_or_its_status_alone(
    world: World, writes: Writes
) -> None:
    """A `{code, message}` detail is written for the caller; a detail of any other shape
    can hold anything, so only the status is shown."""
    from fastapi import HTTPException

    world.tags = [("billing", 12), ("ops", 11)]
    writes.raise_once = {
        "billing": HTTPException(503, detail={"code": "BUSY", "message": "retry shortly"}),
        "ops": HTTPException(500, detail="INSERT INTO loom.categories failed"),
    }
    out = await _send((await _drafts())["namespace.category"])
    assert [(r.status, r.code, r.detail) for r in out.results] == [
        ("failed", "BUSY", "BUSY: retry shortly"),
        ("failed", "500", "500"),
    ]


@pytest.mark.asyncio
async def test_a_repeat_after_the_second_of_three_writes_failed_applies_only_that_one(
    world: World, writes: Writes
) -> None:
    """Nothing is rolled back and nothing is written twice: a repeat of the same
    proposals finds the applied drafts no longer proposed and applies the one that
    failed."""
    world.tags = [("billing", 12), ("urgent", 9)]
    drafts = await _drafts()
    proposals = drafts["namespace.category"] + drafts["namespace.guide"]
    assert [p["target"] for p in proposals] == [
        "namespace.category",
        "namespace.category",
        "namespace.guide",
    ]
    writes.raise_once = {"urgent": RuntimeError("the insert failed")}
    assert _statuses(await _send(proposals)) == ["applied", "failed", "applied"]
    assert world.categories == ["billing"] and world.guide.revision == 1

    writes.calls.clear()
    repeat = await _send(proposals)
    assert _statuses(repeat) == ["not_proposed", "applied", "not_proposed"]
    assert writes.calls == [("namespace.register_category", "urgent")]
    assert world.categories == ["billing", "urgent"] and world.guide.revision == 1

    writes.calls.clear()
    assert _statuses(await _send(proposals)) == ["not_proposed"] * 3
    assert writes.calls == []


@pytest.mark.asyncio
async def test_a_write_that_finds_its_value_in_place_is_a_noop(
    world: World, writes: Writes, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two calls that computed the same drafts: the second one's writes find the first
    one's values and write nothing."""
    drafts = await _drafts()
    proposals = drafts["namespace.category"] + drafts["namespace.guide"]

    async def after_another_call(run: Any, **kw: Any) -> Any:
        computed = await tune.guide_and_category_drafts(run, **kw)
        # Another call applies the same drafts between this call's reads and its writes.
        world.categories.append("billing")
        world.guide = _guide(found=True, revision=1, content=computed.guide.proposed)
        return computed

    monkeypatch.setattr(apply, "guide_and_category_drafts", after_another_call)
    out = await _send(proposals)
    assert _statuses(out) == ["noop", "noop"] and out.noop == 2
    assert [(r.revision, r.undo) for r in out.results] == [(None, None), (1, None)]
    assert world.categories == ["billing"] and world.guide.revision == 1


@pytest.mark.asyncio
async def test_the_answer_and_the_audit_subject_hold_no_guide_or_category_text(
    world: World, writes: Writes
) -> None:
    """The answer is kept for a day for replays and the audit row for longer: a guide's
    text, a category's name or description, or a drafted value in either would outlive
    the reader's right to it."""
    world.guide = _guide(found=True, revision=4, content="# ns\n\nSECRETGUIDE `zebraprefix/`.")
    world.prefixes = [("zebraprefix", 9), ("quaggaprefix", 7)]
    world.tags = [("okapitag", 12), ("tapirtag", 11), ("gnutag", 10)]
    drafts = await _drafts()
    writes.raise_once = {
        "tapirtag": PreconditionFailedError("category 'tapirtag' is already registered"),
        "gnutag": RuntimeError("tapirtag gnutag SECRETGUIDE"),
    }
    stale = {"target": "namespace.guide", "id": "f" * 16, "current_revision": 4}
    inp = NamespaceTuneApplyInput(
        org="o",
        namespace="ns",
        proposals=[*drafts["namespace.category"], *drafts["namespace.guide"], stale],
    )
    out = await apply.handle_namespace_tune_apply(inp)
    assert _statuses(out) == ["applied", "refused", "failed", "applied", "not_proposed"]
    response = out.model_dump(mode="json")
    subject = apply.audit_subject(inp, response)
    for text in (json.dumps(response), json.dumps(subject)):
        for held in ("SECRETGUIDE", "zebraprefix", "quaggaprefix", "okapitag", "tapirtag"):
            assert held not in text, held
        assert "gnutag" not in text and "Memories tagged" not in text
    assert subject == {
        "org": "o",
        "namespace": "ns",
        "min_rows": 5,
        "max_category_proposals": 5,
        "proposals": [
            {"target": r.target, "id": r.id, "status": r.status, "revision": r.revision}
            for r in out.results
        ],
    }
    assert [p["revision"] for p in subject["proposals"]] == [None, None, None, 5, None]
    # Every field of a result is one of these: none can carry a value.
    assert set(response["results"][0]) == {
        "id",
        "target",
        "status",
        "code",
        "detail",
        "revision",
        "undo",
    }


@pytest.mark.asyncio
async def test_the_drafts_apply_computes_have_the_ids_and_arguments_tune_answers(
    world: World,
) -> None:
    """A draft computed without its evidence under another id, revision or argument than
    the one `namespace.tune` answered could never be applied, or would write something
    nobody reviewed."""
    for guide in (
        _guide(found=False, revision=0, content=""),
        _guide(found=True, revision=4, content="# ns\n\nKeys: `billing/<id>`."),
    ):
        world.guide = guide
        world.tags = [("billing", 12), ("urgent", 9), ("rare", 2)]
        inp = NamespaceTuneInput(org="o", namespace="ns")
        shown = await tune.handle_namespace_tune(inp)
        with_evidence = [
            p for p in shown.proposals if p.target in ("namespace.category", "namespace.guide")
        ]
        assert len(with_evidence) == 3
        assert "cited" in world.reads and "spellings" in world.reads

        world.reads.clear()
        computed = await tune.guide_and_category_drafts(
            tune.TuneRun(inp), evidence=False, agents=[], agents_total=None
        )
        assert world.reads == _FOUR_READS
        assert computed.guide is not None and computed.unread == {}
        without = [*computed.categories, computed.guide]
        assert [(p.id, p.target, p.current_revision, p.apply) for p in without] == [
            (p.id, p.target, p.current_revision, p.apply) for p in with_evidence
        ]
        world.reads.clear()


@pytest.mark.asyncio
async def test_a_call_makes_the_four_reads_once_whatever_it_applies(
    world: World, writes: Writes
) -> None:
    """The drafts are computed once per call and before the first write."""
    world.tags = [("billing", 12), ("urgent", 9)]
    drafts = await _drafts()
    world.reads.clear()
    out = await _send(drafts["namespace.category"] + drafts["namespace.guide"])
    assert _statuses(out) == ["applied"] * 3
    assert world.reads == _FOUR_READS
