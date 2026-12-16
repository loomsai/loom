"""Discard gives up only a failed change that never replaced a live table."""

import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import UUID, uuid4

import pytest
from fastapi import HTTPException

from server.insights.api.models_provider_setup import ProviderDiscardInput, ProviderRetryInput
from server.insights.app import provider_discard as discard
from server.insights.app import provider_retry as retry
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.domain.provider_setup import discarded_row
from server.insights.store.provider_cleanup import RebuildPublished, discard_rebuild_copies
from server.insights.store.provider_lock import ConfigurationLockUnavailable

ZERO = UUID(int=0)


@pytest.fixture
def rows(monkeypatch):
    lock = SimpleNamespace(held=True)

    @asynccontextmanager
    async def configuration_lock():
        yield lock

    parent = {
        "config_id": uuid4(),
        "parent_id": ZERO,
        "state": "active",
        "envelope": "parent-sealed",
        "progress": json.dumps({"phase": "activate", "manifest": {"job_id": "x"}}),
        "error_code": "",
        "created_at": "parent",
        "version": 300,
    }
    failed = {
        "config_id": uuid4(),
        "parent_id": parent["config_id"],
        "state": "failed",
        "envelope": "new-sealed",
        "progress": json.dumps({"phase": "rebuild", "cursor": 9, "recipe": {"views": "x"}}),
        "error_code": "rebuild_rebuild_failed",
        "created_at": "kept",
        "version": 200,
    }
    current = [failed, parent]
    calls = []
    monkeypatch.setattr(discard, "configuration_lock", configuration_lock)
    monkeypatch.setattr(discard, "configurations", AsyncMock(side_effect=lambda: list(current)))
    monkeypatch.setattr(discard, "_open_active", Mock())
    monkeypatch.setattr(
        discard,
        "discard_rebuild_copies",
        AsyncMock(side_effect=lambda *a, **k: calls.append("drop") or []),
    )
    monkeypatch.setattr(
        discard,
        "write_configuration",
        AsyncMock(side_effect=lambda row: calls.append("write")),
    )
    monkeypatch.setattr(discard, "time_ns", lambda: 100)
    return SimpleNamespace(failed=failed, parent=parent, current=current, calls=calls, lock=lock)


async def _discard(config_id):
    return await discard.discard_configuration(ProviderDiscardInput(config_id=config_id))


@pytest.mark.asyncio
async def test_discard_drops_the_copies_then_commits_the_failed_id_as_its_parent(rows):
    result = await _discard(rows.failed["config_id"])
    assert (result.config_id, result.state) == (str(rows.failed["config_id"]), "active")
    assert rows.calls == ["drop", "write"]
    assert discard.discard_rebuild_copies.await_args.args == (rows.failed["config_id"],)
    written = discard.write_configuration.await_args.args[0]
    assert written == {
        **rows.failed,
        "state": "active",
        "envelope": "parent-sealed",
        "progress": "{}",
        "error_code": "",
        "version": 301,
    }
    discard._open_active.assert_called_once_with("parent-sealed")


@pytest.mark.asyncio
async def test_discard_reads_the_transition_in_order(rows, monkeypatch):
    """A replica that has not seen a newer row would let a stale transition be discarded."""
    from server.core.ch import sequential_reads_active

    ordered: list[bool] = []

    async def configurations():
        ordered.append(sequential_reads_active())
        return list(rows.current)

    monkeypatch.setattr(discard, "configurations", configurations)
    await _discard(rows.failed["config_id"])
    assert ordered == [True]


@pytest.mark.asyncio
@pytest.mark.parametrize("progress", ["{}", '{"phase":"snapshot"}', '{"phase":"publish"}'])
async def test_discard_accepts_every_step_before_publish_finished(rows, progress):
    rows.failed["progress"] = progress
    await _discard(rows.failed["config_id"])
    assert rows.calls == ["drop", "write"]


def test_an_environment_parent_keeps_only_its_environment_keys():
    parent = {
        "config_id": uuid4(),
        "state": "environment",
        "envelope": "",
        "progress": json.dumps(
            {"action": "environment", "environment": "{}", "manifest": {}, "phase": "activate"}
        ),
    }
    failed = {"config_id": uuid4(), "state": "failed", "envelope": "x", "progress": "{}"}
    row = discarded_row(failed, parent, 7)
    assert (row["state"], row["envelope"], row["version"]) == ("environment", "", 7)
    assert json.loads(row["progress"]) == {"action": "environment", "environment": "{}"}


