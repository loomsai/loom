"""The write and delete paths of `loom.chunk_terms`, the postings a view derives from
loom.chunks at insert: every chunk insert sends the setting that lets a retry complete
the view's write, no statement changes a stored chunk's text, a write that removes its
own chunks removes their postings, the erasure step follows the chunk step in both
scopes, and no delete removes a chunk row while a term row of its chunk is stored. The
deletes also run on clickhouse-local."""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Any

import pytest

from server.core.ch import class_timeout_s
from server.core.ch_writes import mirrored_insert_settings
from server.erasure.app.saga_steps import NAMESPACE_STEPS, USER_STEPS
from server.erasure.store import census, mutations, steps_memory
from server.erasure.store.mutations import LIGHTWEIGHT_PURGE_TABLES
from server.knowledge.store import chunks as chunks_repo
from server.settings import settings
from tests.unit import clickhouse_local
from tests.unit.erasure_saga_stub import _TraceCH, saga_runner
from tests.unit.test_chunk_terms_view import _chunk, _chunks_table, postings_schema

ROOT = Path(__file__).resolve().parents[2]
VIEW_SETTING = "deduplicate_blocks_in_dependent_materialized_views"
needs_clickhouse = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

# An insert into loom.chunks: the statement, or the client's typed insert.
_CHUNK_INSERT = re.compile(r"INSERT\s+INTO\s+loom\.chunks\b|\.insert\(\s*[\"']loom\.chunks[\"']")
# An UPDATE that assigns a chunk's text or context, or a column derived from one.
_TEXT_UPDATE = re.compile(r"\bUPDATE\b[^;]*?\b(?:content|context)(?:_lc)?\s*=(?!=)")
# How a delete ends: the request waits for it on every replica, or does not wait.
_WAITED = "SETTINGS lightweight_deletes_sync = 2"
_NOT_WAITED = "SETTINGS lightweight_deletes_sync = 0"


class _Recorder:
    """A client that keeps what it is sent."""

    def __init__(self, term_rows: int = 0) -> None:
        self.inserts: list[tuple[str, Any]] = []
        self.executed: list[tuple[str, Any, Any]] = []
        self.read: list[tuple[str, Any]] = []
        self.term_rows = term_rows  # what a count of the term rows left answers

    async def insert(self, table: str, rows: Any, settings: Any = None, **_: Any) -> None:
        self.inserts.append((table, settings))

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.executed.append((" ".join(sql.split()), params, settings))

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> Any:
        self.read.append((" ".join(sql.split()), params))
        return {"here": 1, "there": 1, "ids": [7], "term_rows": self.term_rows}


def _sources() -> dict[str, str]:
    return {p.relative_to(ROOT).as_posix(): p.read_text() for p in (ROOT / "server").rglob("*.py")}


async def test_every_insert_into_loom_chunks_sends_the_view_deduplication_setting() -> None:
    """Fails when a statement that inserts into loom.chunks does not pin the view
    setting: on a profile where it is 0 the postings table deduplicates no retry, so each
    retry of an insert stores the chunk's postings again.
    Also fails on an insert site this test does not know: a new one is added here with
    its settings."""
    sites = {
        path: len(_CHUNK_INSERT.findall(text))
        for path, text in _sources().items()
        if _CHUNK_INSERT.search(text)
    }
    assert sites == {"server/knowledge/store/chunks.py": 3}

    ch = _Recorder()
    assert await chunks_repo.insert_chunks([{"org": "o"}], ch=ch) == 1  # type: ignore[list-item,arg-type]
    await chunks_repo.copy_revision(
        "o",
        "n",
        "u",
        revision=1,
        upto_version=7,
        to_namespace="m",
        to_version=8,
        to_revision=1,
        stamp=(0, 0, 0),
        ch=ch,  # type: ignore[arg-type]
    )
    move = chunks_repo.RevisionMove("u", revision=1, upto_version=7, to_version=8, tags=["t"])
    assert await chunks_repo.copy_revisions("o", "n", [move], stamp=(0, 0, 0), ch=ch)  # type: ignore[arg-type]
    [(table, insert_settings)] = ch.inserts
    [(copy, _, copy_settings), (copies, _, copies_settings)] = ch.executed
    assert table == "loom.chunks" and copy.startswith("INSERT INTO loom.chunks SELECT")
    assert copies.startswith("INSERT INTO loom.chunks SELECT")
    for sent in (insert_settings, copy_settings, copies_settings):
        assert sent == mirrored_insert_settings()
        assert sent[VIEW_SETTING] == 1 and sent["async_insert"] == 0


