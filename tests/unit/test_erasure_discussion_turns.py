"""The erasure steps of `loom.discussion_turns`, through a recording client: a namespace's
maps go in one lightweight delete; a user's go by whole key, read sequentially a slice of
spellings at a time; a repair deletes only the versions written before its census."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_discussion_turns as steps
from server.erasure.store.predicates import NS_EQ
from tests.unit.ch_fake import RecordingCH

CUT = datetime(2026, 11, 3, 14, 0)


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str, dict[str, Any]]]:
    sent: list[tuple[str, str, dict[str, Any]]] = []

    async def submit(
        table: str, *, tag: str, statement: str, params: dict[str, Any], **_: Any
    ) -> None:
        sent.append((table, " ".join(statement.split()), params))

    monkeypatch.setattr(erasure_mutations, "_submit_and_wait", submit)
    return sent


async def test_a_namespace_goes_in_one_lightweight_delete(deletes: list[Any]) -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 4}])
    assert await steps.delete_by_namespace("acme", "team", ch=ch) == 4  # type: ignore[arg-type]
    ((table, statement, params),) = deletes
    assert table == "loom.discussion_turns"
    assert statement.startswith("DELETE FROM loom.discussion_turns") and "ALTER" not in statement
    assert NS_EQ in statement and params["ns"] == "team"
    assert "FINAL" not in ch.statements("SELECT count()")[0].sql


async def test_a_repair_deletes_only_versions_before_the_census(deletes: list[Any]) -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 1}])
    await steps.delete_by_namespace("acme", "team", before=CUT, ch=ch)  # type: ignore[arg-type]
    ((_table, statement, params),) = deletes
    assert "version < toUnixTimestamp64Nano({cut:DateTime64(3)})" in statement
    assert params["cut"] == CUT


async def test_an_empty_namespace_sends_no_delete(deletes: list[Any]) -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}])
    assert await steps.delete_by_namespace("acme", "team", ch=ch) == 0  # type: ignore[arg-type]
    assert deletes == []


async def test_a_user_loses_every_key_holding_a_row_of_theirs(deletes: list[Any]) -> None:
    keys = [{"namespace": "team", "source_uri": f"upload://{i}", "revision": 1} for i in range(3)]
    ch = (
        RecordingCH()
        .on("SELECT DISTINCT namespace, source_uri, revision", keys)
        .on("SELECT count() AS n", [{"n": 3}])
    )
    n = await steps.delete_by_user("acme", ["ana", "ana@acme.com"], ch=ch)  # type: ignore[arg-type]
    assert n == 3
    (read,) = ch.statements("SELECT DISTINCT")
    assert "lowerUTF8(user_id) IN {uids:Array(String)}" in read.sql
    assert read.params["uids"] == ["ana", "ana@acme.com"]
    ((_table, statement, params),) = deletes
    assert statement.startswith("DELETE FROM loom.discussion_turns")
    assert "(namespace, source_uri, revision) IN" in statement and "user_id" not in statement
    assert params["keys"] == [("team", f"upload://{i}", 1) for i in range(3)]


async def test_a_user_with_no_rows_sends_no_delete(deletes: list[Any]) -> None:
    ch = RecordingCH().on("SELECT DISTINCT", [])
    assert await steps.delete_by_user("acme", ["ben"], ch=ch) == 0  # type: ignore[arg-type]
    assert deletes == [] and ch.statements("SELECT count()") == []


async def test_a_users_repair_bounds_the_read_and_the_delete(deletes: list[Any]) -> None:
    ch = (
        RecordingCH()
        .on("SELECT DISTINCT", [{"namespace": "team", "source_uri": "u", "revision": 2}])
        .on("SELECT count() AS n", [{"n": 1}])
    )
    await steps.delete_by_user("acme", ["ana"], before=CUT, ch=ch)  # type: ignore[arg-type]
    (read,) = ch.statements("SELECT DISTINCT")
    assert "version < toUnixTimestamp64Nano" in read.sql
    ((_table, statement, _params),) = deletes
    assert "version < toUnixTimestamp64Nano" in statement


async def test_the_census_repair_counts_what_is_left() -> None:
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 2}])
    n = await steps.count_before(
        "acme",
        "user",
        "ana",
        spellings=["ana"],
        verified_at=CUT,
        ch=ch,  # type: ignore[arg-type]
    )
    assert n == 2
    (read,) = ch.statements("SELECT count()")
    assert read.params == {"uids": ["ana"], "org": "acme", "cut": CUT}
    ch = RecordingCH().on("SELECT count() AS n", [{"n": 0}])
    await steps.count_before(
        "acme",
        "namespace",
        ["a", "b"],
        spellings=[],
        verified_at=CUT,
        ch=ch,  # type: ignore[arg-type]
    )
    assert ch.statements("SELECT count()")[0].params["ns"] == ["a", "b"]
