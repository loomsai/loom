"""A memory an instruction file of the request's repository already carries is left out of
what is served (`server.memory.app.instruction_hide`): on the search pool, the tier rows,
`context.pack`'s startup recall and `memory.for_file`, and not from the searches whose hits
are not served (`memory.apply`'s search target, `memory.ask`'s pool). The refs store is
faked; the request's repository and client are set as the transport sets them."""

from __future__ import annotations

import time
import uuid
from dataclasses import replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app import instruction_hide as hide
from server.memory.domain.request_repo import set_request_client, set_request_repo
from server.memory.store.instructions import RefRow
from server.observability import degradations
from tests.unit.clock_fake import ManualClock

ORG, REPO, NS = "acme", "0123456789", "app"
KEY = "conventions/format"
SHA = "aaaaaaaa" + "1" * 56  # the memory's current content hash
OLD = "bbbbbbbb" + "2" * 56  # the hash of an older version of it
BOTH = ("claude-code", "codex")


def _ref(
    key: str = KEY,
    *,
    sha8: str = SHA[:8],
    state: str = "present",
    loaded_by: tuple[str, ...] = BOTH,
    namespace: str = NS,
) -> RefRow:
    return RefRow(
        namespace=namespace,
        memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{namespace}/{key}")),
        agent="a",
        user_id="-",
        session_id="-",
        memory_key=key,
        path="AGENTS.md",
        content_sha8=sha8,
        state=state,
        loaded_by=loaded_by,
    )


class _Store:
    """The refs store as the hide reads it, counting each read."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.refs: list[RefRow] = []
        self.org_reads = 0
        self.repo_reads = 0
        self.fail: Exception | None = None
        monkeypatch.setattr(hide.store, "org_has_refs", self._org_has_refs)
        monkeypatch.setattr(hide.store, "refs_for_repo", self._refs_for_repo)

    async def _org_has_refs(self, org: str, **_: Any) -> bool:
        self.org_reads += 1
        return bool(self.refs)

    async def _refs_for_repo(self, org: str, repo_id: str, **_: Any) -> dict[Any, RefRow]:
        self.repo_reads += 1
        if self.fail is not None:
            raise self.fail
        assert (org, repo_id) == (ORG, REPO)
        return {ref.key: ref for ref in self.refs}


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    return _Store(monkeypatch)


@pytest.fixture
def drops(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, int]]:
    """The drops metric, as (stage, reason, n)."""
    seen: list[tuple[str, str, int]] = []

    def record(*, stage: str, reason: str, n: int = 1) -> None:
        seen.append((stage, reason, n))

    monkeypatch.setattr(hide, "record_memory_drop", record)
    return seen


def _from(client: str = "claude-code", repo: str = f"repo:{REPO}") -> None:
    """The request's headers, as the transport publishes them (this test's context only)."""
    set_request_repo(repo)
    set_request_client(client)


def _hit(key: str = KEY, sha: str = SHA, *, namespace: str = "") -> SimpleNamespace:
    """A search hit as a leg stamps it: its row's identity and content hash."""
    return SimpleNamespace(
        memory_key=key, namespace=namespace, _row_identity=("a", "-", "-"), _row_content_sha256=sha
    )


async def _served(hits: list[Any]) -> list[str]:
    await hide.drop_stated(ORG, NS, hits, op="memory.search", surface="search")
    return [h.memory_key for h in hits]


# --- which refs hide which hits ---------------------------------------------------------


async def test_no_header_hides_nothing(store: _Store) -> None:
    store.refs = [_ref()]
    set_request_client("claude-code")  # a client alone names no repository
    assert await _served([_hit(), _hit("other")]) == [KEY, "other"]
    assert (store.org_reads, store.repo_reads) == (0, 0)


async def test_present_same_hash_hidden(store: _Store, drops: list[Any]) -> None:
    store.refs = [_ref()]
    _from()
    hits = [_hit(), _hit("other")]
    assert await hide.drop_stated(ORG, NS, hits, op="memory.search", surface="search") == 1
    assert [h.memory_key for h in hits] == ["other"]
    assert drops == [("instruction_file", "search", 1)]


