"""The identity decision rows and their erasure: `decision_rows` writes every column of
`loom.entity_decisions` with the principals case-folded, a user erasure scrubs the
user's words and principal from the decisions they made or revoked without changing
which decisions are in force, and the census then counts none."""

from __future__ import annotations

import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_ledgers
from server.erasure.store import steps_memory as memory_steps
from server.erasure.store.predicates import DECISION_PERSON, label_actors
from server.memory.store import entity_identity
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

_AT = datetime(2026, 1, 1, tzinfo=UTC)


def _decision(decision_id: str, actor: str, *, version: int = 1, **kw: Any) -> list[dict[str, Any]]:
    return entity_identity.decision_rows(
        org="o",
        namespace=kw.pop("namespace", "ns"),
        decision_id=decision_id,
        kind="same",
        entity=kw.pop("entity", "Ada"),
        other=kw.pop("other", "A. Lovelace"),
        keep="Ada",
        reason=kw.pop("reason", "same person"),
        actor=actor,
        source_class="direct",
        decided_at=_AT,
        version=version,
        **kw,
    )


def test_the_rows_write_every_column_once_per_name() -> None:
    schema = (Path(__file__).resolve().parents[2] / "schemas" / "schema.sql").read_text()
    body = schema.split("CREATE TABLE IF NOT EXISTS loom.entity_decisions\n", 1)[1]
    columns = set(re.findall(r"^\s+`([a-z_]+)`", body.split("\nENGINE", 1)[0], re.M))
    rows = _decision("00000000-0000-0000-0000-000000000001", "human:Ana", revoked_by="Human:BO")
    assert [r["name"] for r in rows] == ["Ada", "A. Lovelace"]
    assert all(set(r) == columns for r in rows)
    # stored as a user erasure matches them, and the only people a row names
    assert {(r["actor"], r["revoked_by"]) for r in rows} == {("human:ana", "human:bo")}
    assert {(r["user_id"], r["session_id"]) for r in rows} == {("-", "-")}
    assert [r["name"] for r in _decision("d", "human:a", other="Ada")] == ["Ada"]
    summary = entity_identity.decision_rows(
        org="o",
        namespace="ns",
        decision_id="d",
        kind="pass_summary",
        entity="",
        actor="",
        source_class="derived",
        decided_at=_AT,
        version=1,
        reason="{}",
    )
    assert [r["name"] for r in summary] == [""]


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_a_user_erasure_scrubs_their_decisions_and_keeps_which_are_in_force(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = KeptCH(tmp_path, ddl("entity_decisions"))
    monkeypatch.setattr(erasure_mutations, "_default_client", lambda: kept)
    mine, revoked, theirs = (f"00000000-0000-0000-0000-00000000000{i}" for i in (1, 2, 3))
    rows = [
        *_decision(mine, "Human:Ana@Example.com"),
        *_decision(revoked, "human:bo"),
        # the revoke, by a mixed-case spelling of the same user
        *_decision(
            revoked,
            "human:bo",
            version=2,
            revoked_at=_AT,
            revoked_by="HUMAN:ana@example.com",
            revoke_reason="not the same person",
        ),
        *_decision(theirs, "human:bo", entity="Grace", other="G. Hopper"),
    ]
    await entity_identity.insert_decision_rows(kept, rows)  # type: ignore[arg-type]
    in_force = await entity_identity.namespace_decisions(kept, org="o", namespace="ns")  # type: ignore[arg-type]
    assert sorted(d.decision_id for d in in_force) == [mine, theirs]

    spellings = ["ana@example.com"]
    residue = (
        f"SELECT count() AS n FROM loom.entity_decisions WHERE org = 'o' AND {DECISION_PERSON}"
    )
    params = {"label_actors": label_actors(spellings)}
    assert (await kept.query_all(residue, params))[0]["n"] == 4
    assert await steps_ledgers.scrub_entity_decisions_by_user("o", spellings, ch=kept) == 4  # type: ignore[arg-type]
    assert (await kept.query_all(residue, params))[0]["n"] == 0

    after = await entity_identity.namespace_decisions(kept, org="o", namespace="ns")  # type: ignore[arg-type]
    assert sorted(d.decision_id for d in after) == [mine, theirs]
    stored = await kept.query_all(
        "SELECT toString(decision_id) AS id, name, version, actor, reason, revoked_by,"
        " revoke_reason FROM loom.entity_decisions ORDER BY id, version, name"
    )
    scrubbed = {(r["id"], r["version"]): r for r in stored}
    assert (scrubbed[mine, 1]["actor"], scrubbed[mine, 1]["reason"]) == ("<erased>", "")
    # the revoke keeps its writer and loses only the user's principal and words
    revoke = scrubbed[revoked, 2]
    assert (revoke["actor"], revoke["reason"]) == ("human:bo", "same person")
    assert (revoke["revoked_by"], revoke["revoke_reason"]) == ("<erased>", "")
    assert scrubbed[theirs, 1]["actor"] == "human:bo"
    # a second run finds nothing and mutates nothing
    assert await steps_ledgers.scrub_entity_decisions_by_user("o", spellings, ch=kept) == 0  # type: ignore[arg-type]

    await entity_identity.insert_decision_rows(kept, _decision(theirs, "human:bo", namespace="b"))  # type: ignore[arg-type]
    # every version a merge has not yet folded goes
    assert await memory_steps.delete_entity_decisions_by_namespace("o", "ns", ch=kept) >= 6  # type: ignore[arg-type]
    left = await kept.query_all("SELECT DISTINCT namespace FROM loom.entity_decisions")
    assert left == [{"namespace": "b"}]
