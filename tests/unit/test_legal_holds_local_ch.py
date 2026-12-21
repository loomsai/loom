"""The coverage SQL of legal holds on `clickhouse local`, against the production tables:
what a hold covers is read from each document's head, so every case runs on unmerged
versions and again after `OPTIMIZE TABLE loom.documents FINAL` folds them. The unit
fakes compute coverage in Python; here the statements run."""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.knowledge.domain import legal_holds as d
from server.knowledge.domain.legal_holds import Target, target_key
from server.knowledge.store import legal_holds as store
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG = "acme"
# Every version in one month, so one partition holds them and OPTIMIZE FINAL folds them.
_DOCUMENTS = """
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 'docs://ab', 'AB', ['source:a', 'source:b'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://a1', 'A1', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://u2', 'U2', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://gone', 'Gone', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://gone', 'Gone', ['source:a'], 2, '2026-12-02 10:00:00',
   '2026-12-02 10:00:00'),
  ('acme', 'team', 'docs://dropped', 'Old', ['source:a'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://dropped', 'New', ['source:c'], 2, NULL, '2026-12-02 10:00:00'),
  ('acme', 'team', 'docs://free', 'Free', ['team'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'other', 'docs://ab', 'AB', ['source:a', 'source:b'], 1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'other', 'docs://a', 'A', ['source:a'], 1, NULL, '2026-12-01 10:00:00')
"""
_ROWS, _ADDRESSES = 10, 8
# In team: H-7 on source a and docs://u2, H-9 on source b, H-11 on docs://a1, and H-5,
# whose newer version released its source c. In other: H-1 on source b only.
_HOLDS = """
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', 'team', 7, 'active', 'M', [('source', 'a', 'id-a'), ('document', 'docs://u2', '')],
   'human:ana@acme.com', '2026-12-03 09:30:00', 1),
  ('acme', 'team', 9, 'active', 'M', [('source', 'b', 'id-b')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 11, 'active', 'M', [('document', 'docs://a1', '')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 5, 'active', 'M', [('source', 'c', 'id-c')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1),
  ('acme', 'team', 5, 'released', 'M', [('source', 'c', 'id-c')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 2),
  ('acme', 'other', 1, 'active', 'M', [('source', 'b', 'id-b')], 'human:ana@acme.com',
   '2026-12-03 09:30:00', 1)
"""
# Records a deferred deletion keeps: (namespace, address, the source that deleted it).
_RECORDS = (
    "CREATE TABLE loom.records (namespace String, source_uri String, source_name String) "
    "ENGINE = MergeTree ORDER BY tuple()"
)
_RECORD_ROWS = """
INSERT INTO loom.records VALUES
  ('team', 'docs://ab', ''), ('team', 'docs://a1', ''), ('team', 'docs://gone', ''),
  ('team', 'docs://u2', ''), ('team', 'docs://dropped', ''), ('team', 'docs://purged', 'a'),
  ('team', 'docs://purged-b', 'b')
"""
# H-7 lets go of its source a.
_LET_GO_A = {"h": 7, "gone": [target_key(Target("source", "a"))]}


@pytest.fixture
def ch(tmp_path: Path) -> clickhouse_local.KeptCH:
    db = clickhouse_local.KeptCH(
        tmp_path,
        *(clickhouse_local.ddl(t) for t in ("documents", "legal_holds", "knowledge_mirrors")),
        _RECORDS,
    )
    for rows in (_DOCUMENTS, _HOLDS, _RECORD_ROWS):
        asyncio.run(db.execute(rows))
    return db