@pytest.mark.asyncio
async def test_with_nothing_committed_the_failed_id_returns_to_the_environment(rows):
    rows.failed["parent_id"] = ZERO
    rows.current[:] = [rows.failed]
    await _discard(rows.failed["config_id"])
    written = discard.write_configuration.await_args.args[0]
    assert (written["state"], written["envelope"], written["version"]) == ("environment", "", 201)
    assert json.loads(written["progress"]) == {"action": "environment"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("change", "message"),
    [
        ("other", "Model transition changed"),
        ("none", "Model transition changed"),
        ("queued", "Only a failed model transition"),
        ("unreadable", "Cannot tell how far"),
        ("cleanup", "step: cleanup"),
        ("activate", "step: activate"),
        ("parent", "Model settings changed under"),
        ("published", "step: rebuild"),
        ("unproven", "could not be proven"),
    ],
)
async def test_each_refusal_writes_nothing(rows, change, message):
    config_id = rows.failed["config_id"]
    if change == "other":
        config_id = uuid4()
    elif change == "none":
        rows.current[:] = [rows.parent]
    elif change == "queued":
        rows.failed["state"] = "queued"
    elif change == "unreadable":
        rows.failed["progress"] = '{"phase":"elsewhere"}'
    elif change in ("cleanup", "activate"):
        rows.failed["progress"] = json.dumps({"phase": change})
    elif change == "parent":
        rows.failed["parent_id"] = uuid4()
    elif change == "published":
        discard.discard_rebuild_copies.side_effect = RebuildPublished("memories_backup")
    else:
        discard.discard_rebuild_copies.side_effect = ValueError("foreign copy")
    with pytest.raises(HTTPException, match=message) as error:
        await _discard(config_id)
    assert error.value.status_code == 409
    discard.write_configuration.assert_not_awaited()
    if change not in ("published", "unproven"):
        discard.discard_rebuild_copies.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lost_lock_after_the_drops_writes_nothing(rows):
    async def drop(*args, held, **kwargs):
        rows.lock.held = False
        return []

    discard.discard_rebuild_copies.side_effect = drop
    with pytest.raises(HTTPException) as error:
        await _discard(rows.failed["config_id"])
    assert error.value.status_code == 503
    discard.write_configuration.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_discarded_change_cannot_be_retried(rows, monkeypatch):
    await _discard(rows.failed["config_id"])
    rows.current[:] = [discard.write_configuration.await_args.args[0], rows.parent]
    monkeypatch.setattr(retry, "configuration_lock", discard.configuration_lock)
    monkeypatch.setattr(retry, "configurations", discard.configurations)
    with pytest.raises(HTTPException, match="Model transition changed"):
        await retry.retry_configuration(ProviderRetryInput(config_id=rows.failed["config_id"]))


# The copies themselves.

JOB = uuid4()
MARK = f"provider-rebuild:{JOB}:{uuid4()}"


def _copy(table, kind):
    return f"_provider_rebuild_{JOB.hex}_{table}_{kind}"


def _client(*censuses):
    client = AsyncMock()
    client.query_all.side_effect = [
        [{"name": name, "comment": comment} for name, comment in census] for census in censuses
    ]
    client.query_one.return_value = {"running": 0}
    return client


LIVE = [(table, "") for table in REBUILD_TABLES]


@pytest.mark.asyncio
async def test_only_the_job_copies_are_dropped_never_a_live_table():
    table = REBUILD_TABLES[0]
    copies = [
        (_copy(table, "source"), f"{MARK}:snapshot"),
        (_copy(table, "publish"), f"{MARK}:snapshot:complete:{'a' * 64}:publish:x:y"),
        (_copy(table, "target"), f"{MARK}:target:{'b' * 64}"),
    ]
    client = _client([*LIVE, *copies], LIVE)
    dropped = await discard_rebuild_copies(JOB, held=lambda: True, ch=client)
    assert dropped == [name for name, _ in copies]
    assert [call.args[0] for call in client.execute.await_args_list] == [
        f"DROP TABLE IF EXISTS `loom`.`{name}` SYNC" for name in dropped
    ]
    assert client.query_all.await_args_list[0].args[1]["prefix"] == f"_provider_rebuild_{JOB.hex}_"


@pytest.mark.asyncio
async def test_no_copies_is_success_without_ddl():
    client = _client(LIVE, LIVE)
    assert await discard_rebuild_copies(JOB, held=lambda: True, ch=client) == []
    client.execute.assert_not_awaited()
    client.query_one.assert_not_awaited()  # no idle check over an empty table list


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("census", "error"),
    [
        ([(_copy(REBUILD_TABLES[0], "backup"), f"{MARK}:snapshot")], RebuildPublished),
        ([(REBUILD_TABLES[0], f"{MARK}:snapshot:complete")], RebuildPublished),
        ([(_copy(REBUILD_TABLES[0], "source"), f"provider-rebuild:{uuid4()}:x")], ValueError),
        ([(_copy(REBUILD_TABLES[0], "source"), "")], ValueError),
        ([(f"_provider_rebuild_{JOB.hex}_unknown", f"{MARK}:snapshot")], ValueError),
        ([(_copy("not_a_table", "source"), f"{MARK}:snapshot")], ValueError),
    ],
)
async def test_an_unproven_census_refuses_before_any_drop(census, error):
    table = REBUILD_TABLES[1]
    client = _client([*LIVE, (_copy(table, "source"), f"{MARK}:snapshot"), *census])
    with pytest.raises(error):
        await discard_rebuild_copies(JOB, held=lambda: True, ch=client)
    client.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_a_lost_lock_stops_the_next_drop():
    table = REBUILD_TABLES[0]
    copies = [(_copy(table, "source"), f"{MARK}:snapshot"), (_copy(table, "target"), MARK)]
    client = _client([*LIVE, *copies])
    held = iter([True, False])
    with pytest.raises(ConfigurationLockUnavailable):
        await discard_rebuild_copies(JOB, held=lambda: next(held), ch=client)
    assert client.execute.await_count == 1


@pytest.mark.asyncio
async def test_a_copy_left_after_the_drops_fails():
    table = REBUILD_TABLES[0]
    copy = (_copy(table, "source"), f"{MARK}:snapshot")
    client = _client([*LIVE, copy], [*LIVE, copy])
    with pytest.raises(ValueError, match="left rebuild copies"):
        await discard_rebuild_copies(JOB, held=lambda: True, ch=client)
