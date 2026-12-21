"""Erasure of parse records, anchors, marks and links: a user's rows go by whole key, with
the episodes of the open marks that go, a namespace's with it, the edges naming an erased
document are scrubbed first, a completed erasure's re-verification counts every table and
deletes only what was written before its census, the user's names go blank where the
anchor rules and a repository's documents options record them, and the anchor worker's
cursors stop naming an erased document."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.core import ch_params
from server.erasure.app import saga_steps
from server.erasure.domain.held_scope import DocFilter
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_living_documents as living_steps
from server.knowledge.app import anchor_reconcile
from server.knowledge.domain import marks
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from tests.unit import clickhouse_local
from tests.unit.ch_fake import RecordingCH

ANCHOR_KEY = ("acme-billing", "src/billing.py", "charge", "docs", "doc://b.md", "a1")
OPEN_KEY = ("docs", "doc://c.md", "s1", "code")
EPISODE = "6f1c3a4e-1b2c-4d5e-8f90-123456789abc"
OWN_EPISODE = "0b1c3a4e-1b2c-4d5e-8f90-123456789abc"
# the predicate of the repositories' options that name the user as a setter
_SETTER = "JSONExtractString(detail, 'auto_anchors_set_by')"
EDGE = "1d2c3a4e-1b2c-4d5e-8f90-123456789abc"
EDGE_KEY = ("docs", "doc://e.md", "derived_from", EDGE)
ENDED_KEY = ("notes", "doc://ended.md", "derived_from", "2e3c3a4e-1b2c-4d5e-8f90-123456789abc")
ERASED = "docs/decision:00112233445566ff"
KEPT = "team-arch/decision:8899aabbccddeeff"
MARK_ID = "3f1c3a4e-1b2c-4d5e-8f90-123456789abc"


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    ran: list[tuple[str, str, dict[str, Any]]] = []

    async def delete(table: str, *, where: str, params: dict[str, Any], ch: Any) -> None:
        ran.append((table, where, params))

    monkeypatch.setattr(erasure_mutations, "run_lightweight_delete", delete)
    return ran


def _row(table: str, key: tuple[str, ...]) -> dict[str, str]:
    return dict(zip(living_steps.SORT_KEYS[table], key, strict=True))


def _user_ch(
    *,
    parses: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    anchors: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    open_marks: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    episodes: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    of_open: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    links: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    ended: list[tuple[str, ...]] = (),  # type: ignore[assignment]
    scrubbed: list[tuple[str, str]] = (),  # type: ignore[assignment]
    targets: list[tuple[str, int]] = (),  # type: ignore[assignment]
    n: int = 1,
    cursors: list[dict[str, Any]] | None = None,
    rules: int = 0,
    setters: int = 0,
    resting: list[tuple[str, str]] = (),  # type: ignore[assignment]
    marked: list[tuple[str, str]] = (),  # type: ignore[assignment]
    decision_open: list[dict[str, Any]] = (),  # type: ignore[assignment]
    decision_episodes: list[dict[str, Any]] = (),  # type: ignore[assignment]
) -> RecordingCH:
    """A store whose user reads answer these keys (`ended`: the edges whose newest version
    still names the user's documents), `scrubbed` pages and the target keys of the
    user's documents (`targets`), whose counts answer `n`, and whose `rules` rows,
    `setters` repositories' documents options and scrubbed edges naming the user stop
    naming them once rewritten."""
    pages = [{"namespace": ns, "source_uri": uri} for ns, uri in scrubbed]
    keys = [{"target_namespace": ns, "target_key": k} for ns, k in targets]
    ch = RecordingCH()
    _decision_routes(ch, resting, marked, decision_open, decision_episodes)
    return (
        ch.on("SELECT DISTINCT target_namespace, target_key FROM loom.document_link_targets", keys)
        .on("FROM loom.document_rules FINAL", [{"n": rules}], times=1)
        .on("FROM loom.document_rules FINAL", [{"n": 0}])
        .on(_SETTER, [{"n": setters}], times=1)
        .on(_SETTER, [{"n": 0}])
        .on("SELECT DISTINCT namespace, source_uri FROM loom.document_links FINAL", pages)
        .on("edge_id FROM loom.document_links FINAL", [_row(living_steps.LINKS, k) for k in ended])
        .on("SELECT count() AS n FROM loom.document_links FINAL", [{"n": len(pages)}], times=1)
        .on("SELECT count() AS n FROM loom.document_links FINAL", [{"n": 0}])
        .on("SELECT count() AS n", [{"n": n}])
        .on("FROM loom.document_links WHERE", [_row(living_steps.LINKS, k) for k in links])
        .on("FROM loom.code_index_state", cursors or [])
        .on("FROM loom.document_parses WHERE", [_row(living_steps.PARSES, k) for k in parses])
        .on("FROM loom.document_anchors WHERE", [_row(living_steps.ANCHORS, k) for k in anchors])
        .on(
            "SELECT DISTINCT namespace, source_uri, cause, mark_id FROM loom.document_open_marks",
            [_row(living_steps.MARKS, k) for k in of_open],
        )
        .on(
            "FROM loom.document_open_marks WHERE",
            [_row(living_steps.OPEN_MARKS, k) for k in open_marks],
        )
        .on("FROM loom.document_marks WHERE", [_row(living_steps.MARKS, k) for k in episodes])
    )


def _decision_routes(
    ch: RecordingCH,
    resting: Any,
    marked: Any,
    decision_open: list[dict[str, Any]],
    decision_episodes: list[dict[str, Any]],
) -> None:
    """The rests_on pages read, the mark tables' page reads, the decision rows the scrub
    reads and the counts of its rewrites (each row stops matching once rewritten)."""
    pages = [{"namespace": ns, "source_uri": uri} for ns, uri in resting]
    found = [{"namespace": ns, "source_uri": uri} for ns, uri in marked]
    ch.on("SELECT DISTINCT namespace, source_uri FROM loom.document_link_targets", pages)
    ch.on("FROM loom.document_open_marks\nPREWHERE", found)
    ch.on("FROM loom.document_marks\nPREWHERE", [])
    for table, rows in (
        ("document_open_marks", decision_open),
        ("document_marks", decision_episodes),
    ):
        ch.on(f"parts FROM loom.{table} FINAL", rows)
        ch.on(f"SELECT count() AS n FROM loom.{table} FINAL", [{"n": len(rows)}], times=1)
        ch.on(f"SELECT count() AS n FROM loom.{table} FINAL", [{"n": 0}])


async def test_a_users_rows_go_by_whole_key(deletes: list[Any]) -> None:
    """Every version of a key goes, whoever wrote it: deleting only the user's versions
    would let FINAL serve an older one again. The episodes of an open mark that goes go
    with it, as do the user's own episodes and mark events."""
    ch = _user_ch(
        parses=[("docs", "doc://a.md")],
        anchors=[ANCHOR_KEY],
        open_marks=[OPEN_KEY],
        of_open=[("docs", "doc://c.md", "code", EPISODE)],
        episodes=[("docs", "doc://d.md", "source", OWN_EPISODE)],
        links=[EDGE_KEY],
        scrubbed=[("notes", "doc://built.md")],
        n=2,
    )
    n, touched = await living_steps.delete_by_user("acme", ["ada", "ada@example.com"], ch=ch)
    assert n == 2 * 9
    assert touched == {
        ("docs", "doc://a.md"),
        ("docs", "doc://b.md"),
        ("docs", "doc://c.md"),
        ("docs", "doc://d.md"),
        ("docs", "doc://e.md"),
        ("notes", "doc://built.md"),  # its edge to the user's document names nothing now
    }
    (parses_read,) = ch.statements(
        "SELECT DISTINCT namespace, source_uri FROM loom.document_parses"
    )
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in parses_read.sql
    assert parses_read.params == {"org": "acme", "uids": ["ada", "ada@example.com"]}
    assert [(t, p.get("keys")) for t, _, p in deletes] == [
        ("loom.document_parses", [("docs", "doc://a.md")]),
        ("loom.document_anchors", [ANCHOR_KEY]),
        ("loom.document_open_marks", [OPEN_KEY]),
        (
            "loom.document_marks",
            [
                ("docs", "doc://c.md", "code", EPISODE),
                ("docs", "doc://d.md", "source", OWN_EPISODE),
            ],
        ),
        ("loom.document_mark_events", None),
        # an edge the user wrote a version of goes whole, from both tables, and so does
        # every version naming one of the user's documents
        ("loom.document_links", [EDGE_KEY]),
        ("loom.document_links", None),
        ("loom.document_link_targets", [EDGE_KEY]),
        ("loom.document_link_targets", None),
    ]
    keyed = [d for d in deletes if d[2].get("keys")]
    for _, where, _ in keyed:
        assert "user_id" not in where
    (_, events_where, _) = deletes[4]
    # an event is a row of its own: the user's go, by the user's spellings
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in events_where
    named = [w for t, w, p in deletes if t in living_steps.LINK_TABLES and "keys" not in p]
    assert all("lowerUTF8(target_user_id) IN {uids:Array(String)}" in w for w in named)
    # the other writers' edges to the user's documents were scrubbed first
    (scrub,) = ch.statements("INSERT INTO loom.document_links", kind="execute")
    assert "'' AS target_uri, toUInt64(0) AS target_key" in scrub.sql
    assert "NOT (lowerUTF8(user_id) IN {uids:Array(String)})" in scrub.sql


async def test_an_ended_edge_still_naming_the_users_document_goes_whole(
    deletes: list[Any],
) -> None:
    """The scrub leaves an ended edge, whose newest version names the user's document
    while an older one may name it live under its earlier owner: the edge goes whole,
    from both tables, so FINAL never serves that older version again."""
    ch = _user_ch(ended=[ENDED_KEY])
    _, touched = await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    (read,) = ch.statements("edge_id FROM loom.document_links FINAL")
    assert "lowerUTF8(target_user_id) IN {uids:Array(String)}" in read.sql
    keyed = [(t, p["keys"]) for t, _, p in deletes if "keys" in p]
    assert keyed == [(t, [ENDED_KEY]) for t in living_steps.LINK_TABLES]
    assert touched == {("notes", "doc://ended.md")}


async def test_a_users_names_are_blanked_in_the_rules_rows_that_hold_them(
    deletes: list[Any],
) -> None:
    """A namespace's rules row outlives its setter: the user's identity tuple and the
    setter names that are theirs, a protected prefix's among them, go blank, and the rest
    of the row stays (the prefix stays protected)."""
    ch = _user_ch(rules=1)
    await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    (rewrite,) = ch.statements("INSERT INTO loom.document_rules", kind="execute")
    assert "if(auto_anchors_set_by IN {actors:Array(String)}, ''" in rewrite.sql
    assert "arrayExists(p -> has({actors:Array(String)}, p.set_by), protected_prefixes)" in (
        rewrite.sql
    )
    assert "(p.prefix, if(has({actors:Array(String)}, p.set_by), '', p.set_by)," in rewrite.sql
    assert "if(lowerUTF8(user_id) IN {uids:Array(String)}, '-', user_id)" in rewrite.sql
    assert rewrite.params == {
        "org": "acme",
        "uids": ["ada"],
        "actors": ["human:ada", "human:user:ada", "process:ada"],
    }


async def test_a_users_name_is_blanked_where_a_repository_records_them_as_a_setter(
    deletes: list[Any],
) -> None:
    """A repository's documents options outlive the setter of their switches: the
    setter's name and client are merged blank into them, the rest kept, at a version
    past the stored one."""
    ch = _user_ch(setters=1)
    await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    (rewrite,) = ch.statements("INSERT INTO loom.code_index_state", kind="execute")
    assert "jsonMergePatch(detail, {unset:String}) AS detail" in rewrite.sql
    assert "greatest(version + 1, " in rewrite.sql
    assert rewrite.params["actors"] == ["human:ada", "human:user:ada", "process:ada"]
    unset = json.loads(rewrite.params["unset"])
    assert unset == {"auto_anchors_set_by": "", "auto_anchors_channel": ""}


async def test_a_setter_rewrite_that_did_not_land_fails_the_step() -> None:
    """Options that still name the user once rewritten (a set_documents call that read
    them before the rewrite and wrote them after it, or a replica behind the newest
    version) fail the step, so the saga runs it again."""
    ch = RecordingCH().on(_SETTER, [{"n": 1}])
    with pytest.raises(RuntimeError, match="1 of 1 rows still match"):
        await living_steps.scrub_repository_setters("acme", ["ada"], ch=ch)


async def test_a_repair_deletes_only_what_was_written_before_the_census(
    deletes: list[Any],
) -> None:
    """A re-verified user erasure (`before`): each table's keys are those the user wrote
    before the census, every delete keeps what anyone wrote since, and the user's names
    are blanked only in the rules rows and repository options written before it."""
    cut = datetime(2026, 1, 5, 12, 0)
    ch = _user_ch(
        parses=[("docs", "doc://a.md")],
        anchors=[ANCHOR_KEY],
        open_marks=[OPEN_KEY],
        of_open=[("docs", "doc://c.md", "code", EPISODE)],
        episodes=[("docs", "doc://d.md", "source", OWN_EPISODE)],
        rules=1,
    )
    await living_steps.delete_by_user("acme", ["ada"], before=cut, ch=ch)
    version_cut = "version < toUnixTimestamp64Nano({cut:DateTime64(3)})"
    for read in ch.statements("SELECT DISTINCT"):
        bound = "at < {cut" if "document_mark_events" in read.sql else version_cut
        assert bound in read.sql and read.params["cut"] == cut
    assert [t for t, _, _ in deletes] == [*living_steps.LIVING_TABLES, *living_steps.LINK_TABLES]
    for table, where, params in deletes:
        bound = "at < {cut" if table == living_steps.MARK_EVENTS else version_cut
        assert bound in where and params["cut"] == cut
    (rewrite,) = ch.statements("INSERT INTO loom.document_rules", kind="execute")
    (setters,) = ch.statements(_SETTER)
    for scrub in (rewrite, setters):
        assert version_cut in scrub.sql and scrub.params["cut"] == cut


async def test_a_users_keys_are_cut_to_what_one_form_field_carries(deletes: list[Any]) -> None:
    """ClickHouse refuses a bound parameter past `http_max_field_value_size`: the keys
    are cut by their rendered width, not by count."""
    path = "src/" + "billing/" * 20 + "charge.py"
    keys = [(*ANCHOR_KEY[:1], path, *ANCHOR_KEY[2:-1], f"a{i:023x}") for i in range(1_000)]
    ch = _user_ch(anchors=keys, n=1)
    n, touched = await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    anchor_deletes = [p["keys"] for t, _, p in deletes if t == "loom.document_anchors"]
    assert len(anchor_deletes) > 1 and [k for part in anchor_deletes for k in part] == keys
    assert all(ch_params.fits(part) for part in anchor_deletes)
    assert touched == {("docs", "doc://b.md")}
    # one anchor delete a statement, the user's events and the link rows naming their
    # documents
    assert n == len(anchor_deletes) + 1 + 2


async def test_a_key_no_row_holds_any_more_runs_no_delete(deletes: list[Any]) -> None:
    ch = _user_ch(parses=[("docs", "doc://a.md")], n=0)
    assert await living_steps.delete_by_user("acme", ["ada"], ch=ch) == (
        0,
        {("docs", "doc://a.md")},
    )
    assert deletes == []


async def test_count_before_reads_every_table_in_the_erasures_scope() -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 4}])
    cut = datetime(2026, 1, 5, tzinfo=UTC)
    counted = [*living_steps.LIVING_TABLES, *living_steps.LINK_TABLES]
    tables = len(counted)
    assert (
        await living_steps.count_before(
            "acme", "user", "ada", spellings=["ada"], verified_at=cut, ch=ch
        )
        == 4 * tables
    )
    assert (
        await living_steps.count_before(
            "acme", "namespace", ["docs", "notes"], spellings=[], verified_at=cut, ch=ch
        )
        == 4 * tables
    )
    read = [s.sql.split("FROM ")[1].split()[0] for s in ch.statements("SELECT count()")]
    assert read == counted * 2
    counts = ch.statements("SELECT count()")
    user, ns = counts[0], counts[tables]
    # a link row is in scope when its page is, or when it names a document that is
    links = [s.sql for s in counts if "loom.document_link" in s.sql]
    assert all("lowerUTF8(target_user_id) IN" in sql for sql in links[:2])
    assert all("target_namespace IN {ns:Array(String)}" in sql for sql in links[2:])
    assert user.params == {"uids": ["ada"], "org": "acme", "cut": cut}
    assert ns.params == {"ns": ["docs", "notes"], "org": "acme", "cut": cut}
    # an event has no version: its time bounds it
    events = [s.sql for s in counts if "loom.document_mark_events" in s.sql]
    assert all("at < {cut:DateTime64(3)}" in sql for sql in events)