def _strings(source: str) -> str:
    """Every string literal of a module, joined: a statement built from adjacent or
    concatenated literals reads as one text."""
    return " ".join(
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    )


def test_no_statement_updates_the_text_of_loom_chunks() -> None:
    """Fails when a module that names loom.chunks holds an UPDATE of a chunk's text or
    context: postings are derived when a chunk is inserted and never again, so text
    changed in place would be ranked by the words it no longer holds."""
    assert _TEXT_UPDATE.search("ALTER TABLE loom.chunks UPDATE content = '' WHERE 1")
    assert _TEXT_UPDATE.search("UPDATE doc_superseded_at = now(), context_lc = ''")
    assert not _TEXT_UPDATE.search("UPDATE doc_superseded_at = {now:DateTime}")
    assert not _TEXT_UPDATE.search("UPDATE x = 1 WHERE content == ''")
    naming = {path: text for path, text in _sources().items() if "loom.chunks" in text}
    assert "server/erasure/store/steps_memory.py" in naming  # the scan reads the mutations
    assert sorted(p for p, text in naming.items() if _TEXT_UPDATE.search(_strings(text))) == []


async def test_delete_versions_deletes_term_rows_reads_them_back_then_deletes_chunk_rows() -> None:
    """Fails when a write that deletes its own chunks leaves their postings, deletes the
    chunk rows before the term rows are read back as gone (a term row carries no writer,
    so one whose chunk row is gone is found by no erasure of the writer), deletes chunk
    rows alone after the count (the term rows of a chunk written since would stay), does
    not wait for the term rows' delete it reads back, waits for the second delete, names
    a scope wider than the org and namespace, or computes the versions' ids inside a
    delete, which the oldest release Loom runs on refuses."""
    ch = _Recorder()
    await chunks_repo.delete_versions("o", "n", [("guide/setup", 41)], ch=ch)  # type: ignore[arg-type]
    chunk_delete, term_rows, rows_left = (sql for sql, _, _ in ch.executed)
    assert chunk_delete.startswith("DELETE FROM loom.chunks WHERE")
    versions = {"ns": "n", "rows": [("guide/setup", 41)]}
    ids_read = (
        "SELECT arrayMap(r -> sipHash64({ns:String}, r.1, r.2), "
        "{rows:Array(Tuple(String, UInt64))}) AS ids"
    )
    scope = "loom.chunk_terms WHERE org = {org:String} AND namespace = {ns:String} AND"
    ids = "version_id IN {ids:Array(UInt64)}"
    # The deletes and the count between them name the ids the read answered.
    bound = {"org": "o", "ns": "n", "ids": [7]}
    read_back = f"SELECT count() AS term_rows FROM {scope} term != '' AND {ids}"
    assert ch.read == [(ids_read, versions), (read_back, bound)]
    assert term_rows == f"DELETE FROM {scope} term != '' AND {ids} {_WAITED}"
    assert rows_left == f"DELETE FROM {scope} {ids} {_NOT_WAITED}"
    assert [params for _, params, _ in ch.executed] == [{"org": "o", **versions}, bound, bound]

    # A term row left: the chunk rows are not deleted.
    ch = _Recorder(term_rows=1)
    await chunks_repo.delete_versions("o", "n", [("guide/setup", 41)], ch=ch)  # type: ignore[arg-type]
    assert [sql.split(" WHERE ")[0] for sql, _, _ in ch.executed] == [
        "DELETE FROM loom.chunks",
        "DELETE FROM loom.chunk_terms",
    ]
    assert ch.executed[-1][0] == term_rows and ch.read[-1] == (read_back, bound)

    ch = _Recorder()
    await chunks_repo.delete_versions("o", "n", [], ch=ch)  # type: ignore[arg-type]
    assert ch.executed == [] and ch.read == []


