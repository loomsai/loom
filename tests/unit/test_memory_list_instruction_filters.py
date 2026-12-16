"""memory.list's instruction-file filters and refs, for the dashboard's Memories page.

`instruction_state` lists the memories a repository's instruction file carries (`present`,
a kept line included) or whose line a review declined (`declined`, an undone decline left
out), from loom.memory_instruction_refs, read as a subquery so the ids stay in ClickHouse.
`marker` lists the memory whose id starts with a
pasted marker's 12 hex digits, from loom.memory alone. Every entry carries its refs as
`instruction_refs`, projected or not, and leaves the field out when it has none."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.errors import PastTimeUnsupportedError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory import store as memory_repo
from server.memory.api.models_crud import MemoryListInput
from server.memory.app import query as Q
from server.memory.store import instructions as refs_store
from server.memory.store.instructions import MemoryRef
from server.memory.store.reads import Identity
from server.memory.store.rows import MemoryRow
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

ORG, NS = "acme", "team"
IN_FILE = "01234567-89ab-4ccc-8ddd-eeeeeeeeeeee"
PLAIN = "11111111-2222-4333-8444-555555555555"
SHA = "aaaaaaaa" + "0" * 56
# The dashboard's fields: `instruction_refs` is never named (an older replica answers a
# named unknown field with 422).
PAGE_FIELDS = ["memory_key", "value", "tags"]


def _row(key: str, memory_id: str) -> MemoryRow:
    return MemoryRow(
        org=ORG,
        namespace=NS,
        agent="bot",
        user_id="-",
        session_id="-",
        memory_id=memory_id,
        memory_key=key,
        value=f"value of {key}",
        memory_type="semantic",
        confidence=1.0,
        version=5,
        created_at=datetime(2026, 9, 1),
        expires_at=None,
        pinned=False,
        content_sha256=SHA,
    )


def _ref(state: str, sha8: str = "aaaaaaaa", declined: str = "") -> MemoryRef:
    return MemoryRef(
        repo_id="0123456789",
        repo_name="o/app",
        path="AGENTS.md",
        commit="1" * 40,
        state=state,
        content_sha8=sha8,
        declined_sha8=declined,
    )


@pytest.fixture
def reads(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    """The list's reads, stubbed: two rows on the page, `IN_FILE` with a present ref."""
    Q.reset_list_counts_cache()
    seen: dict[str, list[Any]] = {"version": [], "list": [], "count": [], "states": [], "refs": []}

    async def namespace_version(org: str, ns: str, **kw: Any) -> int:
        seen["version"].append(ns)
        return 4200

    async def list_by_namespace(identity: Any, **kw: Any) -> list[MemoryRow]:
        seen["list"].append(kw)
        return [_row("rules/pnpm", IN_FILE), _row("notes/plain", PLAIN)]

    async def count_by_namespace(identity: Any, **kw: Any) -> int:
        seen["count"].append(kw)
        return 2

    async def overlay(rows: list[MemoryRow], **kw: Any) -> list[MemoryRow]:
        return rows

    async def any_memory_in_state(org: str, ns: str, states: Any, **kw: Any) -> bool:
        seen["states"].append(tuple(states))
        return True

    async def org_has_refs(org: str, **kw: Any) -> bool:
        return True

    async def refs_for_memories(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, Any]:
        seen["refs"].append(sorted(ids))
        return {IN_FILE: [_ref("present")]}

    monkeypatch.setattr(memory_repo, "namespace_version", namespace_version)
    monkeypatch.setattr(memory_repo, "list_by_namespace", list_by_namespace)
    monkeypatch.setattr(memory_repo, "count_by_namespace", count_by_namespace)
    monkeypatch.setattr(memory_repo, "overlay_usage_totals_many", overlay)
    monkeypatch.setattr(refs_store, "any_memory_in_state", any_memory_in_state)
    monkeypatch.setattr(refs_store, "org_has_refs", org_has_refs)
    monkeypatch.setattr(refs_store, "refs_for_memories", refs_for_memories)
    return seen


def _list(**kw: Any) -> MemoryListInput:
    return MemoryListInput(org=ORG, namespace=NS, agent="*", **kw)


# ------------------------------------------------------------- instruction_state