@pytest.mark.parametrize("before", [None, datetime(2026, 1, 5, 12, 0)])
async def test_another_writers_document_names_erased_in_place_of_the_user(
    monkeypatch: pytest.MonkeyPatch, before: datetime | None
) -> None:
    """The documents step rewrites every version (no FINAL) of any writer's document that
    names the user as its publisher from a draft, its protector or the reviewer of its
    hidden passages, each column to ERASED only where it names them; a re-verified erasure
    (`before`) only a publish, a protection or a review before its census."""
    ran: list[dict[str, Any]] = []

    async def mutate(table: str, **kw: Any) -> int:
        ran.append({"table": table, **kw})
        return 2

    monkeypatch.setattr(living_steps, "count_then_mutate", mutate)
    n = await living_steps.scrub_document_people("acme", ["ada"], before=before, ch=object())
    (call,) = ran
    assert (n, call["table"], call["final"]) == (2, "loom.documents", False)
    # a person, an end user and a service account under one of the user's spellings
    for column in ("published_by", "protected_by", "hidden_visible_by"):
        named = f"replaceRegexpOne({column}, '^(human:(user:)?|process:)', '')"
        assert named in call["count_where"], column
        assert f"{column} = if(" in call["mutation"], column
        assert f", '<erased>', {column})" in call["mutation"], column
    assert call["count_where"] == call["mutation_where"]
    if before is None:
        assert "cut" not in call["params"] and "{cut" not in call["mutation"]
    else:
        assert call["params"]["cut"] == before
        for set_at in ("ingested_at", "protected_at", "hidden_visible_at"):
            assert f"{set_at} < {{cut:DateTime64(3)}}" in call["mutation"], set_at
    assert call["params"]["spellings"] == ["ada"]


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_documents_naming_the_user_are_read_once_each_under_the_filter(
    tmp_path: Path,
) -> None:
    """Fails when the read of the documents a user erasure rewrites lists an address
    once per version, misses one that names the user only on an older version or in one
    of the three columns, lists one that names another person or holds `<erased>`,
    reads another org, or leaves the block's legal-hold filter out: under a release
    leg's include filter it answers the filter's addresses alone."""
    ch = clickhouse_local.KeptCH(
        tmp_path,
        clickhouse_local.ddl("documents"),
        # A table setting, since `SYSTEM STOP MERGES` ends with its clickhouse-local
        # process and each statement is one: a background merge in any of them would
        # fold an address's versions into its newest.
        "ALTER TABLE loom.documents MODIFY SETTING max_bytes_to_merge_at_max_space_in_pool = 1",
    )
    ana = "human:Ana@Example.com"

    def version(namespace: str, uri: str, version: int, org: str = "acme", **named: str) -> Any:
        row = DocumentRow(
            org=org,
            namespace=namespace,
            source_uri=uri,
            doc_id=f"{namespace}-{uri}-{version}",
            content="text",
            version=version,
            user_id="bo",
            ingested_at=datetime(2026, 1, 1),
            **named,
        )
        return documents_repo.build_document_row(row)

    # One insert a version: versions of an address in one block are merged as it lands.
    for rows in (
        [
            version("docs", "kb://a.md", 1, protected_by=ana),
            # Named on an older version only: FINAL would not find it.
            version("docs", "kb://old.md", 1, hidden_visible_by="process:ana@example.com"),
            version("team", "kb://a.md", 1, published_by="human:user:ana@example.com"),
            version("docs", "kb://erased.md", 1, protected_by="<erased>"),
            version("docs", "kb://bo.md", 1, protected_by="human:bo@example.com"),
            # An address `acme` has no document at: a read across orgs would list it.
            version("docs", "kb://elsewhere.md", 1, org="other", protected_by=ana),
        ],
        [
            version("docs", "kb://a.md", 2, protected_by=ana, published_by=ana),
            version("docs", "kb://old.md", 2),
        ],
        [version("docs", "kb://a.md", 3, protected_by=ana)],
    ):
        await ch.insert("loom.documents", rows)
    # An unforced merge: without the setting it folds the versions, and the count says so.
    await ch.execute("OPTIMIZE TABLE loom.documents")
    stored = await ch.query_one("SELECT count() AS n FROM loom.documents")
    assert int(stored["n"]) == 9  # every version is a row of its own
    spellings = ["ana@example.com"]
    read = living_steps.documents_naming
    found = await read("acme", spellings, ch=ch)  # type: ignore[arg-type]
    assert sorted(found) == [("docs", "kb://a.md"), ("docs", "kb://old.md"), ("team", "kb://a.md")]

    waiting = ("docs", "kb://a.md")
    key = await ch.query_one(
        "SELECT cityHash64({ns:String}, {uri:String}) AS k", {"ns": waiting[0], "uri": waiting[1]}
    )
    only = DocFilter(mode="include", doc_keys=((int(key["k"]),),), docs=(waiting,))
    with erasure_mutations.doc_filter_scope(only):  # a release leg's filter
        assert await read("acme", spellings, ch=ch) == [waiting]  # type: ignore[arg-type]
    held = DocFilter(mode="exclude", doc_keys=((int(key["k"]),),), docs=(waiting,))
    with erasure_mutations.doc_filter_scope(held):  # a saga's: the held document is skipped
        kept = await read("acme", spellings, ch=ch)  # type: ignore[arg-type]
    assert sorted(kept) == [("docs", "kb://old.md"), ("team", "kb://a.md")]