class _TermDeleteLost(clickhouse_local.KeptCH):
    """A client that answers a delete of term rows of a namespace in `lost` without
    applying it: what a mutation removed before it ran leaves behind."""

    lost: frozenset[str] = frozenset()

    async def execute(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> None:
        named = (params or {}).get("ns", ())
        named = {named} if isinstance(named, str) else set(named)
        if "DELETE FROM loom.chunk_terms" in sql and "term != ''" in sql and named & self.lost:
            return
        await super().execute(sql, params, settings=settings)


class _WrittenAgain(clickhouse_local.KeptCH):
    """A client that inserts `late` once, right before the second delete of postings it
    is sent: a chunk written after the count of term rows and before that delete."""

    late: str = ""

    async def execute(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> None:
        if self.late and "DELETE FROM loom.chunk_terms" in sql and "term != ''" not in sql:
            late, self.late = self.late, ""
            await super().execute(_INSERT_CHUNKS + late)
        await super().execute(sql, params, settings=settings)


_INSERT_CHUNKS = (
    "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, context, "
    "embedding_model, embedding_dim, doc_version, user_id, doc_superseded_at, hidden) VALUES "
)


def _kept(
    tmp_path: Any, *chunks: str, client: type[clickhouse_local.KeptCH] = clickhouse_local.KeptCH
) -> Any:
    """The chunk table, the postings table and its view, holding `chunks`."""
    return client(
        tmp_path,
        _chunks_table(),
        *postings_schema(),
        _INSERT_CHUNKS + ", ".join(chunks),
    )


async def _postings(ch: clickhouse_local.KeptCH) -> set[tuple[str, str, int, str]]:
    """(namespace, address, version, term) of every posting; a term row is named by the
    address and version its chunk row holds."""
    rows = await ch.query_all(
        "SELECT namespace, term, max(source_uri) OVER chunk AS uri, max(doc_version) OVER chunk "
        "AS version FROM loom.chunk_terms "
        "WINDOW chunk AS (PARTITION BY namespace, version_id, chunk_idx)"
    )
    return {(r["namespace"], r["uri"], int(r["version"]), r["term"]) for r in rows}


@needs_clickhouse
async def test_delete_versions_removes_the_versions_postings_and_no_other(tmp_path: Any) -> None:
    """Fails when the delete leaves a posting of a version it was given, or reaches
    another version of the document, the same address and version in another namespace,
    or another document."""
    ch = _kept(
        tmp_path,
        _chunk("guide", "alpha beta", version=41),
        _chunk("guide", "gamma", version=41, idx=1),
        _chunk("guide", "alpha delta", version=42),
        _chunk("guide", "alpha beta", version=41, namespace="other"),
        _chunk("notes", "epsilon", version=41),
    )
    await chunks_repo.delete_versions("o", "n", [("guide", 41)], ch=ch)  # type: ignore[arg-type]
    assert await _postings(ch) == {
        ("n", "guide", 42, ""),
        ("n", "guide", 42, "alpha"),
        ("n", "guide", 42, "delta"),
        ("n", "notes", 41, ""),
        ("n", "notes", 41, "epsilon"),
        ("other", "guide", 41, ""),
        ("other", "guide", 41, "alpha"),
        ("other", "guide", 41, "beta"),
    }


@needs_clickhouse
async def test_delete_versions_keeps_the_chunk_rows_of_term_rows_its_delete_left(
    tmp_path: Any,
) -> None:
    """Fails when a write's delete removes the chunk rows of versions whose term rows it
    left: the words would stay with no row that names their chunk's writer. The term
    rows' delete does not apply here; once it does, a second call removes both."""
    ch = _kept(
        tmp_path,
        _chunk("guide", "alpha beta", version=41, user_id="alice"),
        _chunk("notes", "epsilon", version=41),
        client=_TermDeleteLost,
    )
    stored = await _postings(ch)
    ch.lost = frozenset({"n"})
    await chunks_repo.delete_versions("o", "n", [("guide", 41)], ch=ch)
    assert await _postings(ch) == stored
    ch.lost = frozenset()
    await chunks_repo.delete_versions("o", "n", [("guide", 41)], ch=ch)
    assert await _postings(ch) == {("n", "notes", 41, ""), ("n", "notes", 41, "epsilon")}


def test_the_erase_step_follows_the_chunk_step_in_both_scopes() -> None:
    """Fails when the postings step runs before the chunks are stamped or deleted (a
    write between the two would leave postings the step never revisits unless the census
    reopens it), when a scope lacks the step, when the census does not count the table
    in a scope, or when the reclaim worker would skip the table."""
    for steps in (USER_STEPS, NAMESPACE_STEPS):
        names = [name for name, _ in steps]
        assert names.index("chunk_terms.erase") == names.index("chunks.supersede") + 1
    for scope in ("user_id", "namespace"):
        assert census.step_owners(scope)["chunk_terms.erase"] == ("loom.chunk_terms",)
        assert census.steps_to_reopen({"loom.chunk_terms": 1}, scope) == {"chunk_terms.erase"}
    assert "loom.chunk_terms" in LIGHTWEIGHT_PURGE_TABLES


@pytest.mark.parametrize("scope", [("user_id", "alice"), ("namespace", "n")])
async def test_the_erase_step_deletes_term_rows_then_chunk_rows(
    monkeypatch: pytest.MonkeyPatch, scope: tuple[str, str]
) -> None:
    """Fails when the step, in either scope, issues anything but two lightweight deletes
    of loom.chunk_terms, the term rows first and then every row of the same chunks, or
    reads loom.chunks, whose rows the step before has deleted. The stub answers the count
    between the two as a delete that applied does: no term row left."""
    run = saga_runner(monkeypatch)
    trace = dict(await run(*scope))
    assert trace["chunk_terms.erase"] == (("LIGHTWEIGHT", "loom.chunk_terms"),) * 2
    deletes = [" ".join(sql.split()) for sql in run.ch.executed if "loom.chunk_terms" in sql]
    assert ["term != ''" in sql for sql in deletes] == [True, False]
    # The second names both kinds of row: the first's predicate less its `term != ''`.
    assert deletes[1] == deletes[0].replace(" AND term != ''", "")
    assert all(sql.startswith("DELETE FROM loom.chunk_terms WHERE") for sql in deletes)
    assert all("org = {org:String}" in sql and "SELECT" not in sql for sql in deletes)


class _CountDeadlines(_TraceCH):
    """The saga's stub, keeping the deadline each count of term rows left was sent under."""

    def __init__(self) -> None:
        super().__init__({})
        self.deadlines: list[float] = []

    async def query_one(self, sql: str, params: Any = None, **kw: Any) -> Any:
        if "count() AS term_rows" in sql:
            self.deadlines.append(class_timeout_s("read"))
        return await super().query_one(sql, params, **kw)


async def test_the_count_of_term_rows_left_runs_under_its_delete_s_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a path counts the term rows its delete left under the read deadline.
    The sort key orders a namespace's rows by term, so the count reads every term range
    of the namespace, as the delete before it does. Cut at the read deadline it raises:
    a user's erasure stops at the same count on every run, and a write's delete of its
    own versions stops before its caller's next step. The user step, the namespace step
    and `delete_versions` each send theirs under the DDL class's deadline."""

    async def deadlines() -> list[float]:
        ch = _CountDeadlines()
        assert await steps_memory.delete_chunk_terms_by_user("o", "alice", ch=ch) == 1  # type: ignore[arg-type]
        await steps_memory.delete_chunk_terms_by_namespace("o", "n", ch=ch)  # type: ignore[arg-type]
        await chunks_repo.delete_versions("o", "n", [("guide/setup", 41)], ch=ch)  # type: ignore[arg-type]
        return ch.deadlines

    monkeypatch.setattr(settings, "ch_timeout_read_s", 30.0)
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 300.0)
    assert await deadlines() == [300.0, 300.0, 300.0]
    # With the DDL deadline off the scope sets nothing, and the read deadline stands.
    monkeypatch.setattr(settings, "ch_timeout_ddl_s", 0.0)
    assert await deadlines() == [30.0, 30.0, 30.0]


def _only_postings(monkeypatch: pytest.MonkeyPatch) -> None:
    """The census reads the postings table alone: the fixture holds no other."""
    rows = tuple(sub for sub in census._CENSUS if sub.table == "loom.chunk_terms")
    assert len(rows) == 1
    monkeypatch.setattr(census, "_CENSUS", rows)

    async def no_copies(*_: Any, **__: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(census, "copy_residue", no_copies)


@needs_clickhouse
async def test_a_user_s_postings_are_erased_page_by_page_in_every_namespace(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the user step leaves a posting of the user's chunks in any namespace,
    stops after its first page, deletes another user's postings of the same namespace,
    or cannot run again once the rows are gone, and when the census counts anything but
    the user's chunk rows. The page holds two chunk rows, so the three chunks take two
    reads."""
    monkeypatch.setattr(steps_memory, "_CHUNK_TERMS_PAGE", 2)
    _only_postings(monkeypatch)
    ch = _kept(
        tmp_path,
        _chunk("a1", "alpha one", user_id="alice"),
        _chunk("a1", "alpha two", user_id="alice", idx=1),
        _chunk("a2", "alpha three", user_id="alice", namespace="other"),
        _chunk("b1", "beta one", user_id="bob"),
        _chunk("s1", "shared one"),
    )
    kept = {
        ("n", "b1", 7, ""),
        ("n", "b1", 7, "beta"),
        ("n", "b1", 7, "one"),
        ("n", "s1", 7, ""),
        ("n", "s1", 7, "shared"),
        ("n", "s1", 7, "one"),
    }

    async def residue() -> int:
        found = await census.table_residue("o", "user_id", "alice", ch=ch, spellings=["alice"])  # type: ignore[arg-type]
        return found["loom.chunk_terms"]

    assert await residue() == 3
    assert await steps_memory.delete_chunk_terms_by_user("o", "alice", ch=ch) == 3  # type: ignore[arg-type]
    assert await _postings(ch) == kept
    assert await steps_memory.delete_chunk_terms_by_user("o", "alice", ch=ch) == 0  # type: ignore[arg-type]
    assert await residue() == 0


@needs_clickhouse
async def test_a_namespace_s_postings_are_erased_and_no_other_s(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace step leaves a posting of a listed namespace, reaches a
    namespace it was not given, or cannot run again once the rows are gone, and when the
    census misses a term row."""
    _only_postings(monkeypatch)
    ch = _kept(
        tmp_path,
        _chunk("d1", "alpha one"),
        _chunk("d2", "alpha two", namespace="second"),
        _chunk("d3", "kept words", namespace="kept"),
    )

    async def residue() -> int:
        found = await census.table_residue("o", "namespace", ["n", "second"], ch=ch)  # type: ignore[arg-type]
        return found["loom.chunk_terms"]

    assert await residue() == 6  # every row
    step = steps_memory.delete_chunk_terms_by_namespace
    assert await step("o", ["n", "second"], ch=ch) == 6  # type: ignore[arg-type]
    assert await _postings(ch) == {
        ("kept", "d3", 7, ""),
        ("kept", "d3", 7, "kept"),
        ("kept", "d3", 7, "words"),
    }
    assert await step("o", ["n", "second"], ch=ch) == 0  # type: ignore[arg-type]
    assert await residue() == 0


@needs_clickhouse
async def test_a_user_s_chunk_rows_stay_while_a_term_row_of_their_chunks_does(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the user step deletes the chunk rows of term rows its delete left. A
    term row carries no `user_id` and the step finds its work through the chunk rows, so
    with those gone no later run and no census reaches the user's words. The delete of
    one namespace's term rows never shows up in system.mutations here, which the wait
    takes for a mutation that finished: the step deletes the other namespace's postings,
    keeps this one's chunk rows, and the census counts them. Once the delete applies, the
    next run removes both kinds and the census reads zero."""
    monkeypatch.setattr(mutations, "_MUTATION_FIRST_SEEN_GRACE_S", 0.0)
    _only_postings(monkeypatch)
    ch = _kept(
        tmp_path,
        _chunk("a1", "alpha one", user_id="alice"),
        _chunk("a2", "alpha three", user_id="alice", namespace="other"),
        _chunk("b1", "beta one", user_id="bob"),
        client=_TermDeleteLost,
    )
    bob = {("n", "b1", 7, ""), ("n", "b1", 7, "beta"), ("n", "b1", 7, "one")}
    left = {("other", "a2", 7, ""), ("other", "a2", 7, "alpha"), ("other", "a2", 7, "three")}

    async def residue() -> int:
        found = await census.table_residue("o", "user_id", "alice", ch=ch, spellings=["alice"])
        return found["loom.chunk_terms"]

    ch.lost = frozenset({"other"})
    assert await steps_memory.delete_chunk_terms_by_user("o", "alice", ch=ch) == 1
    assert await _postings(ch) == bob | left
    assert await residue() == 1
    ch.lost = frozenset()
    assert await steps_memory.delete_chunk_terms_by_user("o", "alice", ch=ch) == 1
    assert await _postings(ch) == bob
    assert await residue() == 0


@needs_clickhouse
async def test_a_namespace_s_chunk_rows_stay_while_a_term_row_of_it_does(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the namespace step deletes the chunk rows of a namespace whose term
    rows its delete left. The term rows' delete never shows up here; the step keeps the
    chunk rows and the census counts every row left. Once the delete applies, the next
    run removes both kinds and the census reads zero."""
    monkeypatch.setattr(mutations, "_MUTATION_FIRST_SEEN_GRACE_S", 0.0)
    _only_postings(monkeypatch)
    ch = _kept(
        tmp_path,
        _chunk("d1", "alpha one"),
        _chunk("d3", "kept words", namespace="kept"),
        client=_TermDeleteLost,
    )
    stored = await _postings(ch)

    async def residue() -> int:
        found = await census.table_residue("o", "namespace", "n", ch=ch)
        return found["loom.chunk_terms"]

    ch.lost = frozenset({"n"})
    assert await steps_memory.delete_chunk_terms_by_namespace("o", "n", ch=ch) == 0
    assert await _postings(ch) == stored
    assert await residue() == 3
    ch.lost = frozenset()
    assert await steps_memory.delete_chunk_terms_by_namespace("o", "n", ch=ch) == 3
    assert await _postings(ch) == {t for t in stored if t[0] == "kept"}
    assert await residue() == 0


@needs_clickhouse
@pytest.mark.parametrize("path", ["user", "namespace", "versions"])
async def test_a_chunk_written_between_the_count_and_the_second_delete_leaves_no_term_row(
    tmp_path: Any, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """Fails when the second delete of a path removes chunk rows alone. A chunk written
    after the count of term rows and before that delete has its chunk row deleted by it
    and its term rows by neither, so its words stay with no chunk row: the census of its
    writer reads zero over them. Here the user's chunk is written again at that point of
    the user step, the namespace step or the delete of its version. No posting of the
    scope is left and each census reads zero."""
    _only_postings(monkeypatch)
    ch = _kept(
        tmp_path,
        _chunk("a1", "alpha one", user_id="alice"),
        _chunk("k1", "kept words", namespace="kept"),
        client=_WrittenAgain,
    )
    kept = {("kept", "k1", 7, ""), ("kept", "k1", 7, "kept"), ("kept", "k1", 7, "words")}

    ch.late = _chunk("a1", "alpha one again", user_id="alice")
    if path == "user":
        assert await steps_memory.delete_chunk_terms_by_user("o", "alice", ch=ch) == 1
    elif path == "namespace":
        await steps_memory.delete_chunk_terms_by_namespace("o", "n", ch=ch)
    else:
        await chunks_repo.delete_versions("o", "n", [("a1", 7)], ch=ch)
    assert ch.late == ""

    assert await _postings(ch) == kept
    for scope, value in (("user_id", "alice"), ("namespace", "n")):
        found = await census.table_residue("o", scope, value, ch=ch, spellings=[value])
        assert found["loom.chunk_terms"] == 0, scope
