"""memory.consolidate_apply writes a previewed cluster as previewed, with no model call,
and only while its hash verifies and every member is still the candidate that was read.

ClickHouse-free: the stub client, model and embedder of the consolidation handler's
tests, with reads that follow the rows the stub client was sent.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest
from loom.cli_memory import CLAIM_HELD

from server.core import org_quota
from server.core.ch_params import FIELD_BYTES, fits
from server.core.errors import OverloadedError
from server.core.hashing import sha256_value
from server.memory.api.models_admin import (
    MemoryConsolidateApplyInput,
    MemoryConsolidateApplyOutput,
)
from server.memory.app import consolidate, consolidate_apply
from server.memory.app.consolidate import handle_memory_consolidate
from server.memory.app.consolidate_apply import (
    apply_audit_subject,
    handle_memory_consolidate_apply,
)
from server.memory.domain.consolidate_hash import cluster_hash
from server.memory.domain.delete_marks import set_aside_trace
from server.memory.store import MemoryRow
from tests.unit.clock_fake import ManualClock
from tests.unit.test_memory_consolidate_handler import (
    _CH,
    _FOOD_ID,
    _LLM,
    _NAME_ID,
    _dog_and_cat_rows,
    _Emb,
    _existing,
    _input,
    _PerCluster,
    _two_row_cluster,
    _wire,
    retiring_seen,
)

pytestmark = pytest.mark.usefixtures("no_blacklisted_values")

_SUMMARY = "Bowie eats Acana kibble."
_DOG = json.dumps({"canonical_key": "dog", "canonical_value": _SUMMARY})


class _Counted(_Emb):
    def __init__(self) -> None:
        self.calls = 0

    async def embed_many(self, texts: list[str]) -> list[list[float]]:
        self.calls += 1
        return await super().embed_many(texts)


class _World:
    """The stub client with reads that follow what it was sent: the head of a key or an
    id is the newest row inserted there, else the row the test started with."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        rows: list[dict[str, Any]],
        *,
        summaries: frozenset[str] = frozenset(),
    ) -> None:
        """`summaries`: the ids of the rows an earlier consolidation wrote."""
        self.ch = _CH(rows)
        self.embedder = _Counted()
        self.start = {
            str(r["memory_id"]): _existing(str(r["memory_id"]), str(r["memory_key"])).model_copy(
                update={
                    "content_sha256": r["content_sha256"],
                    "source_trace": "memory.consolidate" if r["memory_id"] in summaries else "",
                }
            )
            for r in rows
        }
        self.held = True
        self.claims: list[tuple[str, float]] = []
        self.id_reads: list[list[str]] = []  # the ids of each read of members by id
        self.monkeypatch = monkeypatch

    def wire(self, llm: _LLM, *, guard: bool = False) -> None:
        import server.embedding as embmod

        patch = self.monkeypatch
        _wire(patch, self.ch, llm, guard=guard)
        patch.setattr(embmod, "get_embedder", lambda: self.embedder)
        patch.setattr("server.memory.store.get_by_key", self._get_by_key)
        patch.setattr("server.memory.store.heads_by_ids", self._heads_by_ids)
        patch.setattr("server.memory.store.tombstone_embeddings_for_key", _no_search_rows)
        patch.setattr(consolidate_apply.leases, "holding", self._holding)

    def no_model(self) -> None:
        """From here a model call fails the test."""

        def _asked() -> Any:
            raise AssertionError("the merge model was asked")

        self.monkeypatch.setattr("server.llm.client.get_llm_client", _asked)

    @asynccontextmanager
    async def _holding(self, name: str, *, ttl_s: float, **_: Any) -> AsyncIterator[bool]:
        self.claims.append((name, ttl_s))
        yield self.held

    def memory_rows(self) -> list[dict[str, Any]]:
        return [r for table, rows in self.ch.inserts if table == "loom.memory" for r in rows]

    def summaries(self) -> list[dict[str, Any]]:
        return [r for r in self.memory_rows() if r["tombstoned_at"] is None]

    def tombstoned(self) -> list[str]:
        return sorted(r["memory_key"] for r in self.memory_rows() if r["tombstoned_at"])

    def runs(self) -> list[dict[str, Any]]:
        return [
            r for table, rows in self.ch.inserts if table == "loom.consolidation_runs" for r in rows
        ]

    def _newest(self, **match: str) -> MemoryRow | None:
        sent = [r for r in self.memory_rows() if all(str(r[col]) == v for col, v in match.items())]
        if not sent:
            return None
        row = max(sent, key=lambda r: int(r["version"]))
        return _existing(str(row["memory_id"]), str(row["memory_key"])).model_copy(
            update={
                "content_sha256": row["content_sha256"],
                "source_trace": row["source_trace"],
                "tombstoned_at": row["tombstoned_at"],
                "version": row["version"],
            }
        )

    async def _get_by_key(
        self, identity: Any, *, memory_key: str, include_tombstoned: bool = False, **_: Any
    ) -> MemoryRow | None:
        head = self._newest(memory_key=memory_key, session_id="-")
        if head is None:
            head = next((h for h in self.start.values() if h.memory_key == memory_key), None)
        if head is not None and head.tombstoned_at is not None and not include_tombstoned:
            return None
        return head

    async def _heads_by_ids(
        self, org: str, namespace: str, memory_ids: list[str], *, strong: bool = False
    ) -> dict[str, MemoryRow]:
        assert strong  # a member retired a moment ago must not read as live
        self.id_reads.append(list(memory_ids))
        heads = {i: self._newest(memory_id=i) or self.start.get(i) for i in memory_ids}
        return {i: h for i, h in heads.items() if h is not None and h.tombstoned_at is None}

    def settle(self) -> None:
        """The candidate read after the writes sent so far: a tombstoned row is gone, and
        a row a summary was written over holds the summary's hash."""
        kept = []
        for row in self.ch.rows:
            head = self._newest(memory_id=str(row["memory_id"]))
            if head is None:
                kept.append(row)
            elif head.tombstoned_at is None:
                kept.append({**row, "content_sha256": head.content_sha256})
        self.ch.rows[:] = kept