def test_the_census_counts_a_document_naming_the_user_in_any_person_column() -> None:
    """A person names themself on another writer's document by publishing it from a
    draft, protecting it or showing its hidden passages: the census of a user erasure
    reads each of those columns, as the documents step rewrites them."""
    from server.erasure.domain.scopes import PERSON_COLUMNS
    from server.erasure.store import census
    from server.erasure.store.predicates import DOCUMENT_PERSON, names_user

    assert set(PERSON_COLUMNS) == {"published_by", "protected_by", "hidden_visible_by"}
    assert all(names_user(column) in DOCUMENT_PERSON for column in PERSON_COLUMNS)
    (documents,) = [s for s in census._CENSUS if s.table == "loom.documents"]
    assert DOCUMENT_PERSON in documents.user_pred


def _cursor(key: str, value: dict[str, Any], version: int = 3) -> dict[str, Any]:
    return {"state_key": key, "state_value": json.dumps(value), "version": version}


async def test_the_anchor_cursors_that_name_an_erased_document_stop_naming_it() -> None:
    """A cursor's current version is rewritten without the document and every older
    version deleted; a focus item left empty and a tombstone purge cursor that names it
    go whole; a cursor that names another document is left."""
    erased = ("docs", "doc://gone.md")
    ch = RecordingCH().on(
        "FROM loom.code_index_state",
        [
            _cursor("reconcile/acme", {"after": list(erased), "reparsed_in_cycle": 2}),
            _cursor("seen/acme/acme-billing", {"after": ["src/a.py", "f", *erased, "k"]}),
            _cursor("retry/acme/acme-billing", {"docs": [list(erased), ["docs", "doc://b.md"]]}),
            _cursor("focus/acme/d/1", {"docs": [list(erased)], "since": "x"}),
            _cursor("purge/loom.document_parses/acme", {"after": list(erased)}),
            _cursor("purge/loom.document_open_marks/acme", {"after": [*erased, "s1", "code"]}),
            _cursor(
                "purge/loom.document_anchors/acme", {"after": ["c", "p", "q", "docs", "b", "k"]}
            ),
            _cursor("purge/loom.document_links/acme", {"after": [*erased, "derived_from", EDGE]}),
            _cursor(
                "purge/loom.document_link_targets/acme",
                {"after": ["notes", 7, "derived_from", "docs", "doc://b.md", EDGE]},
            ),
            _cursor("links", {"org": "acme", "after": [*erased, "derived_from", EDGE], "wrote": 1}),
        ],
    )
    await living_steps.scrub_anchor_cursors("acme", set(), {erased}, ch=ch)
    (read,) = ch.statements("FROM loom.code_index_state", kind="query_all")
    assert read.params["purge"] == [
        "purge/loom.document_parses/acme",
        "purge/loom.document_anchors/acme",
        "purge/loom.document_open_marks/acme",
        "purge/loom.document_links/acme",
        "purge/loom.document_link_targets/acme",
    ]
    assert read.params["links"] == "links" and read.params["org"] == "acme"
    written = {
        r["state_key"]: json.loads(r["state_value"]) for r in ch.inserted("loom.code_index_state")
    }
    assert written == {
        "reconcile/acme": {"after": ["docs", ""], "reparsed_in_cycle": 2},
        "seen/acme/acme-billing": {"after": ["src/a.py", "f", "docs", "", ""]},
        "retry/acme/acme-billing": {"docs": [["docs", "doc://b.md"]]},
        # an edge id has no empty value: the links leg pages the org again
        "links": {"org": "acme", "after": None, "wrote": 1},
    }
    dropped = sorted(s.params["key"] for s in ch.statements("DELETE FROM loom.code_index_state"))
    assert dropped == sorted(
        [
            "reconcile/acme",
            "seen/acme/acme-billing",
            "retry/acme/acme-billing",
            "focus/acme/d/1",
            "purge/loom.document_parses/acme",
            "purge/loom.document_open_marks/acme",
            "purge/loom.document_links/acme",
            "links",
        ]
    )
    assert all(s.params["v"] == 4 for s in ch.statements("DELETE FROM loom.code_index_state"))


