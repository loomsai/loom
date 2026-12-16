"""A retried `loom.memory` insert leaves one row in the tables its views fill
(`loom.memory_versions`, `loom.memory_code_link_queue`), on a server whose default for
`deduplicate_blocks_in_dependent_materialized_views` is 0 as on one at 1.

The default is 0 for a statement that names `compatibility = '26.1'`, the level before
the default became 1, and a setting the statement names itself wins over the level: the
tests send the level with the insert, so no profile another test uses changes. Each test
writes one key of an org of its own, which the session purge removes.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch import CHClient
from server.core.ch_errors import error_code
from server.core.ch_writes import committed_insert_settings, mirrored_insert_settings
from server.memory import store as M
from tests.integration._resources import unique_org
from tests.integration.test_erasure_ledger_actor_ch import ch as ch

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "mirror-retry"
# The source table, then the targets of its two views.
TABLES = ("memory", "memory_versions", "memory_code_link_queue")
# The newest level at which the server's default for the view setting is 0.
LEVEL_WITH_THE_SETTING_OFF = "26.1"
# ClickHouse's VIOLATED_CONSTRAINT.
VIOLATED_CONSTRAINT = 469


def _one_batch(ch: CHClient, monkeypatch: pytest.MonkeyPatch, level: str = "") -> CHClient:
    """`ch` with its `loom.memory` inserts made attempts of one batch: each names the
    same deduplication token, as the retries of one insert do. With `level`, each also
    names that `compatibility` level."""
    token = uuid.uuid4().hex
    send = ch.insert

    async def insert(
        table: str, rows: list[dict[str, Any]], settings: Any = None, **kw: Any
    ) -> None:
        if table == "loom.memory":
            settings = {**(settings or {}), "insert_deduplication_token": token}
            if level:
                settings["compatibility"] = level
        await send(table, rows, settings, **kw)

    monkeypatch.setattr(ch, "insert", insert)
    return ch


@pytest.fixture
def setting_off(ch: CHClient, monkeypatch: pytest.MonkeyPatch) -> CHClient:
    """A client on which the server's default for the view setting is 0."""
    return _one_batch(ch, monkeypatch, LEVEL_WITH_THE_SETTING_OFF)


@pytest.fixture
def default_profile(ch: CHClient, monkeypatch: pytest.MonkeyPatch) -> CHClient:
    return _one_batch(ch, monkeypatch)


def _row(org: str) -> dict[str, Any]:
    value = "a retried write"
    return M.build_first_version_row(
        {
            "org": org,
            "namespace": NS,
            "agent": "bot",
            "user_id": "-",
            "session_id": "-",
            "memory_key": f"retried-{uuid.uuid4().hex[:12]}",
            "memory_type": "semantic",
            "value": json.dumps(value),
            "value_json": json.dumps({"v": value}),
            "content_sha256": hashlib.sha256(value.encode()).hexdigest(),
            "confidence": 1.0,
            "actor": "process:itest",
            "source_class": "extracted",
            "version": M.next_version(),
        },
        now=datetime.now(UTC).replace(tzinfo=None),
    )


async def _held(ch: CHClient, row: dict[str, Any]) -> dict[str, int]:
    """How many stored rows of each table carry the row's key and version: counted
    without `FINAL`, so a row written twice reads as two."""
    held = {}
    for table in TABLES:
        got = await ch.query_one(
            f"SELECT count() AS n FROM loom.{table}"
            " WHERE org = {org:String} AND namespace = {ns:String}"
            " AND memory_key = {key:String} AND version = {version:UInt64}"
            " SETTINGS select_sequential_consistency = 1",
            params={
                "org": row["org"],
                "ns": NS,
                "key": row["memory_key"],
                "version": row["version"],
            },
        )
        assert got is not None
        held[table] = int(got["n"])
    return held


ONCE = dict.fromkeys(TABLES, 1)


async def test_a_retry_on_a_profile_with_the_setting_off_leaves_one_row_each(
    setting_off: CHClient,
) -> None:
    """Three attempts of one insert through `insert_memory_versions` leave the row once
    in `loom.memory`, in the history and in the code-link queue. Fails when the insert
    does not pin the view setting: the second and third attempts then add a row to each
    view target."""
    row = _row(unique_org("mirror-retry"))
    for _ in range(3):
        assert await M.insert_memory_versions([row], ch=setting_off) == 1
    assert await _held(setting_off, row) == ONCE


@pytest.mark.destructive
async def test_a_failed_history_write_is_completed_by_its_retry_on_that_profile(
    setting_off: CHClient,
) -> None:
    """An attempt whose history write is refused leaves the head row and no history row;
    its retries write the history row once and the queue row once. Fails when a retry is
    dropped before the views, or when the view targets do not deduplicate it.

    The refused attempt is sent by the client with the settings `insert_memory_versions`
    sends: a send that fails inside `insert_memory_versions` keeps the key's write fence
    until its lease ends, which refuses the retries this test is about."""
    row = _row(unique_org("mirror-retry"))
    constraint = f"mirror_retry_{uuid.uuid4().hex[:12]}"
    # A constraint binds no parameter; the key is the test's own hex.
    await setting_off.execute(
        f"ALTER TABLE loom.memory_versions ADD CONSTRAINT {constraint}"
        f" CHECK memory_key != '{row['memory_key']}'"
    )
    try:
        with pytest.raises(Exception) as refused:  # the code is checked below
            await setting_off.insert(
                "loom.memory", [dict(row)], settings=mirrored_insert_settings()
            )
        assert error_code(refused.value) == VIOLATED_CONSTRAINT
        held = await _held(setting_off, row)
        assert (held["memory"], held["memory_versions"]) == (1, 0), held
    finally:
        await setting_off.execute(
            f"ALTER TABLE loom.memory_versions DROP CONSTRAINT IF EXISTS {constraint}"
        )
    for _ in range(2):
        assert await M.insert_memory_versions([row], ch=setting_off) == 1
    assert await _held(setting_off, row) == ONCE


async def test_the_profile_really_is_off(setting_off: CHClient) -> None:
    """The control of the two tests above: the same three attempts with the committed
    settings alone, which do not name the view setting, write the code-link queue row
    three times. Fails when the client's default for the setting is not 0, in which case
    those tests prove nothing. The queue is the witness: it is a plain MergeTree, while
    the history is a ReplacingMergeTree whose merge can fold equal rows before they are
    counted."""
    row = _row(unique_org("mirror-retry"))
    for _ in range(3):
        await setting_off.insert("loom.memory", [dict(row)], settings=committed_insert_settings())
    held = await _held(setting_off, row)
    assert held["memory"] == 1, held
    assert held["memory_code_link_queue"] == 3, held
    assert 1 <= held["memory_versions"] <= 3, held


async def test_two_attempts_on_the_default_profile_leave_one_row_each(
    default_profile: CHClient,
) -> None:
    """On the server's own profile two attempts of one insert leave the row once in each
    table. Fails when a retry writes a view target twice at the default."""
    row = _row(unique_org("mirror-retry"))
    for _ in range(2):
        assert await M.insert_memory_versions([row], ch=default_profile) == 1
    assert await _held(default_profile, row) == ONCE