async def _no_search_rows(*_a: Any, **_k: Any) -> int:
    return 0


async def _previewed(world: _World, llm: _LLM, *, guard: bool = False) -> list[dict[str, Any]]:
    """The clusters a dry run answers, as a client holds them; no model from here on."""
    world.wire(llm, guard=guard)
    out = await handle_memory_consolidate(_input(dry_run=True))
    world.no_model()
    assert world.ch.inserts == []
    return [c.model_dump() for c in out.consolidated]


async def _apply(clusters: list[dict[str, Any]], **identity: str) -> MemoryConsolidateApplyOutput:
    base = {"org": "o", "namespace": "n", "agent": "a", "user_id": "u", **identity}
    return await handle_memory_consolidate_apply(
        MemoryConsolidateApplyInput(**base, clusters=clusters)
    )


def _outcomes(out: MemoryConsolidateApplyOutput) -> list[tuple[str, str]]:
    return [(c.status, c.reason) for c in out.clusters]


@pytest.mark.asyncio
async def test_applying_a_previewed_cluster_calls_no_model_and_embeds_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the apply asks the merge model, embeds the summary more or less than
    # once, or records a run that names a model or counts a token.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    out = await _apply([cluster])
    (answer,) = out.clusters
    assert (answer.status, answer.reason, answer.canonical_key) == ("applied", "", "dog")
    assert answer.cluster_hash == cluster["cluster_hash"]
    assert sorted(answer.retired_keys) == ["dog_food", "dog_name"]
    assert world.embedder.calls == 1
    (summary,) = world.summaries()
    assert (summary["memory_key"], summary["value"], summary["source_trace"]) == (
        "dog",
        _SUMMARY,
        "memory.consolidate",
    )
    assert (summary["source_class"], summary["session_id"]) == ("derived", "-")
    assert world.tombstoned() == ["dog_food", "dog_name"]
    (run,) = world.runs()
    assert (run["llm_provider"], run["llm_model"], run["tokens_in"], run["tokens_out"]) == (
        "",
        "",
        0,
        0,
    )
    assert (run["status"], run["failure_reason"], run["output_memory_key"]) == (
        "written",
        "",
        "dog",
    )
    assert sorted(run["source_memory_ids"]) == [_NAME_ID, _FOOD_ID]
    assert run["output_memory_id"] == summary["memory_id"]
    assert run["source_memory_keys"] == ["dog_name", "dog_food"]  # oldest first
    assert world.claims == [('consolidate-apply:["o", "n", "a", "u"]', 120)]