async def test_a_user_erasure_drops_a_purge_cursor_holding_its_documents_target_key(
    deletes: list[Any],
) -> None:
    """A target key is a hash of the address it names: the reverse table's purge cursor
    that stopped at one of the erased user's documents goes whole, one at another
    document's key stays."""
    erased_at = ["docs", 7, "derived_from", "notes", "doc://p.md", EDGE]
    ch = _user_ch(
        targets=[("docs", 7)],
        cursors=[_cursor("purge/loom.document_link_targets/acme", {"after": erased_at})],
    )
    await living_steps.delete_by_user("acme", ["ada"], ch=ch)
    (read,) = ch.statements("SELECT DISTINCT target_namespace, target_key")
    assert "lowerUTF8(target_user_id) IN {uids:Array(String)}" in read.sql
    (dropped,) = ch.statements("DELETE FROM loom.code_index_state")
    assert dropped.params["key"] == "purge/loom.document_link_targets/acme"
    kept = {"after": ["docs", 8, *erased_at[2:]]}
    assert (
        living_steps._cursor_scrubbed(
            "purge/loom.document_link_targets/acme", kept, lambda ns, uri: False, {("docs", 7)}
        )
        is None
    )


async def test_a_namespaces_rows_and_the_edges_naming_its_documents_go(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The edges other namespaces' pages hold to its documents are scrubbed before the
    link tables lose every row the namespace declares or names, so no page keeps an
    address of an erased document."""
    scoped: list[tuple[str, str, Any]] = []

    async def delete_scoped(table: str, *, scope_where: str, params: Any, **_: Any) -> int:
        scoped.append((table, scope_where, params["ns"]))
        return 1

    monkeypatch.setattr(living_steps, "delete_scoped", delete_scoped)
    ch = _user_ch(scrubbed=[("notes", "doc://built.md")])
    n, scrubbed = await living_steps.delete_by_namespace("acme", ["docs", "kb"], ch=ch)
    assert scrubbed == {("notes", "doc://built.md")}
    assert n == len(scoped) == len(living_steps.LIVING_TABLES) + 3
    links = {t: w for t, w, _ in scoped if t in living_steps.LINK_TABLES}
    assert set(links) == set(living_steps.LINK_TABLES)
    assert all("target_namespace = {ns:String}" in w for w in links.values())
    assert {ns == ["docs", "kb"] for _, _, ns in scoped} == {True}
    (pages,) = ch.statements("SELECT DISTINCT namespace, source_uri FROM loom.document_links")
    assert "target_namespace IN {ns:Array(String)}" in pages.sql
    assert "NOT (namespace IN {ns:Array(String)})" in pages.sql
    assert f"FROM {living_steps.LINK_TARGETS}" in pages.sql
    (scrub,) = ch.statements("INSERT INTO loom.document_links", kind="execute")
    assert "'' AS target_uri, toUInt64(0) AS target_key" in scrub.sql
    assert scrub.params["ns"] == ["docs", "kb"]


def _decision_part(key: str, *, successor: str = "") -> marks.Part:
    change = marks.PartChange(
        key=key,
        kind="decision",
        channel="frontmatter",
        declared="",
        state="superseded" if successor else "revised",
        change_kind="",
        commit="",
        author="",
        place=None,
        was=None,
        successor=successor,
    )
    return marks._new_part(change, datetime(2026, 12, 1, 12, 0, 0))


def _decision_row(*parts: marks.Part, uri: str = "doc://rests.md") -> dict[str, Any]:
    return {
        "namespace": "notes",
        "source_uri": uri,
        "mark_id": MARK_ID,
        "parts": marks.encode_parts(parts),
    }


async def test_the_pages_resting_on_an_erased_namespace_are_found() -> None:
    """Fails when a page of another namespace with a rests_on edge into the erased
    namespaces is not found for the step to settle, or the read counts pages of the
    erased namespaces or edges of another kind."""
    ch = _user_ch(resting=[("notes", "doc://rests.md")])
    pages = await living_steps.resting_pages_by_namespace("acme", ["docs", "kb"], ch=ch)
    assert pages == {("notes", "doc://rests.md")}
    (read,) = ch.statements("SELECT DISTINCT namespace, source_uri FROM loom.document_link_targets")
    assert "kind = 'rests_on'" in read.sql
    assert "NOT (namespace IN {ns:Array(String)})" in read.sql
    assert read.params["ns"] == ["docs", "kb"]


async def test_the_pages_resting_on_an_erased_namespace_are_found_from_the_mark_rows() -> None:
    """Fails when a page whose decision mark rows name an erased address, with no link
    row left, is not found, or the mark rows are read by anything other than the opening
    of a quoted address in an erased namespace."""
    ch = _user_ch(marked=[("notes", "doc://old.md")])
    pages = await living_steps.resting_pages_by_namespace("acme", ["docs", "kb"], ch=ch)
    assert pages == {("notes", "doc://old.md")}
    reads = ch.statements("SELECT DISTINCT namespace, source_uri FROM loom.document_")
    marked = [r for r in reads if "PREWHERE" in r.sql]
    assert [r.sql.split("FROM ")[1].split()[0] for r in marked] == [
        living_steps.OPEN_MARKS,
        living_steps.MARKS,
    ]
    for read in marked:
        assert "FINAL" not in read.sql
        assert "cause = 'decision'" in read.sql
        assert read.params["needles"] == ['"docs/decision:', '"kb/decision:']


async def test_a_release_run_finds_no_resting_page() -> None:
    """Fails when a release runner's or an erasable page's run reads the pages resting
    on the namespace: the erasure's own run found and settled them."""
    from server.erasure.domain.held_scope import DocFilter
    from server.erasure.store import mutations

    ch = _user_ch(resting=[("notes", "doc://rests.md")])
    page = DocFilter(mode="include", doc_keys=((13,),), docs=(("docs", "doc://free"),))
    with mutations.doc_filter_scope(page):
        assert await living_steps.resting_pages_by_namespace("acme", "docs", ch=ch) == set()
    assert ch.calls == []


async def test_the_namespace_scrub_rewrites_its_addresses_only() -> None:
    """Fails when an erased address stays in a resting page's decision parts, or an
    address of another namespace is scrubbed."""
    row = _decision_row(_decision_part(KEPT, successor=ERASED), _decision_part(ERASED))
    ch = _user_ch(decision_open=[row])
    await living_steps.scrub_namespace_addresses(
        "acme", [("notes", "doc://rests.md")], "docs", ch=ch
    )
    (write,) = ch.statements("INSERT INTO loom.document_open_marks", kind="execute")
    assert write.params["ids"] == [MARK_ID]
    assert write.params["docs"] == [("notes", "doc://rests.md")]
    parts = marks.decode_parts(write.params["vals"][0])
    assert [p["key"] for p in parts] == [KEPT, "erased:1"]
    assert parts[0]["successor"] == ""
    assert "'process:erasure' AS actor" in write.sql
    assert not ch.statements("INSERT INTO loom.document_marks", kind="execute")


async def test_the_scrub_reads_closed_open_marks_rows() -> None:
    """Fails when the scrub skips a tombstoned open-marks row or a closed episode (a
    closed part keeps its address for good), or drops a row's tombstone on rewrite."""
    row = _decision_row(_decision_part(ERASED))
    ch = _user_ch(decision_open=[row], decision_episodes=[row])
    await living_steps.scrub_namespace_addresses(
        "acme", [("notes", "doc://rests.md")], "docs", ch=ch
    )
    reads = ch.statements("toString(mark_id) AS mark_id, parts FROM loom.document_")
    assert len(reads) == 2
    assert all("tombstoned_at" not in r.sql for r in reads)
    writes = ch.statements("SELECT * REPLACE", kind="execute")
    tables = [w.sql.split()[2] for w in writes if "transform(toString(mark_id)" in w.sql]
    assert tables == [living_steps.OPEN_MARKS, living_steps.MARKS]
    assert all("tombstoned_at" not in w.sql for w in writes)


async def test_a_repair_finds_resting_pages_by_link_rows_alone() -> None:
    """Fails when a repair (`before`) reads mark rows by namespace: an address written
    again since holds a row, and the repair judges addresses by their state
    (`scrub_decision_addresses`)."""
    ch = _user_ch(resting=[("notes", "doc://rests.md")])
    cut = datetime(2026, 12, 1, tzinfo=UTC)
    pages = await living_steps.resting_pages_by_namespace("acme", ["docs"], before=cut, ch=ch)
    assert pages == {("notes", "doc://rests.md")}
    (read,) = ch.statements("SELECT DISTINCT namespace, source_uri FROM loom.document_link_targets")
    assert read.params["cut"] == cut
    assert not [c for c in ch.calls if "PREWHERE" in c.sql]


async def test_the_pages_whose_rests_on_edges_a_user_erasure_deletes_are_found() -> None:
    """Fails when a page with a rests_on edge the user wrote, or naming a decision of the
    user, is not found for the step to settle before its link rows go, or the read takes
    another kind's edges."""
    ch = RecordingCH().on(
        "SELECT DISTINCT namespace, source_uri FROM loom.document_links WHERE",
        [{"namespace": "notes", "source_uri": "doc://rests.md"}],
    )
    cut = datetime(2026, 12, 1, tzinfo=UTC)
    pages = await living_steps.resting_pages_by_user("acme", ["ada"], before=cut, ch=ch)
    assert pages == {("notes", "doc://rests.md")}
    (read,) = ch.calls
    assert "FINAL" not in read.sql and "kind = 'rests_on'" in read.sql
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in read.sql
    assert "lowerUTF8(target_user_id) IN {uids:Array(String)}" in read.sql
    assert (read.params["uids"], read.params["cut"]) == (["ada"], cut)


async def test_scrub_decision_addresses_rewrites_the_named_addresses_only() -> None:
    """Fails when an address of the same namespace that holds a row again is scrubbed
    beside the named one, a row naming none of them is rewritten, or the read matches
    anything other than the exact quoted addresses."""
    again = "docs/decision:aaaaaaaaaaaaaaaa"
    named = _decision_row(_decision_part(ERASED), _decision_part(again))
    other = {**_decision_row(_decision_part(again), uri="doc://other.md"), "mark_id": EDGE}
    ch = RecordingCH()
    _decision_routes(ch, [], [], [named, other], [])
    pages = [("notes", "doc://rests.md"), ("notes", "doc://other.md")]
    n = await living_steps.scrub_decision_addresses("acme", pages, [ERASED], ch=ch)
    assert n == 2  # the fake's count answers every row it was given
    (read, _) = ch.statements("AS mark_id, parts FROM loom.document_")
    assert read.params["needles"] == [json.dumps(ERASED)]
    (write,) = ch.statements("INSERT INTO loom.document_open_marks", kind="execute")
    assert write.params["ids"] == [MARK_ID]
    parts = marks.decode_parts(write.params["vals"][0])
    assert [p["key"] for p in parts] == ["erased:0", again]
    assert await living_steps.scrub_decision_addresses("acme", pages, [], ch=ch) == 0


async def test_the_erasure_steps_queue_settle_items_before_their_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when an erasure step queues the settle of the pages resting on its scope
    after a write that leaves no row naming them (a retried step would find none, and
    their parts would stay open), the namespace step scrubs after its deletes, or a step
    does not settle the resting and touched pages again after its deletes (an item
    served while they run reads an edge they then change)."""
    ran: list[tuple[Any, ...]] = []
    resting, built = {("notes", "doc://b.md"), ("notes", "doc://a.md")}, ("notes", "doc://c.md")

    async def focus(org: str, *, documents: Any, **kw: Any) -> None:
        ran.append(("focus", documents, kw))

    async def resting_by_ns(org: str, namespace: Any) -> set[tuple[str, str]]:
        return set(resting)

    async def resting_by_user(org: str, spellings: Any) -> set[tuple[str, str]]:
        assert spellings == ["ana", "ana@example.com"]
        return set(resting)

    async def scrub(org: str, pages: Any, namespace: Any) -> int:
        ran.append(("scrub", sorted(pages)))
        return 1

    async def by_ns(org: str, namespace: Any) -> tuple[int, set[tuple[str, str]]]:
        ran.append(("delete",))
        return 3, {("notes", "doc://a.md"), built}

    async def by_user(org: str, spellings: Any) -> tuple[int, set[tuple[str, str]]]:
        ran.append(("delete",))
        return 2, {("notes", "doc://b.md"), built}

    async def spellings(org: str, user_id: str) -> list[str]:
        return [user_id, f"{user_id}@example.com"]

    monkeypatch.setattr(anchor_reconcile, "focus", focus)
    monkeypatch.setattr(living_steps, "resting_pages_by_namespace", resting_by_ns)
    monkeypatch.setattr(living_steps, "resting_pages_by_user", resting_by_user)
    monkeypatch.setattr(living_steps, "scrub_namespace_addresses", scrub)
    monkeypatch.setattr(living_steps, "delete_by_namespace", by_ns)
    monkeypatch.setattr(living_steps, "delete_by_user", by_user)
    monkeypatch.setattr(saga_steps, "folded_spellings", spellings)
    assert await saga_steps._step_delete_living_documents_by_ns("acme", "docs") == 3
    settle, again = (
        ("focus", sorted(resting), _SETTLE),
        ("focus", sorted({*resting, built}), _SETTLE),
    )
    assert ran == [settle, ("scrub", sorted(resting)), ("delete",), again]
    ran.clear()
    assert await saga_steps._step_delete_living_documents_by_user("acme", "ana") == 2
    assert ran == [settle, ("delete",), again]


_SETTLE = {"live_only": True, "settle": True}