async def test_kept_same_hash_hidden(store: _Store) -> None:
    store.refs = [_ref(state="kept")]
    _from()
    assert await _served([_hit(), _hit("other")]) == ["other"]


async def test_changed_hash_is_served(store: _Store, drops: list[Any]) -> None:
    """The memory was revised after its line merged: the line no longer states it."""
    store.refs = [_ref(sha8=OLD[:8])]
    _from()
    assert await _served([_hit()]) == [KEY]
    assert drops == []


async def test_declined_is_served(store: _Store) -> None:
    store.refs = [_ref(state="declined")]
    _from()
    assert await _served([_hit()]) == [KEY]


async def test_unset_hash_is_served(store: _Store) -> None:
    """A hit whose leg read no hash, or an old row's unset one, is always served."""
    store.refs = [_ref(sha8=""), _ref("zero", sha8="0")]
    _from()
    no_identity = _hit("other")
    no_identity._row_identity = None
    assert await _served([_hit(sha=""), _hit("zero", sha="0"), no_identity]) == [
        KEY,
        "zero",
        "other",
    ]


async def test_another_namespace_is_served(store: _Store) -> None:
    """The same key in another namespace is another memory."""
    store.refs = [_ref(namespace="team")]
    _from()
    assert await _served([_hit()]) == [KEY]
    assert await _served([_hit(namespace="team")]) == []


async def test_claude_md_line_not_hidden_for_codex(store: _Store) -> None:
    """A standalone CLAUDE.md is loaded by Claude Code alone."""
    store.refs = [_ref(loaded_by=("claude-code",))]
    _from("claude-code")
    assert await _served([_hit()]) == []
    _from("codex")
    assert await _served([_hit()]) == [KEY]


async def test_agents_md_line_hidden_for_claude_only_when_imported(store: _Store) -> None:
    """AGENTS.md beside a CLAUDE.md with text: Codex loads it, and Claude Code only where
    that CLAUDE.md imports it (`loaded_by` as the plugin works it out from the tree)."""
    store.refs = [_ref("standalone", loaded_by=("codex",)), _ref("imported", loaded_by=BOTH)]
    hits = ["standalone", "imported"]
    _from("codex")
    assert await _served([_hit(k) for k in hits]) == []
    _from("claude-code")
    assert await _served([_hit(k) for k in hits]) == ["standalone"]


async def test_no_client_header_hides_only_rows_both_load(store: _Store) -> None:
    store.refs = [_ref("both", loaded_by=BOTH), _ref("codex-only", loaded_by=("codex",))]
    _from(client="")
    assert await _served([_hit("both"), _hit("codex-only")]) == ["codex-only"]


async def test_two_refs_of_one_key_and_hash_add_their_clients(store: _Store) -> None:
    """Two refs naming one key at one hash (two memory ids of the key) hide it from the
    clients of either."""
    store.refs = [
        _ref(loaded_by=("claude-code",)),
        replace(_ref(loaded_by=("codex",)), memory_id=str(uuid.uuid4())),
    ]
    _from(client="")
    assert await _served([_hit()]) == []


async def test_empty_loaded_by_hides_nothing(store: _Store) -> None:
    store.refs = [_ref(loaded_by=())]
    for client in ("claude-code", "codex", ""):
        _from(client)
        assert await _served([_hit()]) == [KEY]


async def test_watermark_row_hides_nothing(store: _Store) -> None:
    store.refs = [_ref(state="synced"), _ref("other")]
    _from()
    masks = (await hide.present_refs(ORG, op="memory.search")).masks
    assert list(masks) == [(NS, "a", "-", "-", "other", SHA[:8])]


# --- reads and caching ------------------------------------------------------------------


async def test_failed_read_serves(store: _Store) -> None:
    store.refs = [_ref()]
    store.fail = RuntimeError("ClickHouse unreachable")
    _from()
    degradations.begin()
    assert await _served([_hit()]) == [KEY]
    assert degradations.current() == ["memory.search: instruction_refs_unread (RuntimeError)"]


