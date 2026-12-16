"""The statements over loom.memory_instruction_refs, and a memory's refs on memory.get."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import ch as core_ch
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters
from server.memory.app import instructions
from server.memory.domain.instruction_lines import NIL_ID
from server.memory.store import instructions as store
from server.memory.store.instructions import LocateTooBroad, MemoryRef, RefRow
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH, server_error
from tests.unit.schema_ddl import column_names

ORG, REPO, TAG = "acme", "0123456789", "repo:0123456789"
MID = "00000001-aaaa-4bbb-8ccc-dddddddddddd"


def _ref_row(memory_id: str = MID, **kw: Any) -> dict[str, Any]:
    return {
        "namespace": "P",
        "memory_id": memory_id,
        "agent": "a",
        "user_id": "u",
        "session_id": "-",
        "memory_key": "k1",
        "repo_name": "o/app",
        "path": "AGENTS.md",
        "content_sha8": "aaaaaaaa",
        "state": "present",
        "declined_sha8": "",
        "loaded_by": ["codex"],
        "commit": "1" * 40,
        "committed_at": 10,
        "version": 7,
    } | kw


async def test_refs_for_repo_reads_the_repository_under_final_without_a_state_filter() -> None:
    ch = RecordingCH().on("FROM loom.memory_instruction_refs FINAL", [_ref_row()])
    refs = await store.refs_for_repo(ORG, REPO, ch=ch)
    (stmt,) = ch.statements()
    assert "WHERE org = {org:String} AND repo_id = {repo:String}" in stmt.sql
    assert "state =" not in stmt.sql and "PREWHERE" not in stmt.sql
    # Sort-key order: a cut past the cap keeps each surviving namespace's watermark.
    assert "ORDER BY namespace, memory_id\nLIMIT" in stmt.sql
    assert stmt.params == {"org": ORG, "repo": REPO, "cap": store.REFS_PER_REPO + 1}
    assert refs == {
        ("P", MID): RefRow(
            namespace="P",
            memory_id=MID,
            agent="a",
            user_id="u",
            session_id="-",
            memory_key="k1",
            repo_name="o/app",
            path="AGENTS.md",
            content_sha8="aaaaaaaa",
            state="present",
            loaded_by=("codex",),
            commit="1" * 40,
            committed_at=10,
            version=7,
        )
    }


async def test_refs_for_repo_keeps_the_first_rows_past_its_cap(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(store, "REFS_PER_REPO", 2)
    rows = [_ref_row(f"0000000{i}-aaaa-4bbb-8ccc-dddddddddddd") for i in range(3)]
    refs = await store.refs_for_repo(ORG, REPO, ch=RecordingCH().on("FINAL", rows))
    assert len(refs) == 2
    assert "holds more than 2" in caplog.text


async def test_refs_for_memories_reads_by_id_in_the_namespace_and_drops_undone_declines() -> None:
    def row(repo: str, state: str, sha8: str) -> dict[str, Any]:
        return {
            "repo_id": repo,
            "memory_id": MID,
            "last_repo_name": "o/app",
            "last_path": "AGENTS.md",
            "last_commit": "",
            "last_state": state,
            "last_sha8": sha8,
            "last_declined_sha8": "",
        }

    ch = RecordingCH().on(
        "FROM loom.memory_instruction_refs",
        [row("r1", "present", "aaaaaaaa"), row("r2", "declined", ""), row("r3", "declined", "b")],
    )
    refs = await store.refs_for_memories(ORG, "P", [MID], ch=ch)
    (stmt,) = ch.statements()
    assert "FINAL" not in stmt.sql and "argMax(state, version)" in stmt.sql
    assert "namespace = {ns:String}" in stmt.sql
    assert stmt.params == {"org": ORG, "ns": "P", "ids": [MID]}
    assert [(r.repo_id, r.state) for r in refs[MID]] == [("r1", "present"), ("r3", "declined")]
    assert await store.refs_for_memories(ORG, "P", [], ch=ch) == {}
    assert len(ch.statements()) == 1


async def test_org_has_refs() -> None:
    assert await store.org_has_refs(ORG, ch=RecordingCH().on("LIMIT 1", [{"one": 1}]))
    assert not await store.org_has_refs(ORG, ch=RecordingCH().on("LIMIT 1", []))


async def test_insert_refs_adds_the_org_and_repository() -> None:
    ch = RecordingCH()
    row = RefRow(namespace="P", memory_id=NIL_ID, state="synced", loaded_by=("codex",))
    await store.insert_refs(ORG, REPO, [row], ch=ch)
    await store.insert_refs(ORG, REPO, [], ch=ch)
    (inserted,) = ch.inserted("loom.memory_instruction_refs")
    assert inserted["org"] == ORG and inserted["repo_id"] == REPO
    assert inserted["loaded_by"] == ["codex"] and inserted["state"] == "synced"
    # Under FINAL a row replaces its key's whole row: each write carries every column but
    # the time it was observed.
    assert set(inserted) == set(column_names("memory_instruction_refs")) - {"observed_at"}


OTHER = "00000002-aaaa-4bbb-8ccc-dddddddddddd"


def _written() -> list[RefRow]:
    return [
        RefRow(namespace="P", memory_id=MID, version=40),
        RefRow(namespace="P", memory_id=OTHER, version=41),
        RefRow(namespace="P", memory_id=NIL_ID, state="synced", version=10_000),
    ]


async def test_insert_refs_reads_nothing_more_without_an_erasure() -> None:
    ch = RecordingCH().on("loom.erasure_requests", [])
    await store.insert_refs(ORG, REPO, _written(), ch=ch)
    (read,) = ch.statements()
    assert "FROM loom.erasure_requests FINAL" in read.sql and read.params["orgs"] == [ORG]
    assert len(ch.inserted("loom.memory_instruction_refs")) == 3


async def test_insert_refs_drops_the_refs_of_erased_memories_during_an_erasure() -> None:
    """A sync that read before an erasure's `code_links.delete` step and wrote after it:
    the refs of memories gone from their namespace are deleted again, up to the newest
    version written; the watermark row and a live memory's ref stay."""
    ch = (
        RecordingCH()
        .on("loom.erasure_requests", [{"org": ORG}])
        .on("FROM loom.memory ", [{"namespace": "P", "mid": OTHER}])
    )
    await store.insert_refs(ORG, REPO, _written(), ch=ch)
    (memory_read,) = ch.statements("FROM loom.memory ")
    assert memory_read.params == {"org": ORG, "nss": ["P"], "ids": sorted([MID, OTHER])}
    (delete,) = ch.statements("DELETE FROM loom.memory_instruction_refs", kind="execute")
    assert "lightweight_deletes_sync = 2" in delete.sql
    assert delete.params == {"org": ORG, "repo": REPO, "keys": [("P", MID)], "upto": 40}


