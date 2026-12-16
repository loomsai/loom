"""The refs leg of the code-link pass (`server.memory.app.event_refs`): a memory head's
refs kept current with its text, and the event backfill and its catch-up, over fake store
and registry wrappers."""

from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import memory_links
from server.code.domain.index.remote import repo_tag
from server.core.hashing import hash_text
from server.memory.api.models_procedure import ProcedureAddInput
from server.memory.app import event_refs
from server.memory.app.code_link_pass import PassResult
from server.memory.app.code_link_reads import memory_inputs
from server.memory.app.event_refs import EventBackfill
from server.memory.domain.event_refs import CUE_VERSION
from server.memory.store import event_refs as store

pytestmark = pytest.mark.asyncio

WIDGETS, GEARS = "https://github.com/acme/widgets", "https://github.com/acme/gears"
WIDGETS_TAG, GEARS_TAG = repo_tag(WIDGETS), repo_tag(GEARS)
UNINDEXED_TAG = repo_tag("https://github.com/acme/elsewhere")
TRUNKS = {WIDGETS_TAG: "code-widgets", GEARS_TAG: "code-gears"}
MID = "00000000-0000-0000-0000-000000000001"
UPDATED = datetime(2026, 12, 9, 12, 0)
FIRST = datetime(2026, 12, 1, 9, 0)
STATUS = "Auth refactor in progress, waiting on PR #12. See #13."


def _head(text: str = STATUS, **fields: Any) -> dict[str, Any]:
    """A link worker head of a memory tagged with the widgets repository."""
    return {
        "org": "o",
        "namespace": "personal",
        "agent": "a",
        "user_id": "-",
        "session_id": "-",
        "memory_key": "project/status/auth",
        "mid": MID,
        "value": json.dumps(text),
        "tags": [WIDGETS_TAG],
        "files": [],
        "sha": hashlib.sha256(text.encode()).hexdigest(),
        "status": "active",
        "tombstoned_at": None,
        "memory_type": "semantic",
        "updated_at": UPDATED,
    } | fields


def _old(head: dict[str, Any], cns: str, ref: str, **fields: Any) -> dict[str, Any]:
    """A live ref row of `head`, made from it as it is now unless `fields` say otherwise."""
    return (
        store.ref_row(
            org="o",
            namespace=head["namespace"],
            memory_id=head["mid"],
            memory_key=head["memory_key"],
            code_namespace=cns,
            ref=ref,
            cue="in_progress",
            cue_version=CUE_VERSION,
            inputs_hash=memory_inputs(head, cns),
            written_at=FIRST,
        )
        | fields
    )


class FakeStore:
    """The refs store and the history read: `rows` live, `firsts` from the history."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, rows: list[dict[str, Any]] = ()) -> None:
        self.rows = list(rows)
        self.firsts: dict[tuple[str, str], datetime] = {}
        self.asked: list[str] = []
        self.inserted: list[dict[str, Any]] = []
        monkeypatch.setattr(store, "refs_for_memories", self.refs_for_memories)
        monkeypatch.setattr(store, "first_written", self.first_written)
        monkeypatch.setattr(store, "insert", self.insert)
        monkeypatch.setattr(memory_links, "trunk_namespace", lambda org, ns: "")
        monkeypatch.setattr(
            memory_links,
            "namespace_for_tags",
            lambda org, tags: next((TRUNKS[t] for t in tags if t in TRUNKS), ""),
        )

    async def refs_for_memories(self, org: str, keys: list[tuple[str, str]]) -> list[Any]:
        return [r for r in self.rows if (r["namespace"], r["memory_id"]) in keys]

    async def first_written(self, org: str, heads: list[dict[str, Any]]) -> dict[Any, datetime]:
        self.asked += [h["mid"] for h in heads]
        return self.firsts

    async def insert(self, rows: list[dict[str, Any]]) -> None:
        self.inserted += rows

    def live(self) -> list[tuple[str, str, str]]:
        return [
            (r["code_namespace"], r["ref"], r["cue"])
            for r in self.inserted
            if not r["tombstoned_at"]
        ]

    def dropped(self) -> list[tuple[str, str]]:
        return [(r["code_namespace"], r["ref"]) for r in self.inserted if r["tombstoned_at"]]


async def _extract(head: dict[str, Any]) -> PassResult:
    result = PassResult()
    await event_refs.extract_org("o", [head], result)
    return result


async def test_new_text_gets_its_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeStore(monkeypatch)
    head = _head()
    fake.firsts = {(MID, hash_text(head["sha"])): FIRST}
    result = await _extract(head)
    assert fake.live() == [("code-widgets", "12", "in_progress"), ("code-widgets", "13", "")]
    row = fake.inserted[0]
    assert row["inputs_hash"] == memory_inputs(head, "code-widgets")
    assert row["cue_version"] == CUE_VERSION
    assert (row["memory_id"], row["memory_key"], row["agent"]) == (MID, head["memory_key"], "a")
    assert row["written_at"] == FIRST
    assert (result.event_refs, result.event_written_fallback) == (2, 0)


async def test_unchanged_inputs_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    """A status, pin or usage write keeps the text: the refs still hold."""
    head = _head()
    fake = FakeStore(
        monkeypatch, [_old(head, "code-widgets", "12"), _old(head, "code-widgets", "13", cue="")]
    )
    await _extract(head | {"status": "conflicted"})
    assert fake.inserted == [] and fake.asked == []


async def test_a_rewrite_tombstones_the_refs_it_no_longer_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    before = _head()
    old = [_old(before, "code-widgets", "12"), _old(before, "code-widgets", "13")]
    fake = FakeStore(monkeypatch, old)
    await _extract(_head("Still in progress in PR #12."))
    assert fake.live() == [("code-widgets", "12", "in_progress")]
    assert fake.dropped() == [("code-widgets", "13")]
    assert [r["version"] for r in fake.inserted] == [old[0]["version"] + 1, old[1]["version"] + 1]


async def test_written_at_is_reused_from_refs_of_the_same_inputs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Refs of the same text under older cue rules keep when the text was written."""
    head = _head()
    fake = FakeStore(monkeypatch, [_old(head, "code-widgets", "12", cue_version=0)])
    result = await _extract(head)
    assert {r["written_at"] for r in fake.inserted} == {FIRST}
    assert fake.asked == [] and result.event_written_fallback == 0