@pytest.mark.parametrize("altered", ["canonical_value", "canonical_key", "member"])
@pytest.mark.asyncio
async def test_a_text_the_caller_altered_is_skipped_as_changed(
    monkeypatch: pytest.MonkeyPatch, altered: str
) -> None:
    # Fails when a text, a key or a member list the model did not answer is written
    # under the model's name.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    if altered == "member":
        cluster["members"][0]["memory_key"] = "cat_name"
    else:
        cluster[altered] += " and more"
    reads = len(world.ch.reads)
    out = await _apply([cluster])
    assert _outcomes(out) == [("skipped", "changed")]
    assert world.ch.inserts == [] and len(world.ch.reads) == reads and world.embedder.calls == 0


@pytest.mark.parametrize("part", ["namespace", "agent", "user_id"])
@pytest.mark.asyncio
async def test_a_hash_made_for_another_identity_is_skipped_as_changed(
    monkeypatch: pytest.MonkeyPatch, part: str
) -> None:
    # Fails when a cluster previewed under one identity is applied under another: the
    # answer is the one an edited member gets, and no row of the other identity is read.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    reads = len(world.ch.reads)
    out = await _apply([cluster], **{part: "other"})
    assert _outcomes(out) == [("skipped", "changed")]
    assert world.ch.inserts == [] and len(world.ch.reads) == reads


@pytest.mark.parametrize("left", ["edited", "out of the read", "reads as high"])
@pytest.mark.asyncio
async def test_a_member_that_left_the_candidates_skips_the_cluster_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch, left: str
) -> None:
    # Fails when a summary is written beside a member that is live and no longer the
    # row that was previewed. The candidate statement keeps a deleted, pinned, locked,
    # under-review or `high` row out of its answer: here such a row is out of the read.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    food = world.ch.rows[0]
    if left == "edited":
        food["content_sha256"] = "b" * 64
    elif left == "reads as high":
        food["value"] = "deploy token:\nghp_" + "a" * 36
    else:
        world.ch.rows[:] = world.ch.rows[1:]
    out = await _apply([cluster])
    assert _outcomes(out) == [("skipped", "changed")]
    assert (out.clusters[0].canonical_key, out.clusters[0].retired_keys) == ("", [])
    assert world.ch.inserts == [] and world.embedder.calls == 0


@pytest.mark.asyncio
async def test_a_merge_that_drops_a_fact_is_skipped_as_unsafe_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the merge guard is not run again at the write: the hash here is valid
    # for a text that drops the date one member states.
    rows = _two_row_cluster()
    rows[0]["value"] = "Bowie eats 120 g of Acana kibble."
    rows[1]["value"] = "Bowie was born on 2019-04-02."
    world = _World(monkeypatch, rows)
    world.wire(_LLM(_DOG), guard=True)
    world.no_model()
    members = [
        {"memory_key": r["memory_key"], "memory_id": r["memory_id"], "content_sha256": "a" * 64}
        for r in rows
    ]
    lossy = {
        "canonical_key": "dog",
        "canonical_value": "Bowie eats 120 g of Acana kibble.",
        "members": members,
        "cluster_hash": cluster_hash(
            consolidate._hash_key(),
            org="o",
            namespace="n",
            agent="a",
            user_id="u",
            members=[(m["memory_id"], m["memory_key"], m["content_sha256"]) for m in members],
            canonical_key="dog",
            canonical_value="Bowie eats 120 g of Acana kibble.",
        ),
    }
    out = await _apply([lossy])
    assert _outcomes(out) == [("skipped", "unsafe_merge")]
    assert world.ch.inserts == [] and world.embedder.calls == 0