async def test_insert_refs_of_watermarks_alone_reads_nothing() -> None:
    ch = RecordingCH()
    await store.insert_refs(ORG, REPO, _written()[2:], ch=ch)
    assert ch.statements() == []


async def test_locate_reads_tagged_keys_under_a_row_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "memory_instructions_locate_max_rows_to_read", 1234)
    ceilings: list[Any] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        ceilings.append(core_ch._ceilings_var.get())
        return [
            {
                "namespace": "P",
                "agent": "a",
                "user_id": "u",
                "session_id": "-",
                "memory_key": "k1",
                "head_id": MID,
                "head_tags": [TAG],
                "head_status": "active",
                "head_live": 1,
                "head_reinforcement": 2,
                "last_updated": datetime(2026, 12, 1, tzinfo=UTC),
            }
        ]

    ch = RecordingCH().on("FROM loom.memory", answer)
    (found,) = await store.locate_repo_keys(ORG, ["P"], TAG, scope=WHOLE_NAMESPACE, ch=ch)
    assert (found.memory_id, found.tags, found.live, found.reinforcement_count) == (
        MID,
        (TAG,),
        True,
        2,
    )
    narrowed = ReadFilters(scope="own_user", user_id="u", session_id=None)
    await store.locate_repo_keys(ORG, ["P"], TAG, scope=narrowed, prefixes=["00000001-aaaa"], ch=ch)
    whole, scoped = ch.statements()
    assert "FINAL" not in whole.sql and "has(tags, {repo:String})" in whole.sql
    assert "substring(toString(memory_id)" not in whole.sql and "scope_uid" not in whole.sql
    assert "substring(toString(memory_id), 1, 13) IN {prefixes:Array(String)}" in scoped.sql
    assert "user_id = {scope_uid:String}" in scoped.sql
    assert scoped.params["prefixes"] == ["00000001-aaaa"] and scoped.params["scope_uid"] == "u"
    assert ceilings == [{"max_rows_to_read": 1234}] * 2