async def test_one_read_serves_both_clients(store: _Store) -> None:
    store.refs = [_ref(loaded_by=("claude-code",))]
    _from("claude-code")
    assert await _served([_hit()]) == []
    _from("codex")
    assert await _served([_hit()]) == [KEY]
    assert (store.org_reads, store.repo_reads) == (1, 1)


async def test_org_without_refs_reads_once_per_ttl(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import ttl_cache

    clock = ManualClock(t=time.monotonic())
    monkeypatch.setattr(ttl_cache, "time", clock)
    _from()
    for _ in range(3):
        assert await _served([_hit()]) == [KEY]
    assert (store.org_reads, store.repo_reads) == (1, 0)
    clock.advance(61)
    assert await _served([_hit()]) == [KEY]
    assert (store.org_reads, store.repo_reads) == (2, 0)


async def test_no_hits_read_nothing(store: _Store) -> None:
    store.refs = [_ref()]
    _from()
    assert await hide.drop_stated(ORG, NS, [], op="memory.search", surface="search") == 0
    assert (store.org_reads, store.repo_reads) == (0, 0)


async def test_forget_drops_org_entries(store: _Store) -> None:
    """A sync on this replica is served at once: `forget` drops the org's cached refs."""
    _from()
    assert await _served([_hit()]) == [KEY]  # the org has no ref yet, and that is cached
    store.refs = [_ref()]
    assert await _served([_hit()]) == [KEY]
    hide.forget(ORG)
    assert await _served([_hit()]) == []
    assert store.repo_reads == 1


def test_client_mask() -> None:
    assert hide.client_mask(()) == 0
    assert hide.client_mask(["claude-code", "claude-code"]) == 1
    assert hide.client_mask(["codex", "other"]) == 2
    assert hide.client_mask(BOTH) == hide.BOTH


def test_count_stated_adds_and_leaves_zero_out() -> None:
    work: dict[str, Any] = {}
    hide.count_stated(work, 0)
    assert work == {}
    hide.count_stated(work, 2)
    hide.count_stated(work, 1)
    assert work == {"in_instruction_file_dropped": 3}


# --- the serving paths ------------------------------------------------------------------


async def test_startup_hits_use_row_hash(store: _Store) -> None:
    """A listed row (startup recall, pins) carries no leg stamp: its row's identity,
    namespace and hash name it."""
    store.refs = [_ref()]
    _from()
    row = SimpleNamespace(
        namespace=NS, agent="a", user_id="-", session_id="-", content_sha256=SHA, value="v"
    )
    listed = [SimpleNamespace(row=row, memory_key=KEY)]
    assert await hide.drop_stated(ORG, "home", listed, op="context.pack", surface="startup") == 1
    assert listed == []


async def test_for_file_rows_filtered(store: _Store, drops: list[Any]) -> None:
    store.refs = [_ref()]
    _from()
    rows = [
        {
            "namespace": NS,
            "agent": "a",
            "user_id": "-",
            "session_id": "-",
            "memory_key": key,
            "content_sha256": sha,
        }
        for key, sha in ((KEY, SHA.encode()), ("other", SHA), (KEY, ""))
    ]
    refs = await hide.present_refs(ORG, op="memory.for_file")
    kept, dropped = hide.drop_stated_rows(rows, refs)
    assert [r["memory_key"] for r in kept] == ["other", KEY] and dropped == 1
    assert drops == [("instruction_file", "for_file", 1)]
    assert hide.drop_stated_rows(rows, hide.NOTHING) == (rows, 0)


def _search_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """One real memory.search with no ClickHouse: agent `a`'s facts `KEY`, `b` and `c` in
    `NS`, by falling similarity, `KEY` at the hash `_ref()` holds."""
    from server.memory.app.search import guidance
    from server.memory.domain.search_types import SearchHit
    from tests.unit.memory_search_fakes import install_search_fakes

    env = install_search_fakes(monkeypatch)
    env.hits_by_ns[NS] = [
        SearchHit(
            memory_key=key,
            memory_type="semantic",
            content_excerpt=f"fact about {key}",
            distance=1.0 - sim,
            rank_score=sim,
            version=1,
            identity=("a", "-", "-"),
            content_sha256=SHA if key == KEY else OLD,
        )
        for key, sim in ((KEY, 0.95), ("b", 0.9), ("c", 0.85))
    ]

    async def heads(keys: list[Any]) -> dict[Any, dict[str, Any]]:
        """Each hit's current row: the version and the text its leg read."""
        return {
            k: {
                "version": 1,
                "status": "active",
                "content_sha256": SHA if k[-1] == KEY else OLD,
                "sensitivity": "",
                "tombstoned_at": None,
                "redacted_at": None,
                "expires_at": None,
                "valid_to": None,
            }
            for k in keys
        }

    monkeypatch.setattr(guidance, "guidance_heads", heads)


async def test_search_pool_leaves_out_a_stated_memory_and_the_window_refills(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The hide runs on the fused pool before the window is cut: `top_k` stays full,
    and the count rides `retrieval_work`."""
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.search import handle_memory_search

    _search_env(monkeypatch)
    store.refs = [_ref()]
    body = {"org": ORG, "namespace": NS, "agent": "a", "query": "how do I format", "top_k": 2}
    body |= {"namespace_scope": "this", "auto_touch": False}

    def search() -> Any:
        return handle_memory_search(MemorySearchInput(**body))

    served = await search()
    assert [r.memory_key for r in served.results] == [KEY, "b"], "no header: unchanged"
    assert "in_instruction_file_dropped" not in served.retrieval_work
    _from()
    out = await search()
    assert [r.memory_key for r in out.results] == ["b", "c"]
    assert out.retrieval_work["in_instruction_file_dropped"] == 1


async def test_a_canonical_seated_for_its_duplicate_is_left_out(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The pool holds an older duplicate of a memory the file carries: the canonical seated
    in the duplicate's slot is left out too, as the hide runs after the exchange."""
    from server.core import pg
    from server.memory import store as memory_repo
    from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
    from server.memory.app import code_link_reads
    from server.memory.app.search import assemble
    from server.memory.store.dedup import CanonicalRow, DuplicateStatus

    async def statuses(org: str, rows: list[Any], **_: Any) -> list[DuplicateStatus]:
        return [
            DuplicateStatus(
                *row,
                status="duplicate" if row.memory_key == "dup" else "active",
                canonical_id="c-1" if row.memory_key == "dup" else "",
            )
            for row in rows
        ]

    async def canonicals(org: str, nss: list[str], ids: list[str], **_: Any) -> list[Any]:
        return [
            CanonicalRow(
                namespace=NS,
                canonical_id="c-1",
                memory_key=KEY,
                memory_type="semantic",
                value='"Run make format first."',
                tags=(),
                version=1,
                session_id="-",
                user_id="-",
                source_class="asserted",
                created_at="2026-09-01 00:00:00",
                valid_at="1970-01-01 00:00:00",
                agent="a",
                content_sha256=SHA,
            )
        ]

    async def keep(hits: list[Any], *_: Any) -> list[Any]:
        return hits

    async def nothing(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(memory_repo, "status_by_rows", statuses)
    monkeypatch.setattr(memory_repo, "canonical_rows_by_ids", canonicals)
    monkeypatch.setattr(assemble, "annotate_pool_superseded", nothing)
    monkeypatch.setattr(assemble, "_enforce_hard_tag_filter", keep)
    monkeypatch.setattr(code_link_reads, "annotate_hits", nothing)

    def pool() -> SimpleNamespace:
        hits = []
        for key, sha, sim in (("dup", OLD, 0.9), ("other", OLD, 0.8)):
            hit = _MemorySearchHit(
                memory_key=key,
                memory_type="semantic",
                content_excerpt=f"about {key}",
                distance=1 - sim,
                similarity=sim,
                rank_score=sim,
                status="active",
            )
            hit._row_identity, hit._row_content_sha256 = ("a", "-", "-"), sha
            hits.append(hit)
        search = MemorySearchInput(org=ORG, namespace=NS, agent="a", query="q", top_k=3)
        return SimpleNamespace(input=search, all_hits=hits, actual_work={}, namespaces=[NS])

    store.refs = [_ref()]
    plain = pool()
    await assemble._drop_excluded_and_duplicates(plain)
    assert [h.memory_key for h in plain.all_hits] == [KEY, "other"], "no header: seated"
    _from()
    ctx = pool()
    await assemble._drop_excluded_and_duplicates(ctx)
    assert [h.memory_key for h in ctx.all_hits] == ["other"]
    assert ctx.actual_work["duplicates_resolved"] == 1
    assert ctx.actual_work["in_instruction_file_dropped"] == 1


async def test_memory_apply_search_target_still_selects_a_stated_memory(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A wide write reaches every row it matched: memory.apply's search target is no answer
    served to the agent, so a memory the file carries is still selected."""
    from server.memory import store as memory_repo
    from server.memory.api.models_apply import MemoryApplyInput
    from server.memory.api.models_search import MemorySearchInput
    from server.memory.app.apply_ops import handle_memory_apply
    from server.memory.app.search import handle_memory_search
    from server.memory.store import MemoryRow

    _search_env(monkeypatch)

    async def get_by_key(identity: Any, key: str, **_: Any) -> MemoryRow:
        return MemoryRow(
            memory_id=str(uuid.uuid5(uuid.NAMESPACE_URL, f"{NS}/{key}")),
            org=ORG,
            namespace=NS,
            agent=identity.agent,
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value=f"fact about {key}",
            confidence=0.8,
            version=1,
            pinned=False,
            created_at=datetime(2026, 1, 1),
            expires_at=None,
            tags=[],
        )

    monkeypatch.setattr(memory_repo, "get_by_key", get_by_key)
    store.refs = [_ref()]
    _from()
    query = "how do I format"
    searched = await handle_memory_search(
        MemorySearchInput(org=ORG, namespace=NS, agent="a", query=query, auto_touch=False)
    )
    assert KEY not in [r.memory_key for r in searched.results], "served: left out"
    out = await handle_memory_apply(
        MemoryApplyInput(
            org=ORG,
            namespace=NS,
            agent="a",
            target={"search": {"query": query}},
            action="delete",
            reason="cleanup",
            limit=20,
        )
    )
    assert [r.memory_key for r in out.rows] == [KEY, "b", "c"]
    assert out.truncated is False


async def test_ask_pool_searches_name_no_repository(monkeypatch: pytest.MonkeyPatch) -> None:
    """memory.ask's model never read the instruction file: the searches that fill its pool
    run as a request that names no repository."""
    from server.memory.app.ask import pipeline
    from server.memory.domain.request_repo import current_request_repo

    seen: list[str] = []

    async def search(_run: Any, **_: Any) -> tuple[bool, bool, bool]:
        seen.append(current_request_repo())
        return False, False, False

    async def keep(ranked: list[Any], _search_input: Any) -> list[Any]:
        return ranked

    async def nothing(_run: Any) -> None:
        return None

    monkeypatch.setattr(pipeline, "_retrieve", search)
    monkeypatch.setattr(pipeline, "_widen_by_question", search)
    for name in ("_order_pool", "_inject_named_evidence", "_complete_options"):
        monkeypatch.setattr(pipeline, name, nothing)
    for name in ("_complete_bridges", "_complete_facets", "_mark_definitions"):
        monkeypatch.setattr(pipeline, name, nothing)
    monkeypatch.setattr(pipeline, "_tag_belt", keep)
    monkeypatch.setattr(pipeline, "_served_pool", keep)
    _from()
    run = SimpleNamespace(
        ranked=[], target_k=5, window=5, search_input=SimpleNamespace(namespace=NS)
    )
    await pipeline._fill_pool(run, llm=None, llm_cheap=None, decompose=None)
    assert seen == ["", ""]
    assert current_request_repo() == REPO


async def test_tier_rows_leave_out_a_stated_memory(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory import store as memory_repo
    from server.memory.app.search import tiers

    rows = [
        SimpleNamespace(
            memory_key=key,
            memory_type="semantic",
            value=f"note {key}",
            agent="a",
            user_id="-",
            session_id="-",
            content_sha256=SHA if key == KEY else OLD,
            created_at="2026-09-12T02:00:00",
        )
        for key in (KEY, "newer")
    ]

    async def listed(identity: Any, **kw: Any) -> list[Any]:
        return rows

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    store.refs = [_ref()]
    _from()
    inp = SimpleNamespace(
        recent_first=2, top_k=3, run_id="", org=ORG, namespace=NS, agent="*", user_id=None
    )
    work: dict[str, Any] = {}
    out, _stale = await tiers._prepend_recent([], inp, {}, work=work)
    assert [h.memory_key for h in out] == ["newer"]
    assert work == {"in_instruction_file_dropped": 1}


@pytest.mark.parametrize("pinned", [False, True], ids=["recent", "pinned_and_recent"])
async def test_startup_recall_gives_a_stated_memory_s_place_to_the_next_row(
    store: _Store, monkeypatch: pytest.MonkeyPatch, drops: list[Any], pinned: bool
) -> None:
    """A pinned memory is listed twice, pinned and recent: it is left out, and counted, once."""
    from server.memory import store as memory_repo
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.context_pack import handle_context_pack

    def row(key: str, sha: str) -> SimpleNamespace:
        return SimpleNamespace(
            namespace=NS,
            agent="a",
            user_id="-",
            session_id="-",
            memory_key=key,
            memory_type="semantic",
            value=f"Note {key}.",
            content_sha256=sha,
            confidence=1.0,
            pinned=pinned and key == KEY,
            valid_at=None,
            created_at=datetime(2026, 1, 1),
            status="active",
            tags=[],
        )

    async def listed(ident: Any, *, pinned_only: bool = False, **kw: Any) -> list[Any]:
        if pinned_only:
            return [row(KEY, SHA)] if pinned else []
        return [row(KEY, SHA), row("next", OLD), row("last", OLD)]

    class _DeadCH:
        def __getattr__(self, _name: str) -> Any:
            async def _boom(*a: Any, **k: Any) -> Any:
                raise RuntimeError("no ClickHouse in a unit test")

            return _boom

    monkeypatch.setattr(memory_repo, "list_by_namespace", listed)
    monkeypatch.setattr("server.core.ch._ch", _DeadCH())
    store.refs = [_ref()]
    body = {"org": ORG, "namespace": NS, "agent": "a", "query": "", "mode": "startup", "top_k": 2}

    plain = await handle_context_pack(ContextPackInput(**body))
    assert "Note conventions/format." in plain.sections["memories"]
    assert "in_instruction_file_dropped" not in plain.section_meta["memories"]
    _from()
    out = await handle_context_pack(ContextPackInput(**body))
    memories = out.sections["memories"]
    assert "Note conventions/format." not in memories
    assert "Note next." in memories and "Note last." in memories
    assert out.section_meta["memories"]["in_instruction_file_dropped"] == 1
    assert drops == [("instruction_file", "startup", 1)]


async def test_for_file_leaves_out_a_stated_row(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.memory.app import for_file as mff
    from tests.unit.test_file_rules_shared import _OwnCH, _request, _row

    ident = {"agent": "a", "user_id": "-", "session_id": "-", "version": 1}
    rows = [
        _row(KEY, "Run make format first.", content_sha256=SHA, **ident),
        _row("other", "Keep the header sorted.", content_sha256=OLD, **ident),
    ]
    monkeypatch.setattr(mff, "get_client", lambda: _OwnCH({"session": rows}))
    monkeypatch.setattr(mff.pg, "enabled", lambda: False)
    store.refs = [_ref(namespace="session")]

    plain = await mff.handle_memory_for_file(_request(org=ORG))
    assert sorted(h.memory_key for h in plain.hits) == [KEY, "other"]
    assert "in_instruction_file_dropped" not in plain.model_dump()
    _from()
    out = await mff.handle_memory_for_file(_request(org=ORG))
    assert [h.memory_key for h in out.hits] == ["other"]
    assert "Run make format first." not in out.rendered
    assert out.in_instruction_file_dropped == 1
    assert out.model_dump()["in_instruction_file_dropped"] == 1
