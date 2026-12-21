"""The follow leg (`anchor_pass`): which trunks a pass visits and in what order, what a
repository with no mirror or a failure leaves in its pass detail, the gate, mark lag
samples, globs and never-resolved names.

A defect these fail on: one repository's failure that loses the other repositories'
details, a failed repository's detail that holds the error's text, a trunk with no mirror
here that takes the lease, counts as failed or keeps its last error, a backlog followed
newest first, a closed gate that still advances the
checked commit, mark lag measured for parts no followed range raised, a glob that never
turns `missing` or back, an automatic name kept pending forever, a container the pending
sweep resolves that raises on every member edit or follows a member only a hidden
passage cites, and `code.refresh`'s follow reading the state of every repository in the
deployment."""

from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.app import anchor_follow
from server.code.app import memory_links as code
from server.code.app.index.gitrepo import CommitRef
from server.code.domain.anchor import Definition, Link
from server.code.domain.index.state import StateEntry
from server.core import leases, org_registry
from server.core.datetimes import naive_utc_now_ms
from server.knowledge.app import anchor_lag, anchor_pass
from server.knowledge.app.anchor_pass import AnchorPassResult, _Work
from server.knowledge.app.anchor_subject import DocumentAnchors, Edit
from server.knowledge.domain import hidden_text
from server.knowledge.domain.anchor_check import PASS_KEY, PassDetail
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row
from server.knowledge.domain.hidden_text import Part
from server.knowledge.domain.sections import keyed, to_record
from server.knowledge.store import document_anchors, document_parses, documents
from server.knowledge.store.documents import DocumentRow
from server.settings import settings

ORG, CNS = "acme", "acme-billing"
OLD, NEW = "a" * 40, "b" * 40


def _work(**details: PassDetail) -> _Work:
    return _Work({(ORG, k): d for k, d in details.items()}, {}, {}, {}, now_ns=10**18)