@pytest.mark.asyncio
async def test_a_replay_says_already_applied_and_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a resend writes a second summary, a tombstone or a run.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    assert _outcomes(await _apply([cluster])) == [("applied", "")]
    world.settle()
    sent = len(world.ch.inserts)
    assert sent > 0  # the first call's rows are there to be written twice
    out = await _apply([cluster])
    assert _outcomes(out) == [("already_applied", "")]
    assert (out.clusters[0].canonical_key, out.clusters[0].retired_keys) == ("dog", [])
    assert len(world.ch.inserts) == sent and world.embedder.calls == 1
    # The members that are gone are read in one read, not one for each.
    assert [sorted(ids) for ids in world.id_reads] == [[_NAME_ID, _FOOD_ID]]


@pytest.mark.asyncio
async def test_a_replay_over_a_summary_set_aside_since_says_already_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A set-aside keeps the summary's text and stores its trace behind a prefix.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    assert _outcomes(await _apply([cluster])) == [("applied", "")]
    world.settle()
    (summary,) = world.summaries()
    summary["source_trace"] = set_aside_trace(summary["source_trace"])
    sent = len(world.ch.inserts)
    assert _outcomes(await _apply([cluster])) == [("already_applied", "")]
    assert len(world.ch.inserts) == sent


@pytest.mark.asyncio
async def test_a_replay_after_an_interrupted_retirement_retires_the_rest_and_writes_no_second_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the resend of a call cut off after its summary writes a second
    # summary, or leaves a member live beside the first.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    retire = consolidate._retire_merged

    async def _cut_off(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the process ended")

    monkeypatch.setattr(consolidate, "_retire_merged", _cut_off)
    with pytest.raises(RuntimeError):
        await _apply([cluster])
    assert [r["memory_key"] for r in world.summaries()] == ["dog"] and world.tombstoned() == []

    monkeypatch.setattr(consolidate, "_retire_merged", retire)
    out = await _apply([cluster])
    (answer,) = out.clusters
    assert (answer.status, answer.reason, answer.canonical_key) == ("applied", "", "dog")
    assert sorted(answer.retired_keys) == ["dog_food", "dog_name"]
    assert [r["memory_key"] for r in world.summaries()] == ["dog"]
    assert world.tombstoned() == ["dog_food", "dog_name"]
    assert world.embedder.calls == 1
    (run,) = world.runs()
    assert (run["status"], run["llm_model"], run["output_memory_key"]) == ("written", "", "dog")
    assert sorted(run["source_memory_ids"]) == [_NAME_ID, _FOOD_ID]
    assert run["output_memory_id"] == world.summaries()[0]["memory_id"]


@pytest.mark.asyncio
async def test_a_replay_with_a_member_rewritten_since_is_changed_and_retires_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the resend of a cut-off call retires a member that holds other text
    # than the summary was built from.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))

    async def _cut_off(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("the process ended")

    retire = consolidate._retire_merged
    monkeypatch.setattr(consolidate, "_retire_merged", _cut_off)
    with pytest.raises(RuntimeError):
        await _apply([cluster])
    monkeypatch.setattr(consolidate, "_retire_merged", retire)
    world.ch.rows[0]["content_sha256"] = "b" * 64
    sent = len(world.ch.inserts)
    assert _outcomes(await _apply([cluster])) == [("skipped", "changed")]
    assert len(world.ch.inserts) == sent


@pytest.mark.asyncio
async def test_a_summary_written_over_a_members_key_replays_as_already_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when the member that holds the summary is read as a member that changed.
    world = _World(monkeypatch, _two_row_cluster())
    answer = json.dumps({"canonical_key": "dog_food", "canonical_value": _SUMMARY})
    (cluster,) = await _previewed(world, _LLM(answer))
    first = await _apply([cluster])
    assert _outcomes(first) == [("applied", "")]
    assert (first.clusters[0].canonical_key, first.clusters[0].retired_keys) == (
        "dog_food",
        ["dog_name"],
    )
    (summary,) = world.summaries()
    assert (summary["memory_id"], summary["content_sha256"]) == (_FOOD_ID, sha256_value(_SUMMARY))
    world.settle()
    sent = len(world.ch.inserts)
    out = await _apply([cluster])
    assert _outcomes(out) == [("already_applied", "")]
    assert out.clusters[0].canonical_key == "dog_food"
    assert len(world.ch.inserts) == sent


@pytest.mark.asyncio
async def test_a_member_that_is_an_earlier_summary_holding_the_previewed_text_is_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A cluster of an earlier summary and a row that repeats it, merged into the
    # summary's own key and text. Fails when the first apply reads that member as this
    # cluster's summary already stored: the other row is retired and its tags and its
    # `derived_from` link never reach the summary.
    rows = _two_row_cluster()
    rows[0].update(value=_SUMMARY, content_sha256=sha256_value(_SUMMARY))
    world = _World(monkeypatch, rows, summaries=frozenset({_FOOD_ID}))
    answer = json.dumps({"canonical_key": "dog_food", "canonical_value": _SUMMARY})
    (cluster,) = await _previewed(world, _LLM(answer))
    first = await _apply([cluster])
    assert _outcomes(first) == [("applied", "")]
    assert (first.clusters[0].canonical_key, first.clusters[0].retired_keys) == (
        "dog_food",
        ["dog_name"],
    )
    (summary,) = world.summaries()
    assert (summary["memory_id"], summary["memory_key"]) == (_FOOD_ID, "dog_food")
    assert summary["version"] > 5 and sorted(summary["tags"]) == ["food", "pet"]
    assert world.tombstoned() == ["dog_name"] and world.embedder.calls == 1
    (run,) = world.runs()
    assert (run["source_memory_ids"], run["output_memory_id"]) == ([_NAME_ID], _FOOD_ID)
    world.settle()
    sent = len(world.ch.inserts)
    out = await _apply([cluster])
    assert _outcomes(out) == [("already_applied", "")]
    assert out.clusters[0].canonical_key == "dog_food"
    assert len(world.ch.inserts) == sent and world.embedder.calls == 1


@pytest.mark.parametrize("width", [8, 900], ids=["keys that fit", "keys past one field"])
@pytest.mark.asyncio
async def test_the_member_read_binds_the_keys_only_while_they_fit_one_field(width: int) -> None:
    # Fails when keys wider than one form field are bound whole: ClickHouse refuses the
    # parameter ("Field value too long") and the call fails, where the ids select the
    # same rows on their own.
    ids = [f"00000000-0000-0000-0000-{i:012d}" for i in range(150)]
    keys = [f"{i:03d}".ljust(width, "k") for i in range(150)]
    narrows = width * len(keys) < FIELD_BYTES
    assert fits(keys) is narrows
    ch = _CH([])
    await consolidate.candidates(
        ch, _input(), age_cutoff=datetime(2024, 1, 1), limit=len(ids), model="m", ids=ids, keys=keys
    )
    ((_, bound),) = ch.reads
    assert bound["ids"] == ids
    assert bound["keys"] == (keys if narrows else [])
    assert fits(bound["keys"]) and fits(bound["ids"])


@pytest.mark.asyncio
async def test_a_held_claim_answers_503_with_a_retry_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a second apply of the same memories runs beside the first.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    world.held = False
    reads = len(world.ch.reads)
    with pytest.raises(OverloadedError) as refused:
        await _apply([cluster])
    assert (refused.value.status_code, refused.value.extra["retry_after_s"]) == (503, 5)
    # The words `loom memory consolidate` tells a held claim from a busy server by.
    assert CLAIM_HELD in refused.value.message
    assert world.ch.inserts == [] and len(world.ch.reads) == reads


@pytest.mark.asyncio
async def test_clusters_past_the_time_bound_are_not_reached(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a cluster starts more than 30 s after the claim was asked for, where
    # its writes could outlast the claim.
    world = _World(monkeypatch, _dog_and_cat_rows())
    dog, cat = await _previewed(world, _PerCluster())
    clock = ManualClock(t=100.0)
    monkeypatch.setattr(consolidate_apply, "time", SimpleNamespace(monotonic=clock.monotonic))
    one = consolidate_apply._apply

    async def _slow(*a: Any, **k: Any) -> Any:
        answer = await one(*a, **k)
        clock.advance(30.0)
        return answer

    monkeypatch.setattr(consolidate_apply, "_apply", _slow)
    out = await _apply([dog, cat, dog])
    assert _outcomes(out) == [
        ("applied", ""),
        ("skipped", "not_reached"),
        ("skipped", "not_reached"),
    ]
    assert [c.cluster_hash for c in out.clusters] == [
        dog["cluster_hash"],
        cat["cluster_hash"],
        dog["cluster_hash"],
    ]
    assert [r["memory_key"] for r in world.summaries()] == ["dog"]


@pytest.mark.parametrize(
    ("refusal", "status", "reason", "recorded"),
    [
        ("_Blacklisted", "failed", "blacklisted", "the summary matches a blacklist pattern"),
        ("_KeyTaken", "failed", "key_taken", "no key was free for the summary"),
        ("_EmbedFailed", "failed", "embed_failed", "the summary could not be embedded"),
        ("_HeldSince", "skipped", "changed", None),
    ],
)
@pytest.mark.asyncio
async def test_a_summary_that_cannot_be_written_records_a_failed_run_and_the_next_cluster_goes_on(
    monkeypatch: pytest.MonkeyPatch, refusal: str, status: str, reason: str, recorded: str | None
) -> None:
    # Fails when one refused summary ends the call, when a failed cluster leaves no
    # run and no drop, or when a member that moved during the write is not `changed`.
    world = _World(monkeypatch, _dog_and_cat_rows())
    dog, cat = await _previewed(world, _PerCluster())
    write = consolidate._write_canonical

    async def _refused(ch: Any, input: Any, embedder: Any, cluster: Any, **k: Any) -> Any:
        if k["canonical_key"] == "dog":
            raise getattr(consolidate, refusal)("dog")
        return await write(ch, input, embedder, cluster, **k)

    dropped: list[tuple[str, str]] = []
    monkeypatch.setattr(consolidate, "_write_canonical", _refused)
    monkeypatch.setattr(
        consolidate_apply,
        "record_drop",
        lambda _org, _ns, stage, why, **_: dropped.append((stage, why)),
    )
    out = await _apply([dog, cat])
    assert _outcomes(out) == [(status, reason), ("applied", "")]
    assert [r["memory_key"] for r in world.summaries()] == ["cat"]
    failed = [r for r in world.runs() if r["status"] == "failed"]
    if recorded is None:  # a skipped cluster records no run and no drop
        assert (failed, dropped) == ([], [])
    else:
        (run,) = failed
        assert (run["failure_reason"], run["llm_model"], run["source_memory_ids"]) == (
            recorded,
            "",
            [],
        )
        assert run["source_memory_keys"] == ["dog_name", "dog_food"]
        assert dropped == [("consolidate.merge", reason)]


@pytest.mark.asyncio
async def test_a_member_kept_live_is_reported_beside_the_applied_summary(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a member the retirement left live is listed as retired.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))

    async def _one_left(*_a: Any, **_k: Any) -> Any:
        return consolidate._Retired([_FOOD_ID], ["dog_name"])

    monkeypatch.setattr(consolidate, "_retire_merged", _one_left)
    out = await _apply([cluster])
    (answer,) = out.clusters
    assert (answer.status, answer.reason) == ("applied", "members_left_live")
    assert answer.retired_keys == ["dog_food"]
    (run,) = world.runs()
    assert run["failure_reason"] == "merged rows left live: changed since the read"


@pytest.mark.asyncio
async def test_a_cluster_with_a_key_a_required_suite_covers_is_left_as_it_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Fails when a suite made required after the preview does not stop the apply.
    from server.knowledge.domain import suites
    from server.memory.app.suite_holds import Cover

    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))

    async def _cover(org: str, namespace: str, *, ch: Any) -> Cover:
        return Cover(suites.coverage([("dogs", ["dog_name"], [])]), frozenset({"dogs"}))

    monkeypatch.setattr(consolidate_apply.suite_holds, "required_cover", _cover)
    out = await _apply([cluster])
    assert _outcomes(out) == [("skipped", "checks_required")]
    assert world.ch.inserts == [] and world.embedder.calls == 0


