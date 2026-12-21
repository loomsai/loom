"""The erasure steps over lineage edges (`server.erasure.store.steps_lineage`): stamps
that land above every version read, keys chosen from every version so a resumed step
finishes, a bound on rounds, slices that fit one form field, the repair of an erasure a
build with no step for the table completed, bounded to the versions before its census,
and the delete of the proposals quoting a user's documents."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.store import steps_lineage
from server.erasure.store.predicates import EDGE_NS_EQ, USER_DOC_EDGES
from server.memory.domain.lineage import LineageEdge, Quote
from server.memory.store import decision_sources as store
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

AGENT = "loom-decisions"
M1 = "00000000-0000-0000-0000-0000000000a1"
V1 = 1_000
local = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


def _edge(namespace: str = "trunk", **over: Any) -> LineageEdge:
    base: dict[str, Any] = dict(
        org="o",
        key=(namespace, AGENT, "-", "-", "decision:k"),
        doc_namespace="docs",
        source_uri="doc.md",
        memory_id=M1,
        section="Intro",
        doc_revision=2,
        origin="document",
        item_type="other_document",
        item_time=None,
        quotes=(Quote("ship it now", None, "", None, None, None, ""),),
        outcome_quote_sha256="",
        check_flags=(),
        state="live",
        cause="",
        kept_by="",
        pass_id="",
        doc_user_id="u",
        version=V1,
    )
    base.update(over)
    return LineageEdge(**base)


class _Hooked(KeptCH):
    """Runs `hooks[(kind, n)]` after the n-th statement of that kind (INSERT, DELETE);
    `refuse` names a kind whose next statement raises instead."""

    def __init__(self, path: Path, *setup: str) -> None:
        super().__init__(path, *setup)
        self.hooks: dict[tuple[str, int], Any] = {}
        self.seen: dict[str, int] = {}
        self.refuse = ""

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        kind = sql.split()[0]
        if kind == self.refuse:
            self.refuse = ""
            raise RuntimeError("stopped")
        await super().execute(sql, params, settings=settings)
        if kind in ("INSERT", "DELETE"):
            self.seen[kind] = self.seen.get(kind, 0) + 1
            hook = self.hooks.pop((kind, self.seen[kind]), None)
            if hook is not None:
                await hook()


@pytest.fixture
def ch(tmp_path: Path) -> _Hooked:
    return _Hooked(tmp_path, ddl("decision_sources"), ddl("documents"))


async def _put(ch: Any, edge: LineageEdge, version: int | None = None) -> None:
    rows = [store._row(edge, version or edge.version)]
    await KeptCH.insert(ch, store.TABLE, rows)


async def _count(ch: Any, where: str, **params: Any) -> int:
    row = await ch.query_one(
        f"SELECT count() AS n FROM loom.decision_sources WHERE org = {{org:String}} AND {where}",
        {"org": "o", **params},
    )
    return int(row["n"])


async def _head(ch: Any) -> dict[str, Any]:
    (head,) = await ch.query_all(
        "SELECT state, cause, quotes, section, doc_user_id, version FROM loom.decision_sources FINAL"
    )
    return head


@local
async def test_a_user_scrub_stopped_after_its_stamp_finishes_when_resumed(ch: _Hooked) -> None:
    await _put(ch, _edge())
    ch.refuse = "DELETE"
    with pytest.raises(RuntimeError):
        await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 1  # the text under the stamp
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 0
    assert await _count(ch, "1") == 1
    head = await _head(ch)
    assert (head["cause"], head["quotes"], head["doc_user_id"]) == ("erasure", "[]", "")


@local
async def test_a_text_less_backfilled_edge_is_stamped_once(ch: _Hooked) -> None:
    await _put(ch, _edge(quotes=(), section=""))
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    head = await _head(ch)
    assert (head["state"], head["cause"], head["doc_user_id"]) == ("live", "erasure", "")
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 0


@local
async def test_an_edge_quoting_a_users_document_before_doc_user_id_counts(ch: _Hooked) -> None:
    await _put(ch, _edge(doc_user_id=""))
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, user_id) VALUES"
        " ('o', 'docs', 'doc.md', 'u')"
    )
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 1
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    assert await _count(ch, USER_DOC_EDGES, uid="u") == 0


@local
async def test_the_cross_scrub_keeps_the_uploader(ch: _Hooked) -> None:
    await _put(ch, _edge())
    await _put(ch, _edge(namespace="docs"))  # the erased namespace's own decision
    assert await steps_lineage.scrub_cross_edges("o", ["docs"], ch=ch) == 1
    (cross,) = await ch.query_all(
        "SELECT cause, quotes, doc_user_id FROM loom.decision_sources FINAL"
        " WHERE namespace = 'trunk'"
    )
    assert (cross["cause"], cross["quotes"], cross["doc_user_id"]) == ("erasure", "[]", "u")


@local
async def test_a_cross_scrub_stopped_after_its_stamp_finishes_when_resumed(ch: _Hooked) -> None:
    await _put(ch, _edge())
    ch.refuse = "DELETE"
    with pytest.raises(RuntimeError):
        await steps_lineage.scrub_cross_edges("o", "docs", ch=ch)
    assert await _count(ch, EDGE_NS_EQ, ns="docs") == 1
    assert await steps_lineage.scrub_cross_edges("o", "docs", ch=ch) == 1
    assert await _count(ch, EDGE_NS_EQ, ns="docs") == 0


@local
async def test_a_rewrite_interleaved_with_a_round_is_deleted(ch: _Hooked) -> None:
    await _put(ch, _edge())
    stale = _edge(quotes=(Quote("stale words", None, "", None, None, None, ""),))

    async def stale_rewrite() -> None:
        await _put(ch, stale, V1 + 1)
        assert (await _head(ch))["cause"] == "erasure"

    ch.hooks[("INSERT", 1)] = stale_rewrite  # between the stamp and its delete
    ch.hooks[("DELETE", 1)] = stale_rewrite  # after the delete: the next round's work
    assert await steps_lineage.scrub_user_edges("o", "u", ch=ch) == 1
    assert ch.seen["DELETE"] == 2  # a second round deleted the late rewrite
    assert await _count(ch, "1") == 1
    assert (await _head(ch))["cause"] == "erasure"


@local
async def test_a_key_selected_by_three_rounds_in_a_row_fails_the_step(
    ch: _Hooked, monkeypatch: pytest.MonkeyPatch
) -> None:
    await _put(ch, _edge())

    async def nothing(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(steps_lineage, "_stamp_slice", nothing)
    with pytest.raises(RuntimeError):
        await steps_lineage.scrub_user_edges("o", "u", ch=ch)


LONG = "u" * 200


@pytest.mark.parametrize("scope", ["user", "cross"])
async def test_each_slice_is_stamped_above_its_own_top(scope: str) -> None:
    columns = ("namespace", "agent", "user_id", "session_id", "memory_key", "doc_namespace")
    keys = [
        dict(zip(columns, ("trunk", AGENT, "-", "-", f"k{i}", "docs"), strict=True))
        | {"source_uri": f"{LONG}{i}", "top": 10_000 + i}
        for i in range(1000)
    ]
    ch = RecordingCH().on("AS top FROM loom.decision_sources", keys, times=1)
    ch.on("AS top FROM loom.decision_sources", [])
    if scope == "user":
        n = await steps_lineage.scrub_user_edges("o", "u", ch=ch)
    else:
        n = await steps_lineage.scrub_cross_edges("o", "docs", ch=ch)
    assert n == 1000
    for s in ch.calls:
        for name, value in s.params.items():
            assert len(ch_params.format_bind_value(value).encode()) <= ch_params.FIELD_BYTES, name
    kinds = [s.sql.split()[0] for s in ch.statements()]
    assert kinds[0] == "SELECT" and kinds[-1] == "SELECT"
    stamps = ch.statements()[1:-1]
    assert len(stamps) > 2 and [s.sql.split()[0] for s in stamps] == ["INSERT", "DELETE"] * (
        len(stamps) // 2
    )
    tops = {(k["memory_key"]): k["top"] for k in keys}
    for insert, delete in zip(stamps[::2], stamps[1::2], strict=True):
        assert insert.params["v"] == delete.params["below"]
        assert insert.params["keys"] == delete.params["keys"]
        top = max(tops[key[4]] for key in insert.params["keys"])
        assert insert.params["v"] >= top + steps_lineage.SCRUB_MARGIN


async def _propose(
    ch: KeptCH, proposal_id: str, quoted_in: str, uri: str, doc_user_id: str, version: int
) -> None:
    """A version of a proposal of a `trunk` decision that quotes `uri` of `quoted_in`."""
    row = {
        "org": "o",
        "namespace": "trunk",
        "memory_key": "decision:k",
        "proposal_id": proposal_id,
        "said_at": "2026-01-01 00:00:00",
        "doc_namespace": quoted_in,
        "source_uri": uri,
        "doc_user_id": doc_user_id,
        "quotes": '[{"text": "ship it now"}]',
        "state": "pending",
        "version": version,
    }
    await ch.insert(steps_lineage.PROPOSALS, [row])


@local
async def test_a_user_erasure_deletes_the_proposals_quoting_the_users_documents(
    tmp_path: Path,
) -> None:
    """On the production tables, the delete binds the user's documents by hash: every
    version of a proposal quoting one goes, and so does one naming the user as its
    document's writer, also for a user with no document left. A proposal quoting another
    writer's document, or the user's address in another namespace, stays."""
    ch = KeptCH(tmp_path, ddl("decision_proposals"), ddl("documents"))
    await ch.execute(
        "INSERT INTO loom.documents (org, namespace, source_uri, user_id) VALUES"
        " ('o', 'docs', 'doc.md', 'u'), ('o', 'docs', 'other.md', 'w')"
    )
    for proposal in (
        ("p1", "docs", "doc.md", "", 1),
        ("p1", "docs", "doc.md", "", 2),
        ("p2", "gone", "gone.md", "u", 1),
        ("p3", "docs", "other.md", "", 1),
        ("p4", "elsewhere", "doc.md", "", 1),
        ("p5", "gone", "gone.md", "v", 1),
    ):
        await _propose(ch, *proposal)

    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=ch) == 3
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=ch) == 0
    assert await steps_lineage.delete_proposals_by_user("o", "v", ch=ch) == 1
    left = await ch.query_all(
        f"SELECT DISTINCT proposal_id FROM {steps_lineage.PROPOSALS} ORDER BY proposal_id"
    )
    assert [r["proposal_id"] for r in left] == ["p3", "p4"]


async def test_the_users_documents_are_bound_a_form_field_at_a_time() -> None:
    """A user with more documents than one form field carries: one count a slice, each
    with the user's id, and every slice fits the field."""
    docs = [{"h": 2**63 + i} for i in range(10_000)]
    ch = RecordingCH().on("AS h FROM (SELECT namespace, source_uri FROM loom.documents", docs)
    ch.on("count() AS n FROM loom.decision_proposals", [{"n": 0}])
    assert await steps_lineage.delete_proposals_by_user("o", "u", ch=ch) == 0
    counts = ch.statements("count() AS n FROM loom.decision_proposals")
    assert len(counts) > 2
    assert sorted(h for s in counts for h in s.params["docs"]) == [d["h"] for d in docs]
    for s in counts:
        assert s.params["uid"] == "u"
        assert len(ch_params.format_bind_value(s.params["docs"]).encode()) <= ch_params.FIELD_BYTES