@pytest.mark.parametrize(
    ("asked", "states"), [("present", ["present", "kept"]), ("declined", ["declined"])]
)
async def test_the_state_filter_reads_its_ref_states_in_clickhouse(
    reads: dict[str, list[Any]], asked: str, states: list[str]
) -> None:
    """`present` also lists a kept line: a reviewer kept it, so it is still in the file."""
    await Q._handle_memory_list(_list(instruction_state=asked))
    assert reads["states"] == [tuple(states)]
    assert [c["ref_states"] for c in reads["list"]] == [states]
    assert [c["ref_states"] for c in reads["count"]] == [states, states], "total, today"


async def test_no_memory_in_the_state_is_an_empty_page_without_a_memory_read(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The empty page carries the namespace version, so the dashboard's next poll is
    answered `unchanged` without a refs read."""

    async def none(org: str, ns: str, states: Any, **kw: Any) -> bool:
        reads["states"].append(tuple(states))
        return False

    monkeypatch.setattr(refs_store, "any_memory_in_state", none)
    out = await Q._handle_memory_list(_list(instruction_state="declined", fields=PAGE_FIELDS))
    assert (out.entries, out.total, out.truncated) == ([], 0, False)
    assert out.namespace_version == "4200"
    assert reads["list"] == reads["count"] == []
    polled = await Q._handle_memory_list(
        _list(instruction_state="declined", known_version=out.namespace_version)
    )
    assert polled.unchanged is True
    assert reads["states"] == [("declined",)], "the poll read no ref"


async def test_an_org_that_never_synced_lists_no_memory_in_a_state_and_reads_no_ref(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The filter is gated by the cache the entries' refs read behind, so the two agree."""

    async def never(org: str, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(refs_store, "org_has_refs", never)
    for sort_by in ("recency", "score"):
        out = await Q._handle_memory_list(_list(instruction_state="present", sort_by=sort_by))
        assert out.entries == []
    assert reads["states"] == reads["list"] == reads["count"] == []


async def test_the_counts_under_a_state_filter_are_read_again_on_each_list(
    reads: dict[str, list[Any]],
) -> None:
    """A sync changes the ids the filter matches and leaves the namespace version as it
    was, so a count remembered for that version would be another set's."""
    for _ in range(2):
        await Q._handle_memory_list(_list(instruction_state="present"))
    assert len(reads["count"]) == 4
    reads["count"].clear()
    for _ in range(2):
        await Q._handle_memory_list(_list())
    assert len(reads["count"]) == 2, "an unfiltered list keeps remembering its counts"


async def test_no_state_is_no_filter(reads: dict[str, list[Any]]) -> None:
    await Q._handle_memory_list(_list())
    assert reads["states"] == []
    assert reads["list"][0]["ref_states"] is None and reads["list"][0]["id_prefix"] == ""


async def test_the_state_probe_reads_the_newest_ref_without_final() -> None:
    """The state is tested after the merge (`HAVING` on `argMax`), never under `FINAL` where
    a moved predicate would bring back an older row, and an undone decline (no hash) never
    matches; the probe asks for one id."""
    ch = RecordingCH().on("FROM loom.memory_instruction_refs", [{"memory_id": IN_FILE}], times=1)
    assert await refs_store.any_memory_in_state(ORG, NS, ["present", "kept"], ch=ch) is True
    assert await refs_store.any_memory_in_state(ORG, NS, ["declined"], ch=ch.on("", [])) is False
    stmt = ch.statements()[0]
    assert "FINAL" not in stmt.sql and "PREWHERE" not in stmt.sql
    assert "WHERE org = {org:String} AND namespace = {ns:String}" in stmt.sql
    assert "GROUP BY repo_id, memory_id" in stmt.sql
    assert "HAVING toString(argMax(state, version)) IN {ref_states:Array(String)}" in stmt.sql
    assert "argMax(content_sha8, version) != ''" in stmt.sql
    assert stmt.sql.rstrip().endswith("LIMIT 1")
    assert stmt.params == {"org": ORG, "ns": NS, "ref_states": ["present", "kept"]}


class _BoundCH(clickhouse_local.KeptCH):
    """clickhouse-local that keeps each read's bound parameters."""

    bound: list[dict[str, Any]]

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[Any]:
        self.bound.append(dict(params or {}))
        return await super().query_all(sql, params, settings=settings)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_a_state_held_by_thousands_of_memories_binds_no_id_list(tmp_path: Any) -> None:
    """3,402 memories, 3,400 of them declined: a bound list of their ids would pass
    ClickHouse's 128 KiB form-field limit, so the list and its count read the set in a
    subquery and bind only the states. The newest ref decides (a decline a later sync
    found present again is present), and an undone decline is in neither state."""
    ch = _BoundCH(
        tmp_path, clickhouse_local.ddl("memory"), clickhouse_local.ddl("memory_instruction_refs")
    )
    ch.bound = []
    uid = "toUUID(concat('00000000-0000-4000-8000-', leftPad(toString(number), 12, '0')))"
    await ch.execute(
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, memory_type, value, status, version) SELECT 'acme', 'team', 'bot', '-', "
        f"'-', concat('k/', toString(number)), {uid}, 'semantic', '\"v\"', 'active', 1 "
        "FROM numbers(3402)"
    )
    refs = "INSERT INTO loom.memory_instruction_refs (org, repo_id, namespace, memory_id, "
    await ch.execute(
        f"{refs}state, content_sha8, version) SELECT 'acme', 'r1', 'team', {uid}, 'declined', "
        "'aaaaaaaa', 1 FROM numbers(3402)"
    )
    await ch.execute(  # 3400: the decline undone; 3401: the line back in the file
        f"{refs}state, content_sha8, version) SELECT 'acme', 'r1', 'team', {uid}, "
        "if(number = 3400, 'declined', 'present'), if(number = 3400, '', 'bbbbbbbb'), 2 "
        "FROM numbers(3400, 2)"
    )
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    for states, n in ((["declined"], 3400), (["present", "kept"], 1)):
        count = await memory_repo.count_by_namespace(
            ident, scope=WHOLE_NAMESPACE, ref_states=states, ch=ch
        )
        assert count == n, states
        assert await refs_store.any_memory_in_state(ORG, NS, states, ch=ch)
    page = await memory_repo.list_by_namespace(
        ident, scope=WHOLE_NAMESPACE, ref_states=["present"], limit=5, ch=ch
    )
    assert [r.memory_key for r in page] == ["k/3401"]
    assert max(len(repr(p)) for p in ch.bound) < 1024, "every read binds a few short values"


# ------------------------------------------------------------- marker


async def test_a_marker_filters_by_its_id_prefix_and_reads_no_ref(
    reads: dict[str, list[Any]],
) -> None:
    """A marker in an open rules PR has no ref yet, so the list matches loom.memory."""
    await Q._handle_memory_list(_list(marker="loom:0123456789ab.9e1c22ab"))
    assert [c["id_prefix"] for c in reads["list"]] == ["01234567-89ab"]
    assert [c["id_prefix"] for c in reads["count"]] == ["01234567-89ab"] * 2
    assert reads["states"] == [] and reads["list"][0]["ref_states"] is None


@pytest.mark.parametrize(
    "marker", ["loom:0123456789AB.9e1c22ab", "loom:0123456789ab", "0123456789ab.9e1c22ab", "x"]
)
def test_a_malformed_marker_is_refused(marker: str) -> None:
    with pytest.raises(ValidationError):
        _list(marker=marker)


def test_the_two_filters_are_hidden_from_the_mcp_listing() -> None:
    """The dashboard sends them; agents read a memory's refs with memory.get."""
    for name in ("marker", "instruction_state"):
        extra = MemoryListInput.model_fields[name].json_schema_extra
        assert isinstance(extra, dict) and extra.get("x-mcp-hidden") is True, name


async def test_a_time_field_refuses_both_filters() -> None:
    """They read today's refs and today's ids: a list at another time cannot answer them."""
    then = datetime(2026, 9, 1, tzinfo=UTC)
    for kw in ({"instruction_state": "present"}, {"marker": "loom:0123456789ab.9e1c22ab"}):
        with pytest.raises(PastTimeUnsupportedError, match=next(iter(kw))):
            await Q.handle_memory_list(_list(known_as_of=then, **kw))


async def test_the_store_reads_add_both_id_predicates() -> None:
    ch = RecordingCH(strict=False)
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    filters = {"ref_states": ["declined"], "id_prefix": "01234567-89ab"}
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **filters)  # type: ignore[arg-type]
    await memory_repo.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch, **filters)  # type: ignore[arg-type]
    statements = ch.statements("FROM loom.memory FINAL")
    assert len(statements) == 2
    for stmt in statements:
        assert f"memory_id IN ({refs_store.REF_STATE_IDS_SQL})" in stmt.sql
        assert "startsWith(toString(memory_id), {id_prefix:String})" in stmt.sql
        assert (stmt.params["org"], stmt.params["ns"]) == (ORG, NS), "the subquery's scope"
        assert stmt.params["ref_states"] == ["declined"]
        assert stmt.params["id_prefix"] == "01234567-89ab"


