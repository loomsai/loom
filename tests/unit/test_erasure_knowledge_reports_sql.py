"""A user erasure clears a maintainer from the knowledge reports they wrote on, run as real
SQL on clickhouse-local. A version's `actor` is the token's principal, such as an end
user's `human:user:<id>` or a service account's `process:sa:<name>`, and `written_by` the
person it stands for, which the erasure matches. A worded resolution of a report with
no target is the maintainer's words and goes with them; a reference is an address and
stays. The reporter's versions and words stay."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from server.core import lease_writes
from server.erasure.store import steps_ledgers as ledger_steps
from server.erasure.store.predicates import REPORT_PERSON
from server.knowledge.domain.reports import resolution_action_text
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

NAMED = f"SELECT count() AS n FROM loom.knowledge_reports WHERE org = 'o' AND {REPORT_PERSON}"
FAQ = "See the billing FAQ."
KEY = "policy/refunds"


def _versions(*rows: str) -> str:
    """Every version in one part, not folded on insert: the test reads each version, and a
    later local process may merge separate parts down to each report's newest."""
    return (
        "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, state,"
        " target_kind, problem, related, reporter, reason, reason_by, resolution_revision,"
        " resolution_kind, resolution_key, actor, written_by, created_at)"
        " SETTINGS optimize_on_insert = 0 VALUES " + ", ".join(rows)
    )


def _version(
    report_id: str,
    version: int,
    actor: str,
    writer: str,
    *,
    reason: str = "",
    reason_by: str = "",
    target_kind: str = "memory",
    resolution: str = "",
    resolution_kind: str = "",
    related: tuple[str, ...] = (),
) -> str:
    """A version; with `resolution_kind` its resolution is a reference to `KEY`."""
    links = ", ".join(f"'{r}'" for r in related)
    key = KEY if resolution_kind else ""
    return (
        f"('o', 'ns', '{report_id}', {version}, 'incorrect', 'open', '{target_kind}',"
        f" 'The price changed.', [{links}], 'alice', '{reason}', '{reason_by}',"
        f" '{resolution}', '{resolution_kind}', '{key}', '{actor}', '{writer}', now64(3))"
    )


@pytest.fixture
def unfenced(monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def fenced(name: str, **_: Any) -> AsyncIterator[Callable[[bool], None]]:
        yield lambda _uncertain: None

    monkeypatch.setattr(lease_writes, "fenced", fenced)


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_an_end_user_maintainer_is_cleared_from_every_version(tmp_path: Path) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_reports"),
        _versions(
            _version("r1", 1, "human:alice", "alice"),
            # erin asked for evidence without taking the report; alice's version carries it.
            _version("r1", 2, "human:user:erin", "erin", reason="Which invoice?", reason_by="erin"),
            _version("r1", 3, "human:alice", "alice", reason="Which invoice?", reason_by="erin"),
            # erin only linked a related report: her name is the writer and nothing else.
            _version("r2", 1, "human:alice", "alice"),
            _version("r2", 2, "human:user:erin", "erin"),
            # erin linked another through her service account, whose principal is not her name.
            _version("r5", 1, "human:alice", "alice"),
            _version("r5", 2, "process:sa:erin-bot", "erin"),
        ),
    )
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 4

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    assert (await ch.query_one(NAMED, erin))["n"] == 0
    rows = await ch.query_all(
        "SELECT report_id, version, problem, reason, reason_by, actor, written_by"
        " FROM loom.knowledge_reports ORDER BY report_id, version"
    )
    assert [
        (r["report_id"], r["version"], r["actor"], r["written_by"], r["reason_by"]) for r in rows
    ] == [
        ("r1", 1, "human:alice", "alice", ""),
        ("r1", 2, "", "", ""),
        ("r1", 3, "human:alice", "alice", ""),
        ("r2", 1, "human:alice", "alice", ""),
        ("r2", 2, "", "", ""),
        ("r5", 1, "human:alice", "alice", ""),
        ("r5", 2, "", "", ""),
    ]
    assert {r["reason"] for r in rows} == {""}
    assert {r["problem"] for r in rows} == {"The price changed."}


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_a_worded_resolution_goes_with_its_author_and_a_reference_stays(
    tmp_path: Path,
) -> None:
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_reports"),
        _versions(
            _version("r3", 1, "human:alice", "alice", target_kind=""),
            # erin resolved a missing-knowledge report in her own words; mark's link carried them.
            _version(
                "r3", 2, "human:erin", "erin", target_kind="", resolution=FAQ, reason_by="erin"
            ),
            _version(
                "r3",
                3,
                "human:mark",
                "mark",
                target_kind="",
                resolution=FAQ,
                reason_by="erin",
                related=("r4",),
            ),
            # A target's resolution is the checked revision number, no one's words.
            _version("r4", 1, "human:alice", "alice"),
            _version("r4", 2, "human:erin", "erin", resolution="7"),
            # erin resolved another by a reference and said why: the address is not her
            # words, the reason is.
            _version("r6", 1, "human:alice", "alice", target_kind=""),
            _version(
                "r6",
                2,
                "human:erin",
                "erin",
                target_kind="",
                resolution="12",
                resolution_kind="shared",
                reason="Published last week.",
                reason_by="erin",
            ),
        ),
    )
    erin = {"spellings": ["erin"]}
    assert (await ch.query_one(NAMED, erin))["n"] == 4

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    assert (await ch.query_one(NAMED, erin))["n"] == 0
    rows = await ch.query_all(
        "SELECT report_id, version, resolution_revision, resolution_kind, resolution_key,"
        " reason, reason_by, related, actor"
        " FROM loom.knowledge_reports ORDER BY report_id, version"
    )
    assert [
        (r["report_id"], r["version"], r["resolution_revision"], r["reason_by"], r["actor"])
        for r in rows
    ] == [
        ("r3", 1, "", "", "human:alice"),
        ("r3", 2, "", "", ""),
        ("r3", 3, "", "", "human:mark"),
        ("r4", 1, "", "", "human:alice"),
        ("r4", 2, "7", "", ""),
        ("r6", 1, "", "", "human:alice"),
        ("r6", 2, "12", "", ""),
    ]
    assert rows[2]["related"] == ["r4"]
    # The reference keeps its kind and key beside its revision; erin's reason is gone.
    assert [(r["resolution_kind"], r["resolution_key"], r["reason"]) for r in rows] == [
        *[("", "", "")] * 6,
        ("shared", KEY, ""),
    ]