@pytest.fixture
def follow(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`follow_all` over three trunks whose heads moved, `_repository` faked."""
    seen: dict[str, Any] = {"order": [], "written": {}, "fail": set(), "work": _work()}
    trunks = {(ORG, "r1"), (ORG, "r2"), (ORG, "r3")}

    async def refused() -> list[str]:
        return []

    async def unchecked(*, mark: str) -> dict[tuple[str, str], str]:
        return dict.fromkeys(trunks, OLD)

    async def work(pairs: Any = None) -> _Work:
        return seen["work"]  # type: ignore[no-any-return]

    async def cursors(prefix: str, *, namespace: str) -> dict[str, str]:
        return {}

    async def states(pairs: Any, keys: Any) -> dict[Any, Any]:
        return {}

    async def repository(org: str, cns: str, state: Any, work: Any, result: Any, until: Any):
        seen["order"].append(cns)
        if cns in seen["fail"]:
            raise RuntimeError(f"{cns} broke")
        return PassDetail(outcome="ok", head=NEW, checked=NEW)

    async def write_states(key: str, rows: Mapping[Any, Any]) -> None:
        seen["written"].update({k: (key, v) for k, v in rows.items()})

    monkeypatch.setattr(anchor_pass, "registry_unread", lambda: False)
    monkeypatch.setattr(org_registry, "work_refused", refused)
    monkeypatch.setattr(code, "followed_trunks", lambda: trunks)
    monkeypatch.setattr(code, "unchecked_heads", unchecked)
    monkeypatch.setattr(anchor_pass, "_work", work)
    monkeypatch.setattr(code, "worker_cursors", cursors)
    monkeypatch.setattr(code, "index_states", states)
    monkeypatch.setattr(anchor_pass, "_repository", repository)
    monkeypatch.setattr(code, "write_states", write_states)
    monkeypatch.setattr(anchor_pass.pass_context, "note_failure", lambda e, leg: None)
    monkeypatch.setattr(settings, "code_doc_anchors_follow_concurrency", 1)
    return seen


async def test_one_repository_failure_keeps_the_other_details(follow: dict[str, Any]) -> None:
    follow["fail"].add("r2")
    follow["work"] = _work(r2=PassDetail(outcome="ok", failures=0, head=OLD, checked=OLD))
    result = AnchorPassResult()
    await anchor_pass.follow_all(result, until=float("inf"))
    written = {k[1]: PassDetail.from_json(v[1][1]) for k, v in follow["written"].items()}
    assert sorted(written) == ["r1", "r2", "r3"]
    assert (written["r2"].outcome, written["r2"].failures) == ("failed", 1)
    assert written["r2"].error == "RuntimeError"
    assert written["r1"].outcome == written["r3"].outcome == "ok"
    assert {v[0] for v in follow["written"].values()} == {PASS_KEY}
    assert result.errors == [f"anchors {ORG}/r2: RuntimeError"]


async def test_a_failed_repository_stores_the_errors_kind_and_logs_its_text(
    follow: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """`workers.status` answers the stored detail, so it holds the kind of an unexpected
    error and never its text, which can carry a statement or a host; the log has the text."""
    follow["fail"].add("r2")
    with caplog.at_level(logging.WARNING, logger=anchor_pass.log.name):
        await anchor_pass.follow_all(AnchorPassResult(), until=float("inf"))
    outcome, detail = follow["written"][(ORG, "r2")][1]
    assert outcome == "failed" and "r2 broke" not in detail
    assert PassDetail.from_json(detail).error == "RuntimeError"
    assert [r.getMessage() for r in caplog.records if r.name == anchor_pass.log.name] == [
        f"document anchors: {ORG}/r2 failed: RuntimeError: r2 broke"
    ]


async def test_a_repository_row_says_how_many_baselines_were_taken_at_the_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`workers.status` names the repositories whose marks were measured from the head, not
    from the commit their sections were written against (a history rewrite took it)."""
    stored = PassDetail(outcome="ok", head=NEW, checked=NEW, baselined_at_head=2)

    async def rows(keys: Any, **_: Any) -> Any:
        return {PASS_KEY: {(ORG, CNS): StateEntry(detail=stored.to_json())}}, 0

    async def counts(pairs: Any, *, since_s: int) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(code, "state_rows_for_keys", rows)
    monkeypatch.setattr(anchor_pass, "repo_for_namespace", lambda org, cns: None)
    monkeypatch.setattr(anchor_pass.document_marks, "repository_counts", counts)
    (row,) = await anchor_pass.repository_rows()
    assert (row["code_namespace"], row["baselined_at_head"]) == (CNS, 2)


async def test_repository_rows_with_no_callback_list_every_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no callback (`workers.status` with auth off) every org's trunks are listed; a
    callback keeps the trunks of the orgs it answers."""
    stored = PassDetail(outcome="ok", head=NEW, checked=NEW)

    async def rows(keys: Any, **_: Any) -> Any:
        entry = StateEntry(detail=stored.to_json())
        return {PASS_KEY: {(ORG, CNS): entry, ("globex", "globex-app"): entry}}, 0

    async def counts(pairs: Any, *, since_s: int) -> dict[Any, Any]:
        return {}

    async def only_acme(orgs: Any) -> list[str]:
        assert set(orgs) == {ORG, "globex"}
        return [ORG]

    monkeypatch.setattr(code, "state_rows_for_keys", rows)
    monkeypatch.setattr(anchor_pass, "repo_for_namespace", lambda org, cns: None)
    monkeypatch.setattr(anchor_pass.document_marks, "repository_counts", counts)
    assert sorted(r["org"] for r in await anchor_pass.repository_rows()) == [ORG, "globex"]
    assert [r["org"] for r in await anchor_pass.repository_rows(only_acme)] == [ORG]


async def test_repositories_go_oldest_lag_first(
    follow: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Trunks whose head moved go by when the index reached that head, oldest first."""
    heads = {
        (ORG, "r1"): StateEntry(value=NEW, version=30),
        (ORG, "r2"): StateEntry(value=NEW, version=10),
        (ORG, "r3"): StateEntry(value=NEW, version=20),
    }
    follow["work"] = _Work({}, {}, heads, {}, now_ns=10**18)
    await anchor_pass.follow_all(AnchorPassResult(), until=float("inf"))
    assert follow["order"] == ["r2", "r3", "r1"]


async def test_a_workers_pod_follows_only_the_repositories_of_its_shard(
    follow: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """In Postgres mode another workers pod holds the other repositories' mirrors."""
    from server.code.app.index import shards

    asked: list[list[tuple[str, str]]] = []

    async def owned_namespaces(pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        asked.append(list(pairs))
        return [p for p in pairs if p[1] == "r2"]

    monkeypatch.setattr(shards, "owned_namespaces", owned_namespaces)
    await anchor_pass.follow_all(AnchorPassResult(), until=float("inf"))
    assert follow["order"] == ["r2"]
    assert sorted(asked[0]) == [(ORG, "r1"), (ORG, "r2"), (ORG, "r3")]
    assert set(follow["written"]) == {(ORG, "r2")}


async def test_no_mirror_records_skipped_and_takes_no_lease(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def gap(org: str, cns: str) -> str:
        return "no git mirror on this host"

    def no_lease(*a: Any, **k: Any) -> Any:
        raise AssertionError("a repository with no mirror takes no lease")

    monkeypatch.setattr(code, "mirror_gap", gap)
    monkeypatch.setattr(leases, "cluster_lease", no_lease)
    result = AnchorPassResult()
    work = _work(**{CNS: PassDetail(outcome="failed", error="fetch failed", failures=2)})
    detail = await anchor_pass._repository(ORG, CNS, {}, work, result, float("inf"))
    assert detail is not None
    assert (detail.outcome, detail.skipped_reason, detail.failures, detail.error) == (
        "skipped",
        "no git mirror on this host",
        0,
        "",
    )
    assert result.skipped == [f"anchors {ORG}/{CNS}: no git mirror on this host"]
    assert result.errors == [] and result.repositories == 0


async def test_follow_repository_is_none_when_the_worker_is_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "code_doc_anchors_enabled", False)
    assert await anchor_pass.follow_repository(ORG, CNS) is None


async def test_follow_repository_reads_only_its_repositorys_state(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def holds_live(org: str, cns: str, **_: Any) -> bool:
        return True

    async def rows_for_keys(keys: Any, ch: Any = None, *, pairs: Any = None) -> Any:
        asked.append(pairs)
        return {k: {} for k in keys}, 10**18

    async def states(pairs: Any, keys: Any) -> dict[Any, Any]:
        return {}

    async def repository(*a: Any, **k: Any) -> None:
        return None

    monkeypatch.setattr(document_anchors, "holds_live", holds_live)
    monkeypatch.setattr(code, "state_rows_for_keys", rows_for_keys)
    monkeypatch.setattr(code, "index_states", states)
    monkeypatch.setattr(anchor_pass, "_repository", repository)
    await anchor_pass.follow_repository(ORG, CNS)
    assert asked == [[(ORG, CNS)]]


@pytest.fixture
def lease_free(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`_under_lease`'s legs recorded, its reads answered from a trunk at NEW checked at
    OLD."""
    calls: dict[str, Any] = {"follow": [], "lag_during_follow": [], "gate": {}}

    async def follow_to(subject: Any, org: str, cns: str, base: str, head: str, *a: Any) -> None:
        calls["follow"].append((base, head))
        calls["lag_during_follow"].append(subject.lag_from)

    async def nothing(*a: Any, **k: Any) -> Any:
        return None

    async def settled(*a: Any, **k: Any) -> bool:
        return True

    async def gate_read(*a: Any, **k: Any) -> Any:
        return anchor_pass.anchor_check.Gate(**calls["gate"])

    async def holds_live(org: str, cns: str, **_: Any) -> bool:
        return True

    monkeypatch.setattr(anchor_follow, "follow_to", follow_to)
    monkeypatch.setattr(anchor_follow, "retry_unparsed", nothing)
    monkeypatch.setattr(anchor_follow, "catch_up", nothing)
    monkeypatch.setattr(DocumentAnchors, "retry_busy", nothing)
    monkeypatch.setattr(anchor_pass.anchor_baselines, "settle", settled)
    monkeypatch.setattr(anchor_pass, "_globs", nothing)
    monkeypatch.setattr(anchor_pass, "_pending", nothing)
    monkeypatch.setattr(anchor_pass, "_gate", gate_read)
    monkeypatch.setattr(anchor_pass, "repo_for_namespace", lambda org, cns: None)
    monkeypatch.setattr(document_anchors, "holds_live", holds_live)
    return calls


_STATE = {
    "git_head": StateEntry(value=NEW, updated_at=datetime(2026, 11, 2, 9)),
    "doc_anchors_checked": StateEntry(value=OLD),
}


async def test_a_closed_gate_follows_nothing_and_leaves_the_checked_commit(
    lease_free: dict[str, Any],
) -> None:
    lease_free["gate"] = {"advance": False, "waiting": "documents"}
    d = await anchor_pass._under_lease(ORG, CNS, _STATE, _work(), AnchorPassResult(), float("inf"))
    assert lease_free["follow"] == []
    assert (d.checked, d.head, d.gate, d.outcome) == (OLD, NEW, "documents", "waiting")
    assert d.behind_since


async def test_an_open_gate_follows_first_and_samples_lag_only_then(
    lease_free: dict[str, Any],
) -> None:
    lease_free["gate"] = {"advance": True, "forced": True}
    d = await anchor_pass._under_lease(ORG, CNS, _STATE, _work(), AnchorPassResult(), float("inf"))
    assert lease_free["follow"] == [(OLD, NEW)]
    assert lease_free["lag_during_follow"] == [datetime(2026, 11, 2, 9)]
    assert (d.checked, d.gate, d.outcome, d.behind_since) == (NEW, "forced", "ok", "")


def test_a_raise_samples_lag_only_while_the_subject_follows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.domain import marks

    samples: list[float] = []
    monkeypatch.setattr(anchor_lag, "note_lag", samples.append)
    subject = DocumentAnchors(ORG, CNS, None, AnchorPassResult(), head=NEW, repo_id="r")  # type: ignore[arg-type]
    change = marks.PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="x",
        state="changed",
        change_kind="body",
        commit=NEW,
        author="",
        place=None,
        was=None,
    )
    opened = marks.raise_parts(
        None,
        [change],
        namespace="docs",
        source_uri="doc://a.md",
        cause="code",
        section_key="s1",
        section_path=(),
        section_sha256="",
        at=datetime(2026, 11, 2, 9, 5),
        mark_id="m1",
    )
    assert opened is not None
    subject._count(None, opened)  # a glob, a pending name or a baseline: no lag sample
    subject.lag_from = naive_utc_now_ms() - timedelta(minutes=2)
    subject._count(None, opened)
    assert len(samples) == 1 and subject.result.raised == 2


def _glob(state: str) -> AnchorRow:
    return anchor_row(
        version=100,
        org=ORG,
        code_namespace=CNS,
        namespace="docs",
        source_uri="doc://a.md",
        anchor_key="g1",
        section_key="s1",
        kind="glob",
        channel="inline",
        declared="src/**/*.test.ts",
        path="src/",
        glob_re2="^src/.*\\.test\\.ts$",
        state=state,
        repo_id="r",
    )


def test_a_glob_that_stops_matching_marks_and_one_that_matches_again_returns() -> None:
    subject = DocumentAnchors(ORG, CNS, None, AnchorPassResult(), head=NEW, repo_id="r")  # type: ignore[arg-type]
    p = anchor_pass._Pass(
        ORG,
        CNS,
        subject,
        None,
        NEW,
        OLD,
        anchor_pass.anchor_check.Gate(advance=True),  # type: ignore[arg-type]
        AnchorPassResult(),
        PassDetail(),
    )
    at = datetime(2026, 11, 2, 9)
    ref = CommitRef(sha="c" * 40, author="ada", time=1)
    gone = anchor_pass._glob_edit(p, _glob("fresh"), False, {"src/a.test.ts": ref}, at)
    assert gone is not None and gone.writes[0]["state"] == "missing"
    assert gone.writes[0]["changed_since"] == "c" * 40
    assert gone.change is not None and gone.change.state == "missing"
    back = anchor_pass._glob_edit(p, {**_glob("missing"), "mark_id": "m1"}, True, {}, at)  # type: ignore[arg-type]
    assert back is not None and back.writes[0]["state"] == "fresh"
    assert back.change is not None and back.change.state == "returned"
    assert anchor_pass._glob_edit(p, _glob("fresh"), True, {}, at) is None


async def test_automatic_pending_names_expire_and_explicit_ones_are_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = datetime(2026, 11, 20)
    old = now - timedelta(days=int(settings.memory_code_links_pending_days) + 1)

    def pending(key: str, channel: str, since: datetime) -> AnchorRow:
        return anchor_row(
            version=100,
            org=ORG,
            code_namespace=CNS,
            namespace="docs",
            source_uri="doc://a.md",
            anchor_key=key,
            channel=channel,
            declared="charge_card",
            qualified_name="*",
            state="pending",
            pending_since=since,
        )

    rows = [
        pending("auto-old", "automatic", old),
        pending("auto-new", "automatic", now),
        pending("explicit-old", "inline", old),
    ]

    async def unresolved(org: str, cns: str, **_: Any) -> list[AnchorRow]:
        return rows

    async def none_resolve(p: Any, left: Any, target: str, at: Any) -> list[Edit]:
        assert [r["anchor_key"] for r in left] == ["auto-new", "explicit-old"]
        return []

    written: list[Edit] = []

    async def write_edits(self: Any, edits: Any, *, rank: Any) -> None:
        written.extend(edits)

    monkeypatch.setattr(document_anchors, "unresolved_names", unresolved)
    monkeypatch.setattr(anchor_pass, "_resolved", none_resolve)
    monkeypatch.setattr(DocumentAnchors, "write_edits", write_edits)
    result = AnchorPassResult()
    subject = DocumentAnchors(ORG, CNS, None, result, head=NEW, repo_id="r")  # type: ignore[arg-type]
    p = anchor_pass._Pass(
        ORG,
        CNS,
        subject,
        None,
        NEW,
        OLD,
        anchor_pass.anchor_check.Gate(advance=True),  # type: ignore[arg-type]
        result,
        PassDetail(),
    )
    await anchor_pass._pending(p, NEW, now)
    (edit,) = written
    assert edit.row["anchor_key"] == "auto-old" and edit.writes[0]["tombstoned_at"] is not None
    assert result.expired == 1


GUIDE = "# Guide\n\n## Billing\n\nAn `Invoice` sums `total` and `surcharge`.\n"


class _Defs:
    """The mirror's definitions by (commit, path, name)."""

    def __init__(self, *found: tuple[str, Definition]) -> None:
        self.found = {(commit, d.path, d.qualified_name): d for commit, d in found}

    async def defs(self, commit: str, path: str, name: str) -> list[Definition]:
        d = self.found.get((commit, path, name))
        return [d] if d else []


def _invoice(**fields: Any) -> Definition:
    base: dict[str, Any] = {
        "path": "src/billing.py",
        "qualified_name": "Invoice",
        "name": "Invoice",
        "kind": "class",
        "body_hash": "body-0",
        "sig_hash": "sig-0",
        "doc_blind_hash": "blind-0",
        "own_hash": "own-0",
        "member_prints": (("total", "t0"), ("surcharge", "x0"), ("shipping", "s0")),
    }
    return Definition(**(base | fields))


@pytest.fixture
def sweep(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A never-resolved `Invoice` in the Billing section of a document (`doc`) whose parse
    record is current for its text and parsed from it, the index and the mirror holding
    the class at NEW."""
    sections = keyed("doc://a.md", GUIDE, [])
    billing = next(sec for sec in sections if sec.path[-1] == "Billing")
    doc = DocumentRow(
        org=ORG,
        namespace="docs",
        source_uri="doc://a.md",
        doc_id="d",
        content=GUIDE,
        version=5,
        ingested_at=datetime(2026, 11, 2),
        actor="human:ada",
        content_sha256="sha-guide",
    )
    world: dict[str, Any] = {"record_sha": "sha-guide", "doc": doc}

    async def candidates(org: str, cns: str, *, names: Any) -> list[Definition]:
        return [_invoice()]

    async def no_files(org: str, docs: Any, **_: Any) -> dict[Any, Any]:
        return {}

    async def records(org: str, ns: str, uris: Any, **_: Any) -> dict[str, Any]:
        d = world["doc"]
        parsed = keyed(d.source_uri, d.content, [], shape=hidden_text.row_shape(d))
        rec = {"content_sha256": world["record_sha"], "tombstoned_at": None}
        return {"doc://a.md": rec | {"sections": to_record(parsed)}}

    async def get_many(org: str, ns: str, uris: Any, **_: Any) -> list[DocumentRow]:
        return [world["doc"]]

    monkeypatch.setattr(code, "candidates", candidates)
    monkeypatch.setattr(document_anchors, "for_documents_many", no_files)
    monkeypatch.setattr(document_parses, "records", records)
    monkeypatch.setattr(documents, "get_many_by_uris", get_many)
    files = _Defs((NEW, _invoice()), (OLD, _invoice()))
    subject = DocumentAnchors(ORG, CNS, files, AnchorPassResult(), head=NEW, repo_id="r")  # type: ignore[arg-type]
    p = anchor_pass._Pass(
        ORG,
        CNS,
        subject,
        files,  # type: ignore[arg-type]
        NEW,
        OLD,
        anchor_pass.anchor_check.Gate(advance=True),  # type: ignore[arg-type]
        AnchorPassResult(),
        PassDetail(),
    )
    row = anchor_row(
        version=100,
        org=ORG,
        code_namespace=CNS,
        namespace="docs",
        source_uri="doc://a.md",
        anchor_key="k1",
        section_key=billing.key,
        channel="automatic",
        declared="Invoice",
        qualified_name="*",
        state="pending",
    )
    world.update(p=p, row=row)
    return world


async def test_a_resolved_container_follows_only_the_members_its_section_cites(
    sweep: dict[str, Any],
) -> None:
    p, at = sweep["p"], datetime(2026, 11, 20)
    (edit,) = await anchor_pass._resolved(p, [sweep["row"]], NEW, at)
    gone, new = edit.writes
    assert gone["tombstoned_at"] is not None and edit.change is None
    assert (new["state"], new["anchored_commit"], new["qualified_name"]) == (
        "fresh",
        NEW,
        "Invoice",
    )
    assert (new["def_kind"], new["cited_names"]) == ("container", ["Invoice", "surcharge", "total"])
    assert p.result.resolved == 1

    def member_edit(member: str) -> Link:
        prints = dict(_invoice().member_prints) | {member: "edited"}
        return Link(
            path="src/billing.py",
            qualified_name="Invoice",
            body_hash="body-0",
            checked_hash="body-1",
            state="changed",
            checked_doc_blind_hash="blind-1",
            checked_own_hash="own-0",
            checked_member_prints=tuple(prints.items()),
        )

    assert await p.subject._quiet_change(new, member_edit("shipping"))
    assert not await p.subject._quiet_change(new, member_edit("surcharge"))


async def test_a_container_follows_no_member_only_a_hidden_passage_cites(
    sweep: dict[str, Any],
) -> None:
    """Fails when a section's cited names are read from the stored text: the parse never
    read `shipping` in the passage the original hid, so the container does not follow it."""
    r = hidden_text.join_parts(
        [
            Part("# Guide"),
            Part("## Billing"),
            Part("An `Invoice` sums `total` and `surcharge`."),
            Part("It adds `shipping`.", "vanish"),
        ]
    )
    hidden_json = hidden_text.spans_json(r.spans, checked=True)
    sweep["doc"] = sweep["doc"].model_copy(
        update={"content": r.content, "hidden_json": hidden_json}
    )
    (edit,) = await anchor_pass._resolved(sweep["p"], [sweep["row"]], NEW, datetime(2026, 11, 20))
    assert edit.writes[1]["cited_names"] == ["Invoice", "surcharge", "total"]


async def test_a_resolved_leaf_is_one_and_a_container_of_a_changed_text_stays_pending(
    sweep: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    p, at = sweep["p"], datetime(2026, 11, 20)
    sweep["record_sha"] = "sha-older-text"  # the section offsets are another text's
    assert await anchor_pass._resolved(p, [sweep["row"]], NEW, at) == []
    leaf = _invoice(kind="function", own_hash="", member_prints=())

    async def candidates(org: str, cns: str, *, names: Any) -> list[Definition]:
        return [leaf]

    monkeypatch.setattr(code, "candidates", candidates)
    p.files.found[(NEW, leaf.path, leaf.qualified_name)] = leaf
    (edit,) = await anchor_pass._resolved(p, [sweep["row"]], NEW, at)
    assert (edit.writes[1]["def_kind"], edit.writes[1]["cited_names"]) == ("leaf", [])