# A census time and the versions on either side of it.
CENSUS = datetime(2026, 10, 17, 8, 0)
BEFORE = steps_lineage.version_at(CENSUS) - 1_000
SINCE = steps_lineage.version_at(CENSUS) + 1_000


def test_version_at_is_nanoseconds_of_utc() -> None:
    assert steps_lineage.version_at(datetime(1970, 1, 1, 0, 0, 1, 5)) == 1_000_005_000


@local
async def test_a_repair_stamps_only_heads_written_before_the_census(ch: _Hooked) -> None:
    """The user's edge written before the census is stamped; one at another address
    written since keeps its quotes, and an older version under it goes."""
    await _put(ch, _edge(), BEFORE)
    later = _edge(source_uri="later.md")
    await _put(ch, later, BEFORE - 5)
    await _put(ch, later, SINCE)
    assert await steps_lineage.count_before("o", "user", "u", verified_at=CENSUS, ch=ch) == 2
    assert await steps_lineage.scrub_user_edges("o", "u", before=CENSUS, ch=ch) == 2
    assert await steps_lineage.count_before("o", "user", "u", verified_at=CENSUS, ch=ch) == 0
    rows = await ch.query_all(
        "SELECT source_uri, cause, quotes, version FROM loom.decision_sources ORDER BY source_uri"
    )
    assert [(r["source_uri"], r["cause"]) for r in rows] == [
        ("doc.md", "erasure"),
        ("later.md", ""),
    ]
    assert rows[1]["version"] == SINCE and rows[1]["quotes"] != "[]"


@local
async def test_a_namespace_repair_deletes_and_scrubs_up_to_the_census(ch: _Hooked) -> None:
    await _put(ch, _edge(namespace="docs"), BEFORE)  # the erased namespace's decision
    await _put(ch, _edge(namespace="docs", key=("docs", AGENT, "-", "-", "decision:new")), SINCE)
    await _put(ch, _edge(), BEFORE)  # another namespace's decision quoting its document
    assert (
        await steps_lineage.count_before("o", "namespace", ["docs"], verified_at=CENSUS, ch=ch) == 2
    )
    await steps_lineage.delete_edges_by_namespace("o", ["docs"], before=CENSUS, ch=ch)
    assert await steps_lineage.scrub_cross_edges("o", ["docs"], before=CENSUS, ch=ch) == 1
    assert (
        await steps_lineage.count_before("o", "namespace", "docs", verified_at=CENSUS, ch=ch) == 0
    )
    rows = await ch.query_all(
        "SELECT namespace, memory_key, cause FROM loom.decision_sources FINAL ORDER BY namespace"
    )
    assert [(r["namespace"], r["memory_key"], r["cause"]) for r in rows] == [
        ("docs", "decision:new", ""),
        ("trunk", "decision:k", "erasure"),
    ]