def _pairs(rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    return {(r["namespace"], r["source_uri"]) for r in rows}


async def _observe(ch: clickhouse_local.KeptCH) -> dict[str, Any]:
    """Every coverage read over the fixture's rows."""
    held_ns = d.held_params(ORG, ["team", "other"], owners={})
    team = d.held_params(ORG, ["team"], owners={})
    covered_only_by_let_go = (
        f"SELECT namespace, source_uri FROM loom.records WHERE {d.covered_sql(d.LET_GO)} "
        f"AND NOT {d.covered_sql(d.AFTER)}"
    )
    page = await store.documents_page(ORG, "team", 9, after="", limit=10, ch=ch)  # type: ignore[arg-type]
    return {
        "held": _pairs(await ch.query_all(d.HELD_DOCUMENTS_SQL, held_ns)),
        "presence": await store.source_tags_of(
            ORG,
            "team",
            ["docs://dropped", "docs://gone", "docs://ab", "docs://none"],
            ch=ch,  # type: ignore[arg-type]
        ),
        "released": _pairs(await ch.query_all(d.released_sql(), team | _LET_GO_A)),
        "let_go": await store.let_go(ORG, "team", 7, _LET_GO_A["gone"], ch=ch),  # type: ignore[arg-type]
        "covered_only_by_let_go": _pairs(
            await ch.query_all(covered_only_by_let_go, team | _LET_GO_A)
        ),
        "by_source": await store.on_hold_by_source(ORG, ["team", "other"], ch=ch),  # type: ignore[arg-type]
        "page": [r["source_uri"] for r in page],
    }


EXPECTED = {
    # Every source tag of the head counts (other's docs://ab under a hold on b alone), a
    # tombstone is a head, and a newer version that dropped source:a is out, as is a
    # released hold's source c.
    "held": {
        ("team", "docs://ab"),
        ("team", "docs://a1"),
        ("team", "docs://u2"),
        ("team", "docs://gone"),
        ("other", "docs://ab"),
    },
    "presence": {
        "docs://dropped": (frozenset({"c"}), "New"),
        "docs://gone": (frozenset({"a"}), "Gone"),
        "docs://ab": (frozenset({"a", "b"}), "AB"),
    },
    # Removing source:a from H-7 lets go of its source:a documents but docs://u2, which
    # the hold still names.
    "released": {("team", "docs://ab"), ("team", "docs://a1"), ("team", "docs://gone")},
    # H-9 keeps docs://ab by its source:b tag, H-11 keeps docs://a1 by its address.
    "let_go": (3, {9: 1, 11: 1}),
    # A record covered by the let-go target alone, by head tag or by the source recorded.
    "covered_only_by_let_go": {("team", "docs://gone"), ("team", "docs://purged")},
    "by_source": {
        ("team", "source:a"): 4,
        ("team", "source:b"): 1,
        ("other", "source:a"): 1,
        ("other", "source:b"): 1,
    },
    "page": ["docs://ab"],
}


def _rows(ch: clickhouse_local.KeptCH) -> int:
    return int(asyncio.run(ch.query_one("SELECT count() AS n FROM loom.documents"))["n"])


def test_coverage_reads_the_head_before_and_after_the_versions_fold(
    ch: clickhouse_local.KeptCH,
) -> None:
    assert _rows(ch) == _ROWS  # every version unmerged
    assert asyncio.run(_observe(ch)) == EXPECTED
    asyncio.run(ch.execute("OPTIMIZE TABLE loom.documents FINAL"))
    assert _rows(ch) == _ADDRESSES
    assert asyncio.run(_observe(ch)) == EXPECTED


def test_a_target_of_an_unknown_kind_fails_the_statement(ch: clickhouse_local.KeptCH) -> None:
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets, "
            "placed_by, placed_at, version) VALUES ('acme', 'team', 13, 'active', 'M', "
            "[('person', 'ana', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    with pytest.raises(AssertionError, match="legal hold target of an unknown kind"):
        asyncio.run(ch.query_all(d.HELD_DOCUMENTS_SQL, d.held_params(ORG, ["team"], owners={})))


# team's mirror, and other's, written deleted: its copies still wait for erasure. In the
# mirror, a copy of source a, one of source b, and one at the address team's H-7 names,
# tagged with a source no hold names. In team, a repository's document set, a document of
# another repository, and a source's document that only carries the repository's tag.
MIRROR, GONE_MIRROR = "acl-" + "a1" * 12, "acl-" + "b2" * 12
# What the mirror registry answers for them; it names no namespace for the third.
OWNERS = {MIRROR: "team", GONE_MIRROR: "other"}
UNKNOWN_MIRROR = "acl-" + "c3" * 12
RID, OTHER_RID = "0123456789", "abcdefabcd"
_ELSEWHERE = [
    f"""
INSERT INTO loom.knowledge_mirrors (org, namespace, mirror, deleted, version) VALUES
  ('acme', 'team', '{MIRROR}', false, 1), ('acme', 'other', '{GONE_MIRROR}', false, 1),
  ('acme', 'other', '{GONE_MIRROR}', true, 2)
""",
    f"""
INSERT INTO loom.documents
  (org, namespace, source_uri, title, tags, version, superseded_at, ingested_at)
SETTINGS optimize_on_insert = 0 VALUES
  ('acme', '{MIRROR}', 'drive://a', 'A', ['source:a', 'source-id:id-a'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{MIRROR}', 'drive://b', 'B', ['source:b', 'source-id:id-b'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{MIRROR}', 'docs://u2', 'U2', ['source:z', 'source-id:id-z'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', '{GONE_MIRROR}', 'drive://o', 'O', ['source:b', 'source-id:id-b'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', 'team', 'repo-doc:{RID}:docs/a.md', 'a', ['source-kind:repo_file', 'repo:{RID}'],
   1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'repo-doc:{RID}:README.md', 'r', ['source-kind:repo_file', 'repo:{RID}'],
   1, NULL, '2026-12-01 10:00:00'),
  ('acme', 'team', 'repo-doc:{RID}:README.md', 'r', ['source-kind:repo_file', 'repo:{RID}'],
   2, NULL, '2026-12-02 10:00:00'),
  ('acme', 'team', 'repo-doc:{OTHER_RID}:docs/a.md', 'o', ['repo:{OTHER_RID}'], 1, NULL,
   '2026-12-01 10:00:00'),
  ('acme', 'team', 'docs://linked', 'L', ['repo:{RID}'], 1, NULL, '2026-12-01 10:00:00')
""",
    f"""
INSERT INTO loom.legal_holds
  (org, namespace, hold_no, state, reason, targets, placed_by, placed_at, version)
VALUES ('acme', 'team', 13, 'active', 'M', [('repository', '{RID}', '')],
        'human:ana@acme.com', '2026-12-03 09:30:00', 1)
""",
    f"""
INSERT INTO loom.records VALUES
  ('{MIRROR}', 'drive://a', ''), ('{MIRROR}', 'docs://u2', ''),
  ('team', 'repo-doc:{RID}:docs/a.md', 'repo:{RID}')
""",
]


async def _elsewhere(ch: clickhouse_local.KeptCH) -> dict[str, Any]:
    """The reads of a mirror through its namespace's holds, and of a repository target."""

    def only(ns: list[str]) -> dict[str, Any]:
        return d.held_params(ORG, ns, owners=OWNERS)

    let_go_a = only([MIRROR]) | _LET_GO_A
    let_go_repo = only(["team"]) | {"h": 13, "gone": [target_key(Target("repository", RID))]}
    freed = (
        f"SELECT namespace, source_uri FROM loom.records WHERE {d.covered_sql(d.LET_GO)} AND NOT {d.covered_sql(d.AFTER)} "
        "AND namespace IN {held_ns:Array(String)}"
    )
    targets = await ch.query_all(d.HELD_TARGETS_SQL, only([MIRROR]))
    c = ch  # the store reads take the client as `ch`
    return {
        "targets": {(r["namespace"], r["hold_no"], r["kind"], r["value"]) for r in targets},
        # A mirror the registry names no namespace for reads no hold.
        "unpaired": _pairs(
            await ch.query_all(
                d.HELD_DOCUMENTS_SQL, d.held_params(ORG, [MIRROR, GONE_MIRROR], owners={})
            )
        ),
        "params": await store.held_params_of(
            ORG, ["team", MIRROR, GONE_MIRROR, UNKNOWN_MIRROR], ch=c
        ),  # type: ignore[arg-type]
        "mirror_held": _pairs(
            await ch.query_all(d.HELD_DOCUMENTS_SQL, only([MIRROR, GONE_MIRROR]))
        ),
        "team_repo_held": {
            u
            for ns, u in _pairs(await ch.query_all(d.HELD_DOCUMENTS_SQL, only(["team"])))
            if u.startswith("repo-doc:") or u == "docs://linked"
        },
        "freed_in_mirror": _pairs(await ch.query_all(freed, let_go_a)),
        "freed_repo": _pairs(await ch.query_all(freed, let_go_repo)),
        "active_in_mirror": sorted(
            r["hold_no"]
            for r in await store.active_rows(ORG, MIRROR, ch=c)  # type: ignore[arg-type]
        ),
        "namespaces": await store.active_namespaces(ORG, None, ch=c),  # type: ignore[arg-type]
        "named": await store.active_namespaces(ORG, [MIRROR, "nowhere"], ch=c),  # type: ignore[arg-type]
        "versions": await store.holds_versions([(ORG, MIRROR), (ORG, "team")], ch=c),  # type: ignore[arg-type]
        "counts": await store.repository_counts(ORG, "team", [RID, OTHER_RID], ch=c),  # type: ignore[arg-type]
        "page": await store.page_repository_counts(ORG, [("team", 13)], ch=c),  # type: ignore[arg-type]
    }


ELSEWHERE = {
    # The source targets of team's holds under the mirror's name; never H-7's document
    # target or H-13's repository target, which name addresses of team.
    "targets": {(MIRROR, 7, "source", "a"), (MIRROR, 9, "source", "b")},
    "unpaired": set(),
    "params": d.held_params(ORG, ["team", MIRROR, GONE_MIRROR, UNKNOWN_MIRROR], owners=OWNERS),
    # A deleted mirror still takes its namespace's holds (other's H-1 on source b), and a
    # copy at the address of team's document target is not held.
    "mirror_held": {(MIRROR, "drive://a"), (MIRROR, "drive://b"), (GONE_MIRROR, "drive://o")},
    # By address alone: a document carrying the repository's tag is not in its set.
    "team_repo_held": {f"repo-doc:{RID}:docs/a.md", f"repo-doc:{RID}:README.md"},
    "freed_in_mirror": {(MIRROR, "drive://a")},
    "freed_repo": {("team", f"repo-doc:{RID}:docs/a.md")},
    "active_in_mirror": [7, 9, 11, 13],
    "namespaces": {"team", "other", MIRROR, GONE_MIRROR},
    "named": {MIRROR},
    "versions": {(ORG, MIRROR): 2, (ORG, "team"): 2},
    "counts": {RID: 2, OTHER_RID: 1},
    "page": {("team", RID): 2},
}


@pytest.mark.legal_holds  # the store's own hold reads, not the suite's stand-ins
def test_a_mirror_reads_its_namespaces_source_targets_and_a_repository_its_documents(
    ch: clickhouse_local.KeptCH,
) -> None:
    for rows in _ELSEWHERE:
        asyncio.run(ch.execute(rows))
    assert asyncio.run(_elsewhere(ch)) == ELSEWHERE
    for table in ("documents", "legal_holds", "knowledge_mirrors"):
        asyncio.run(ch.execute(f"OPTIMIZE TABLE loom.{table} FINAL"))
    assert asyncio.run(_elsewhere(ch)) == ELSEWHERE


def test_an_unknown_kind_on_a_namespaces_hold_fails_its_mirrors_read(
    ch: clickhouse_local.KeptCH,
) -> None:
    """A hold of a kind this build does not know is unread in the mirror too, never none."""
    asyncio.run(ch.execute(_ELSEWHERE[0]))
    asyncio.run(
        ch.execute(
            "INSERT INTO loom.legal_holds (org, namespace, hold_no, state, reason, targets, "
            "placed_by, placed_at, version) VALUES ('acme', 'team', 13, 'active', 'M', "
            "[('person', 'ana', '')], 'human:ana@acme.com', '2026-12-03 09:30:00', 1)"
        )
    )
    with pytest.raises(AssertionError, match="legal hold target of an unknown kind"):
        asyncio.run(ch.query_all(d.HELD_DOCUMENTS_SQL, d.held_params(ORG, [MIRROR], owners=OWNERS)))


@pytest.mark.legal_holds  # the erasure's own hold reads, not the suite's stand-ins
def test_an_erasure_reads_a_mirror_as_held_through_its_namespace(
    ch: clickhouse_local.KeptCH,
) -> None:
    """A person's erasure skips a held mirrored copy as any held document: the mirror is a
    held namespace, and its held set is its namespace's source targets alone."""
    from server.erasure.store import steps_held

    for rows in _ELSEWHERE:
        asyncio.run(ch.execute(rows))
    kept = asyncio.run(steps_held.held_namespaces(ORG, "user", "ana", ch=ch))  # type: ignore[arg-type]
    assert kept == sorted(["other", "team", MIRROR, GONE_MIRROR])
    named = asyncio.run(steps_held.held_namespaces(ORG, "namespace_list", [MIRROR, "x"], ch=ch))  # type: ignore[arg-type]
    assert named == [MIRROR]
    params = asyncio.run(steps_held.held_params_of(ORG, [MIRROR, UNKNOWN_MIRROR, "team"], ch=ch))  # type: ignore[arg-type]
    assert params["held_mirrors"] == [(MIRROR, "team")]
    sets = asyncio.run(steps_held.held_sets(ORG, [MIRROR, "team"], ch=ch))  # type: ignore[arg-type]
    assert sets[MIRROR].sources == {"a": (7,), "b": (9,)}
    assert not sets[MIRROR].docs and not sets[MIRROR].repos
    assert sets["team"].repos == {RID: (13,)} and sets["team"].docs == {
        "docs://u2": (7,),
        "docs://a1": (11,),
    }


# Waiting rows of one erasure in team: two of the held repository's document set and one
# of another repository (none records a source), one at H-7's document target, and one
# recorded under source a.
ERASURE = "00000000-0000-0000-0000-0000000000e1"
_WAITS = f"""
INSERT INTO loom.erasure_hold_waits
  (org, namespace, erasure_id, source_uri, source_name, scope_type, reference, hold_ids,
   turns, state, version)
VALUES
  ('acme', 'team', '{ERASURE}', 'repo-doc:{RID}:docs/a.md', '', 'user_id', 'R-1', [13], 2,
   'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'repo-doc:{RID}:README.md', '', 'user_id', 'R-1', [13], 0,
   'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'repo-doc:{OTHER_RID}:docs/a.md', '', 'user_id', 'R-1', [5],
   0, 'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'docs://u2', '', 'user_id', 'R-1', [7], 0, 'waiting', 1),
  ('acme', 'team', '{ERASURE}', 'docs://ab', 'a', 'user_id', 'R-1', [7], 1, 'waiting', 1)
"""


@pytest.mark.legal_holds  # the store's own hold reads, not the suite's stand-ins
def test_waiting_rows_in_a_held_repositorys_document_set_are_counted_by_the_repository(
    tmp_path: Path,
) -> None:
    """Fails when a waiting row of a repository target's document set is grouped with the
    rows no target names, which no hold's waiting erasures would then count, or when the
    rows are grouped by address past the holds' targets."""
    ch = clickhouse_local.KeptCH(
        tmp_path, *(clickhouse_local.ddl(t) for t in ("legal_holds", "erasure_hold_waits"))
    )
    for rows in (_HOLDS, _ELSEWHERE[2], _WAITS):
        asyncio.run(ch.execute(rows))
    got = asyncio.run(store.waiting_erasure_counts(ORG, ["team"], ch=ch))  # type: ignore[arg-type]
    assert sorted(got) == sorted(
        [
            ("team", ERASURE, "R-1", "", "", RID, 2, 2),
            ("team", ERASURE, "R-1", "", "", "", 1, 0),
            ("team", ERASURE, "R-1", "", "docs://u2", "", 1, 0),
            ("team", ERASURE, "R-1", "a", "", "", 1, 1),
        ]
    )