def _removal(report_id: str, version: int, writer: str, action: str, reason_by: str = "") -> str:
    """A version of a removal request filed by alice, its stored action `action`."""
    reason = "Not ours to remove." if reason_by else ""
    return (
        f"('o', 'ns', '{report_id}', {version}, 'remove', 'dismissed', 'document',"
        f" 'zoom://acme/weekly', 'alice', '{reason}', '{reason_by}', '{action}',"
        f" 'human:{writer}', '{writer}', now64(3))"
    )


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_a_declined_request_keeps_its_kind_without_the_decliner_s_words(
    tmp_path: Path,
) -> None:
    declined = resolution_action_text("declined", "", "Not ours to remove.")
    rule = resolution_action_text("rule_added", "r_12", "", "zoom://acme/weekly")
    ch = KeptCH(
        tmp_path,
        ddl("knowledge_reports"),
        "INSERT INTO loom.knowledge_reports (org, namespace, report_id, version, kind, state,"
        " target_kind, target_key, reporter, reason, reason_by, resolution_action, actor,"
        " written_by, created_at) SETTINGS optimize_on_insert = 0 VALUES "
        + ", ".join(
            [
                _removal("r7", 1, "alice", ""),
                _removal("r7", 2, "erin", declined, reason_by="erin"),
                _removal("r8", 1, "alice", ""),
                # What erin did is no one's words: the rule's id and the item's address stay.
                _removal("r8", 2, "erin", rule),
            ]
        ),
    )

    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)

    rows = await ch.query_all(
        "SELECT report_id, version, reason, resolution_action, actor"
        " FROM loom.knowledge_reports ORDER BY report_id, version"
    )
    assert [(r["report_id"], r["version"], r["resolution_action"], r["reason"]) for r in rows] == [
        ("r7", 1, "", ""),
        ("r7", 2, resolution_action_text("declined", "", ""), ""),
        ("r8", 1, "", ""),
        ("r8", 2, rule, ""),
    ]
    assert [r["actor"] for r in rows] == ["human:alice", "", "human:alice", ""]


class _Counted:
    """Every count finds one row, so each step submits its mutation."""

    async def query_one(self, sql: str, **_: Any) -> dict[str, int]:
        return {"n": 1}


@pytest.mark.asyncio
@pytest.mark.usefixtures("unfenced")
async def test_no_report_erasure_is_keyed_by_a_target(monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting a memory, a document or a source deletes no report: a report leaves with
    its reporter's erasure or its namespace's, so no step selects rows by what they are
    about. What the scrub assigns is not a selection."""
    from server.erasure.store import mutations

    wheres: list[str] = []

    async def record(table: str, *, mutation: str = "", where: str, **kw: Any) -> None:
        wheres.append(where)

    monkeypatch.setattr(mutations, "run_mutation", record)
    monkeypatch.setattr(mutations, "run_lightweight_delete", record)
    ch: Any = _Counted()
    await ledger_steps.delete_knowledge_reports_by_user("o", ["erin"], ch=ch)
    await ledger_steps.delete_knowledge_reports_by_namespace("o", "ns", ch=ch)
    # The user's delete and scrub, and the namespace's delete.
    assert len(wheres) == 3
    assert not [w for w in wheres if "target_" in w]