async def test_backfill_after_pin_uses_first_written(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory pinned after the event and extracted later is dated by its first write."""
    fake = FakeStore(monkeypatch)
    head = _head(updated_at=datetime(2026, 12, 11))
    fake.firsts = {(MID, hash_text(head["sha"])): FIRST}
    await _extract(head)
    assert fake.asked == [MID]
    assert {r["written_at"] for r in fake.inserted} == {FIRST}


async def test_no_version_row_falls_back_to_updated_at(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeStore(monkeypatch)
    result = await _extract(_head())
    assert {r["written_at"] for r in fake.inserted} == {UPDATED}
    assert result.event_written_fallback == 1


async def test_a_full_url_resolves_to_the_repository_it_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A URL to an indexed repository is stored under it; one to a repository this org
    does not index is left out."""
    fake = FakeStore(monkeypatch)
    text = (
        f"Draft in {GEARS}/pull/5 and https://github.com/other/thing/pull/6. "
        f"Keep it until {WIDGETS}/issues/7 and #8 close."
    )
    await _extract(_head(text))
    assert fake.live() == [
        ("code-gears", "5", "draft"),
        ("code-widgets", "7", "until"),
        ("code-widgets", "8", "until"),
    ]


async def test_a_urls_repository_indexed_since_gets_its_ref(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The registry is no input of the refs: a memory read again unchanged after the org
    indexed the repository a URL names gets that ref."""
    head = _head(f"In progress in #3 and {GEARS}/pull/5.")
    fake = FakeStore(monkeypatch, [_old(head, "code-widgets", "3")])
    with monkeypatch.context() as unindexed:
        unindexed.delitem(TRUNKS, GEARS_TAG)
        await _extract(head)
    assert fake.inserted == []
    await _extract(head)
    assert fake.live() == [
        ("code-widgets", "3", "in_progress"),
        ("code-gears", "5", "in_progress"),
    ]


async def test_unindexed_repo_writes_tag_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    """A memory of a repository not indexed here keeps its plain numbers under its tag;
    a URL is left out, and the history is not asked."""
    fake = FakeStore(monkeypatch)
    text = f"In progress in PR #12, see {WIDGETS}/pull/9."
    result = await _extract(_head(text, tags=[UNINDEXED_TAG]))
    assert fake.live() == [(UNINDEXED_TAG, "12", "in_progress")]
    assert fake.asked == [] and result.event_written_fallback == 0
    assert {r["written_at"] for r in fake.inserted} == {UPDATED}


async def test_branches_are_stored_in_the_trunk_except_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A branch is stored under the memory's trunk and never under a `repo:` tag; the
    trunk's own branch, where work lands, is left out."""
    fake = FakeStore(monkeypatch)
    monkeypatch.setattr(
        event_refs, "repo_for_namespace", lambda org, ns: SimpleNamespace(git_branch="dev-main")
    )
    await _extract(_head("Auth refactor in progress on branch feat/x, rebased on branch dev-main."))
    assert fake.live() == [("code-widgets", "feat/x", "in_progress")]
    fake.inserted.clear()
    await _extract(_head("Auth refactor in progress on branch feat/x.", tags=[UNINDEXED_TAG]))
    assert fake.inserted == []


async def test_indexed_later_replaces_tag_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    head = _head(tags=[WIDGETS_TAG])
    fake = FakeStore(monkeypatch, [_old(head | {"tags": [WIDGETS_TAG]}, WIDGETS_TAG, "12")])
    await _extract(head)
    assert fake.live() == [("code-widgets", "12", "in_progress"), ("code-widgets", "13", "")]
    assert fake.dropped() == [(WIDGETS_TAG, "12")]


async def test_newer_cue_version_rows_are_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    head = _head("In progress in PR #12, a rewrite.")
    fake = FakeStore(
        monkeypatch, [_old(_head(), "code-widgets", "13", cue_version=CUE_VERSION + 1)]
    )
    await _extract(head)
    assert fake.inserted == []


@pytest.mark.parametrize(
    "change",
    [
        {"status": "archived"},
        {"status": "duplicate"},
        {"tombstoned_at": datetime(2026, 12, 10)},
        {"memory_key": "obs:tool/1"},
        {"tags": []},  # of no repository any more
    ],
)
async def test_a_head_the_leg_does_not_read_loses_its_refs(
    change: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    head = _head()
    fake = FakeStore(monkeypatch, [_old(head, "code-widgets", "12")])
    await _extract(head | change)
    assert fake.live() == [] and fake.dropped() == [("code-widgets", "12")]


async def test_procedure_has_no_refs(monkeypatch: pytest.MonkeyPatch) -> None:
    """A procedure is a how-to its runs revise, not a status note: built through
    procedure.add, its stored type keeps it out, and the same text as a semantic memory
    gets a ref."""
    from server.memory.app.procedure import handle_procedure_add

    captured: list[Any] = []

    async def memory_set(inp: Any) -> Any:
        captured.append(inp)
        return type("Out", (), {"memory_id": MID, "version": 1})()

    monkeypatch.setattr("server.memory.app.write.handle_memory_set", memory_set)
    await handle_procedure_add(
        ProcedureAddInput(
            org="o",
            namespace="personal",
            agent="a",
            name="auth refactor",
            situation="Auth refactor in progress, waiting on PR #12",
            steps=["rebase", "rerun the suite"],
            tags=[WIDGETS_TAG],
        )
    )
    (inp,) = captured
    value = json.dumps(inp.value)
    head = _head(memory_key=inp.memory_key, value=value, tags=inp.tags, memory_type=inp.memory_type)
    fake = FakeStore(monkeypatch)
    await _extract(head)
    assert fake.inserted == []
    await _extract(head | {"memory_type": "semantic"})
    assert fake.live() == [("code-widgets", "12", "in_progress")]


# --- the event backfill ----------------------------------------------------------------


class Backfill:
    """The cursors, the backfill pages and the queue the event backfill reads."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, cursor: dict[str, Any] | None) -> None:
        self.cursors = {"event_backfill": json.dumps(cursor) if cursor else ""}
        self.pages: list[Any] = []
        self.extracted: list[list[str]] = []
        self.queue_reads: list[Any] = []
        self.queue: list[tuple[list[Any], list[Any]]] = []

        async def link_cursor(name: str, *, namespace: str) -> str:
            return self.cursors.get(name, "")

        async def set_link_cursor(name: str, value: str, *, namespace: str) -> None:
            self.cursors[name] = value

        async def backfill_page(after: Any, limit: int, cns: Any) -> Any:
            self.pages.append(after)
            n = len(self.pages)
            idents = [
                ("o", "personal", "a", "-", "-", f"k{n}-{i}") for i in range(limit if n == 1 else 1)
            ]
            return idents, [{"org": "o", "memory_key": i[-1]} for i in idents]

        async def queued_memories(pos: Any, limit: int, cns: Any, *, lag_s: int) -> Any:
            self.queue_reads.append(pos)
            heads, positions = self.queue.pop(0)
            return heads, positions, positions[-1] if positions else pos

        async def extract_memories(heads: list[Any], result: Any, *, refused: Any) -> None:
            self.extracted.append([h["memory_key"] for h in heads])

        monkeypatch.setattr(memory_links, "link_cursor", link_cursor)
        monkeypatch.setattr(memory_links, "set_link_cursor", set_link_cursor)
        monkeypatch.setattr(memory_links, "code_namespaces", lambda: [])
        monkeypatch.setattr(event_refs.link_store, "backfill_page", backfill_page)
        monkeypatch.setattr(event_refs.link_store, "queued_memories", queued_memories)
        monkeypatch.setattr(event_refs, "extract_memories", extract_memories)

    def cursor(self) -> dict[str, Any]:
        return json.loads(self.cursors["event_backfill"])

    async def run(self, batch: int = 2) -> None:
        await event_refs.event_backfill(batch, PassResult(), refused=())


async def test_a_new_cue_version_restarts_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    old = EventBackfill(after=("o", "x"), done=True, cue_version=CUE_VERSION - 1, caught_up=True)
    fake = Backfill(monkeypatch, old.to_json())
    await fake.run()
    assert fake.pages == [None, ("o", "personal", "a", "-", "-", "k1-1")]
    cursor = fake.cursor()
    assert cursor["done"] and cursor["cue_version"] == CUE_VERSION
    assert cursor["started_at"] > 0 and cursor["done_at"] >= cursor["started_at"]
    assert not cursor["caught_up"] and "after" not in cursor


async def test_the_scan_resumes_after_its_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    started = time.time_ns()
    fake = Backfill(
        monkeypatch, {"after": ["o", "m"], "cue_version": CUE_VERSION, "started_at": started}
    )
    await fake.run()
    assert fake.pages[0] == ("o", "m")
    assert fake.cursor()["started_at"] == started


async def test_a_newer_builds_scan_is_left_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = Backfill(monkeypatch, {"cue_version": CUE_VERSION + 1})
    await fake.run()
    assert fake.pages == [] and fake.queue_reads == []


def _pos(us: int, key: str) -> tuple[Any, ...]:
    return (us, 0, "o", "personal", "a", "-", "-", key)


async def test_catch_up_reads_the_rollout_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """An hour after the scan finished, the queue is read once from just before it started,
    a write queued after it finished included; then the cursor drops `catch_up`."""
    hour = 3600 * 10**9
    started, done = time.time_ns() - 3 * hour, time.time_ns() - 2 * hour
    cursor = EventBackfill(done=True, cue_version=CUE_VERSION, started_at=started, done_at=done)
    fake = Backfill(monkeypatch, cursor.to_json())
    settle = int(event_refs.settings.memory_code_links_settle_seconds)
    fake.queue = [
        (
            [{"org": "o", "memory_key": "during"}] * 2,
            [_pos(started // 1000, "a"), _pos(done // 1000, "b")],
        ),
        ([{"org": "o", "memory_key": "after-done"}], [_pos(done // 1000 + 60 * 10**6, "c")]),
    ]
    await fake.run()
    assert fake.queue_reads[0] == (started // 1000 - settle * 10**6, 0, "", "", "", "", "", "")
    assert fake.queue_reads[1] == _pos(done // 1000, "b")
    assert fake.extracted == [["during", "during"], ["after-done"]]
    cursor_now = fake.cursor()
    assert cursor_now["caught_up"] and "catch_up" not in cursor_now


async def test_catch_up_ends_at_the_windows_end(monkeypatch: pytest.MonkeyPatch) -> None:
    """A queue that keeps growing is read only to an hour past the scan's end."""
    hour = 3600 * 10**9
    done = time.time_ns() - 2 * hour
    cursor = EventBackfill(done=True, cue_version=CUE_VERSION, started_at=done - hour, done_at=done)
    fake = Backfill(monkeypatch, cursor.to_json())
    past_end = done // 1000 + 2 * 3600 * 10**6
    fake.queue = [
        ([{"org": "o", "memory_key": "k"}] * 2, [_pos(past_end, "a"), _pos(past_end, "b")])
    ]
    await fake.run()
    assert len(fake.queue_reads) == 1 and fake.cursor()["caught_up"]


async def test_catch_up_waits_an_hour_after_the_scan(monkeypatch: pytest.MonkeyPatch) -> None:
    now = time.time_ns()
    cursor = EventBackfill(done=True, cue_version=CUE_VERSION, started_at=now, done_at=now)
    fake = Backfill(monkeypatch, cursor.to_json())
    await fake.run()
    assert fake.queue_reads == []


async def test_cursor_round_trips() -> None:
    eb = EventBackfill(
        after=("o", "n"),
        cue_version=1,
        started_at=5,
        catch_up=_pos(9, "k"),  # type: ignore[arg-type]
    )
    assert EventBackfill.from_json(json.loads(json.dumps(eb.to_json()))) == eb
    assert EventBackfill.from_json({}) == EventBackfill()