async def test_locate_past_its_ceiling_is_too_broad_and_other_errors_propagate() -> None:
    def too_many(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Limit for rows (controlled by 'max_rows_to_read') exceeded", 158)

    def other(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        raise server_error("Table loom.memory does not exist", 60)

    with pytest.raises(LocateTooBroad):
        await store.locate_repo_keys(
            ORG, ["P"], TAG, scope=WHOLE_NAMESPACE, ch=RecordingCH().on("FROM", too_many)
        )
    with pytest.raises(Exception, match="does not exist"):
        await store.locate_repo_keys(
            ORG, ["P"], TAG, scope=WHOLE_NAMESPACE, ch=RecordingCH().on("FROM", other)
        )


# ---- a memory's refs on memory.get and memory.get_by_id


@pytest.fixture
def refs_read(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def has_refs(org: str) -> bool:
        calls.append(("has", org))
        return org == ORG

    async def for_memories(org: str, ns: str, ids: list[str]) -> dict[str, list[MemoryRef]]:
        calls.append((org, ns, ids))

        def ref(repo: str, state: str, sha8: str, declined: str = "") -> MemoryRef:
            return MemoryRef(repo, "o/app", "AGENTS.md", "1" * 40, state, sha8, declined)

        return {
            MID: [
                ref("r1", "present", "aaaaaaaa"),
                ref("r2", "kept", "cccccccc", declined="aaaaaaaa"),
                ref("r3", "declined", "cccccccc"),
            ]
        }

    monkeypatch.setattr(store, "org_has_refs", has_refs)
    monkeypatch.setattr(store, "refs_for_memories", for_memories)
    return calls


async def test_a_memorys_refs_say_whether_they_are_at_its_current_hash(refs_read) -> None:
    sha = "aaaaaaaa" + "0" * 56
    refs = await instructions.instruction_refs_of(ORG, "P", MID, sha, op="memory.get")
    assert refs_read == [("has", ORG), (ORG, "P", [MID])]
    assert [(r.repo, r.state, r.current, r.rewrite_declined) for r in refs] == [
        ("repo:r1", "present", True, False),
        ("repo:r2", "kept", False, True),
        ("repo:r3", "declined", False, False),
    ]
    assert refs[0].model_dump() == {
        "repo": "repo:r1",
        "repo_name": "o/app",
        "path": "AGENTS.md",
        "commit": "1" * 40,
        "state": "present",
        "current": True,
        "rewrite_declined": False,
    }


async def test_a_memory_with_no_hash_matches_no_ref(refs_read) -> None:
    refs = await instructions.instruction_refs_of(ORG, "P", MID, "", op="memory.get")
    assert not any(r.current or r.rewrite_declined for r in refs)


async def test_an_org_that_never_synced_reads_no_ref(refs_read) -> None:
    assert await instructions.instruction_refs_of("other", "P", MID, "a" * 64, op="x") == []
    assert refs_read == [("has", "other")]


async def test_a_failed_read_serves_the_memory_without_refs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fail(org: str) -> bool:
        raise RuntimeError("down")

    monkeypatch.setattr(store, "org_has_refs", fail)
    degradations.begin()
    assert await instructions.instruction_refs_of(ORG, "P", MID, "a" * 64, op="memory.get") == []
    assert any("memory.get: instruction_refs_unread" in n for n in degradations.current())