@pytest.mark.asyncio
async def test_the_audit_subject_holds_no_memory_text(monkeypatch: pytest.MonkeyPatch) -> None:
    # The audit log outlives an erasure: a member's text or the summary's must not be
    # in its row.
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    input = MemoryConsolidateApplyInput(
        org="o", namespace="n", agent="a", user_id="u", clusters=[cluster]
    )
    out = await handle_memory_consolidate_apply(input)
    subject = apply_audit_subject(input, out.model_dump())
    assert subject == {
        "agent": "a",
        "user_id": "u",
        "clusters": [
            {
                "cluster_hash": cluster["cluster_hash"],
                "status": "applied",
                "reason": "",
                "canonical_key": "dog",
                "retired_keys": out.clusters[0].retired_keys,
            }
        ],
    }
    text = json.dumps(subject)
    assert _SUMMARY not in text and "value of dog_name" not in text


@pytest.mark.parametrize(
    "clusters",
    [
        [],
        [{"cluster_hash": "A" * 64}],
        [{"cluster_hash": "a" * 63}],
        [{"members": [{"memory_key": "k", "memory_id": _NAME_ID, "content_sha256": "a" * 64}]}],
        [{"canonical_key": ""}],
        [{"canonical_value": ""}],
        [{}] * 51,
    ],
    ids=["none", "upper hex", "short hash", "one member", "no key", "no text", "51 clusters"],
)
def test_a_request_outside_its_bounds_is_refused(clusters: list[dict[str, Any]]) -> None:
    from pydantic import ValidationError

    whole = {
        "cluster_hash": "a" * 64,
        "canonical_key": "dog",
        "canonical_value": _SUMMARY,
        "members": [
            {"memory_key": "dog_name", "memory_id": _NAME_ID, "content_sha256": "a" * 64},
            {"memory_key": "dog_food", "memory_id": _FOOD_ID, "content_sha256": "a" * 64},
        ],
    }
    with pytest.raises(ValidationError):
        MemoryConsolidateApplyInput(
            org="o", namespace="n", agent="a", clusters=[{**whole, **c} for c in clusters]
        )
    # A previewed cluster is accepted whole: the keys an apply does not read are ignored.
    sent = {**whole, "merged_keys": ["dog_name", "dog_food"], "cluster_size": 2}
    sent["members"] = [{**m, "value": "v", "value_truncated": False} for m in whole["members"]]
    accepted = MemoryConsolidateApplyInput(org="o", namespace="n", agent="a", clusters=[sent])
    assert len(accepted.clusters[0].members) == 2


@pytest.mark.asyncio
async def test_an_applied_summary_write_retires_the_two_members_it_replaces(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The applied merge's summary write is marked as retiring its two members, which the
    Postgres commit counts against the head it adds."""
    world = _World(monkeypatch, _two_row_cluster())
    (cluster,) = await _previewed(world, _LLM(_DOG))
    seen = retiring_seen(monkeypatch)
    out = await _apply([cluster])
    assert [(c.status, c.canonical_key) for c in out.clusters] == [("applied", "dog")]
    assert seen == [2] and org_quota.retiring_heads() == 0