async def test_the_store_reads_without_id_filters_add_neither_predicate() -> None:
    ch = RecordingCH(strict=False)
    ident = Identity(org=ORG, namespace=NS, agent="*", user_id="*", session_id="*")
    await memory_repo.list_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    await memory_repo.count_by_namespace(ident, scope=WHOLE_NAMESPACE, ch=ch)  # type: ignore[arg-type]
    for stmt in ch.statements("FROM loom.memory FINAL"):
        assert "memory_instruction_refs" not in stmt.sql and "id_prefix" not in stmt.sql


async def test_the_score_order_applies_both_filters(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH(strict=False).install(monkeypatch, "server.memory.app.query")
    await Q._list_by_score(
        _list(sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": ["declined"], "id_prefix": "01234567-89ab"},
    )
    page, total = ch.statements("FROM loom.memory FINAL")
    for stmt in (page, total):
        assert f"memory_id IN ({refs_store.REF_STATE_IDS_SQL})" in stmt.sql
        assert "startsWith(toString(memory_id), {id_prefix:String})" in stmt.sql
        assert stmt.params["ref_states"] == ["declined"]


# ------------------------------------------------------------- refs on entries


async def test_refs_ride_projected_entries_and_are_left_out_when_none(
    reads: dict[str, list[Any]],
) -> None:
    """One refs read for the page; the dashboard names `fields` without the refs and still
    gets them, and an entry with none carries no field."""
    out = await Q._handle_memory_list(_list(fields=PAGE_FIELDS))
    assert reads["refs"] == [sorted([IN_FILE, PLAIN])]
    in_file, plain = out.model_dump(mode="json")["entries"]
    assert in_file["instruction_refs"] == [
        {
            "repo": "repo:0123456789",
            "repo_name": "o/app",
            "path": "AGENTS.md",
            "commit": "1" * 40,
            "state": "present",
            "current": True,
            "rewrite_declined": False,
        }
    ]
    assert set(plain) == {"memory_key", "sensitivity", "said_by", "stage", "value", "tags"}


async def test_an_org_that_never_synced_reads_no_ref_for_the_page(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(org: str, **kw: Any) -> bool:
        return False

    monkeypatch.setattr(refs_store, "org_has_refs", never)
    out = await Q._handle_memory_list(_list())
    assert reads["refs"] == []
    assert all("instruction_refs" not in e for e in out.model_dump(mode="json")["entries"])


async def test_a_ref_at_an_older_hash_is_not_current(
    reads: dict[str, list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def older(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, Any]:
        return {IN_FILE: [_ref("kept", sha8="bbbbbbbb", declined="aaaaaaaa")]}

    monkeypatch.setattr(refs_store, "refs_for_memories", older)
    out = await Q._handle_memory_list(_list())
    (ref,) = out.entries[0].instruction_refs
    assert (ref.state, ref.current, ref.rewrite_declined) == ("kept", False, True)


async def test_score_entries_carry_their_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    """The score order hashes its row as the recency order does (`selected_row_sha256`), so a
    ref at the row's hash is current and one at another hash is not."""
    page = {
        "memory_id": IN_FILE,
        "memory_key": "rules/pnpm",
        "memory_type": "semantic",
        "created_at": datetime(2026, 9, 1),
        "content_sha256": SHA,
        "value": '"use pnpm"',
        "value_truncated": 0,
    }
    RecordingCH(strict=False).on("value_preview AS value", [page]).install(
        monkeypatch, "server.memory.app.query"
    )

    async def has(org: str, **kw: Any) -> bool:
        return True

    async def refs(org: str, ns: str, ids: Any, **kw: Any) -> dict[str, Any]:
        return {IN_FILE: [_ref("present"), _ref("kept", sha8="bbbbbbbb")]}

    monkeypatch.setattr(refs_store, "org_has_refs", has)
    monkeypatch.setattr(refs_store, "refs_for_memories", refs)
    out = await Q._list_by_score(
        _list(sort_by="score"),
        None,
        {"include_duplicates": False, "include_superseded": False, "include_proposed": False},
        {"ref_states": None, "id_prefix": ""},
    )
    (entry,) = out.entries
    assert [(r.state, r.current) for r in entry.instruction_refs] == [
        ("present", True),
        ("kept", False),
    ]
