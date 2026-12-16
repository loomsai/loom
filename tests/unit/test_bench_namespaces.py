"""bench/bench_namespaces.py — bench namespaces register as bench with capture on,
and are erased when the run ends, including after a failure or an interrupt."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import pytest

from bench.bench_namespaces import (
    BENCH_OWNER_EMAIL,
    erase_bench_namespaces,
    erase_bench_namespaces_sync,
    erase_on_exit,
    erase_on_exit_sync,
    erasure_bodies,
    forget_bench_namespace,
    gc_command,
    register_bench_namespace,
    register_body,
    remember_bench_namespace,
)


def test_register_body_turns_capture_on_and_keeps_caller_fields() -> None:
    body = register_body("dev", "lme-abc", description="LongMemEval item q1")
    assert body["org"] == "dev" and body["namespace"] == "lme-abc"
    assert body["capture_generation_io"] is True
    assert body["owner_email"] == BENCH_OWNER_EMAIL and body["tags"] == ["bench"]
    # No retention by default: a per-namespace retention is a table-level TTL
    # clause and registering one re-issues MODIFY TTL on eight tables; bench
    # namespaces retire through namespaces-gc by idleness.
    assert "retention_days" not in body
    assert register_body("dev", "lme-abc", description="x", retention_days=7)["retention_days"] == 7
    off = register_body("dev", "lme-abc", description="x", capture=False, retention_days=0)
    assert "capture_generation_io" not in off  # the server default applies unchanged
    assert "retention_days" not in off
    extra = register_body(
        "dev", "mab-1", description="x", extra={"default_conflict_policy": "newest_wins"}
    )
    assert extra["default_conflict_policy"] == "newest_wins"
    assert extra["capture_generation_io"] is True


@pytest.mark.asyncio
async def test_register_posts_once_and_never_raises() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append((path, body))
        return {"ok": True}

    assert await register_bench_namespace(_post, org="dev", namespace="lme-1", description="d")
    assert calls == [("/v1/namespace.register", register_body("dev", "lme-1", description="d"))]

    async def _boom(path: str, body: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("503")

    # a failed registration is logged, not raised: the bench keeps running
    assert not await register_bench_namespace(_boom, org="dev", namespace="lme-2", description="d")


def test_harnesses_expose_the_flag() -> None:
    import pathlib

    for f in ("bench/longmemeval.py", "bench/locomo_qa.py"):
        src = pathlib.Path(f).read_text()
        assert "--no-capture-consent" in src and "register_bench_namespace" in src


def test_register_body_registers_the_namespace_as_bench_traffic() -> None:
    """Without a bench kind or class, a registered row is production traffic that
    the idle-namespace gc never retires; a kept namespace stays bench traffic but
    is `memory` so the gc leaves it for the run that reuses it."""
    body = register_body("dev", "lme-abc", description="x")
    assert body["kind"] == "bench" and body["traffic_class"] == "bench"
    kept = register_body("dev", "lme-abc", description="x", keep=True)
    assert kept["kind"] == "memory" and kept["traffic_class"] == "bench"


def test_erasure_bodies_batch_the_names_into_list_scoped_erasures() -> None:
    bodies = erasure_bodies("dev", ["a", "b", "c"], batch=2)
    assert [json.loads(b["scope_value"]) for b in bodies] == [
        {"namespaces": ["a", "b"]},
        {"namespaces": ["c"]},
    ]
    assert {b["scope_type"] for b in bodies} == {"namespace_list"}
    assert {b["external"] for b in bodies} == {False}
    assert erasure_bodies("dev", []) == []


def test_namespace_scope_erases_each_name_on_its_own() -> None:
    # Admin on a namespace may erase it; the server takes no `external` there.
    assert erasure_bodies("dev", ["a", "b"], scope="namespace") == [
        {
            "org": "dev",
            "scope_type": "namespace",
            "scope_value": "a",
            "requester": BENCH_OWNER_EMAIL,
        },
        {
            "org": "dev",
            "scope_type": "namespace",
            "scope_value": "b",
            "requester": BENCH_OWNER_EMAIL,
        },
    ]


@pytest.mark.asyncio
async def test_erase_on_exit_with_namespace_scope_and_its_refusals(
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls: list[dict[str, Any]] = []

    async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(body)
        if body["scope_value"] == "lme-scope-refused":
            raise RuntimeError("403 admin required")
        return {}

    async with erase_on_exit(_post, org="dev", scope="namespace"):
        remember_bench_namespace("dev", "lme-a")
        remember_bench_namespace("dev", "lme-scope-refused")  # logged, the next one still goes
        remember_bench_namespace("dev", "lme-b")
    assert [(c["scope_type"], c["scope_value"]) for c in calls] == [
        ("namespace", "lme-a"),
        ("namespace", "lme-scope-refused"),
        ("namespace", "lme-b"),
    ]
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="bench.bench_namespaces"):
        assert (
            await erase_bench_namespaces(_post, org="dev", namespaces=["x"], scope="namespace") == 1
        )
    assert "erased 1 bench namespace(s) in dev (scope=namespace)" in caplog.text


def _names_sent(bodies: list[dict[str, Any]]) -> list[list[str]]:
    return [json.loads(b["scope_value"])["namespaces"] for b in bodies]


@pytest.mark.asyncio
async def test_the_default_batch_keeps_a_request_under_a_minute() -> None:
    """An `erasure.request` answers after its saga has run and is sent with the
    harness's own POST timeout, 60 s in the shared helper. With 200 names a
    request, the cleanup of 400 namespaces is 2 requests that each erase 200
    before they answer; every way into the erasure sends 50."""
    names = [f"lme-{i}" for i in range(400)]
    assert [len(chunk) for chunk in _names_sent(erasure_bodies("dev", names))] == [50] * 8

    sent: list[dict[str, Any]] = []

    async def _post(path: str, body: dict[str, Any]) -> None:
        sent.append(body)

    assert await erase_bench_namespaces(_post, org="dev", namespaces=names) == 400
    assert (
        erase_bench_namespaces_sync(
            lambda _path, body: sent.append(body), org="dev", namespaces=names
        )
        == 400
    )
    async with erase_on_exit(_post, org="batch-async"):
        for name in names:
            remember_bench_namespace("batch-async", name)
    with erase_on_exit_sync(lambda _path, body: sent.append(body), org="batch-sync"):
        for name in names:
            remember_bench_namespace("batch-sync", name)
    assert [len(chunk) for chunk in _names_sent(sent)] == [50] * 32


@pytest.mark.asyncio
async def test_a_passed_batch_is_kept() -> None:
    """A caller that sizes its own requests is not overridden by the default."""
    names = [f"lme-{i}" for i in range(400)]
    assert [len(chunk) for chunk in _names_sent(erasure_bodies("dev", names, batch=200))] == [
        200,
        200,
    ]
    sent: list[dict[str, Any]] = []

    async def _post(path: str, body: dict[str, Any]) -> None:
        sent.append(body)

    await erase_bench_namespaces(_post, org="dev", namespaces=names, batch=200)
    erase_bench_namespaces_sync(
        lambda _path, body: sent.append(body), org="dev", namespaces=names, batch=400
    )
    assert [len(chunk) for chunk in _names_sent(sent)] == [200, 200, 400]


def test_every_namespace_is_in_exactly_one_body() -> None:
    """More requests name the same namespaces: none dropped at a batch edge,
    none sent twice, and a run under one batch is still one request."""
    names = [f"lme-{i}" for i in range(120)]
    chunks = _names_sent(erasure_bodies("dev", names))
    assert [len(chunk) for chunk in chunks] == [50, 50, 20]
    assert [name for chunk in chunks for name in chunk] == names
    assert _names_sent(erasure_bodies("dev", names[:49])) == [names[:49]]


def test_gc_command_names_the_real_cli_and_includes_registered_rows() -> None:
    cmd = gc_command("dev", ["lme-1", "lme-2"])
    # --idle-hours 0: the default 24 would skip a namespace the run wrote today.
    assert cmd.startswith(
        "loom namespaces-gc --org dev --include-registered --idle-hours 0 --erase"
    )
    assert cmd.endswith("--namespace lme-1 --namespace lme-2")
    names = [f"lme-{i}" for i in range(7)]
    assert gc_command("dev", names).endswith("--namespace lme-4 …")


@pytest.mark.asyncio
async def test_erase_on_exit_erases_after_an_error() -> None:
    calls: list[dict[str, Any]] = []

    async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(body)
        return {}

    remember_bench_namespace("dev", "lme-before")  # minted outside the block: kept
    with pytest.raises(RuntimeError):
        async with erase_on_exit(_post, org="dev"):
            remember_bench_namespace("dev", "lme-failed-run")
            remember_bench_namespace("other", "lme-other-org")
            raise RuntimeError("the run died")
    assert [json.loads(c["scope_value"])["namespaces"] for c in calls] == [["lme-failed-run"]]


@pytest.mark.asyncio
async def test_erase_on_exit_runs_when_the_task_is_cancelled() -> None:
    calls: list[dict[str, Any]] = []

    async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(body)
        return {}

    async def _run() -> None:
        async with erase_on_exit(_post, org="dev"):
            remember_bench_namespace("dev", "lme-interrupted")
            await asyncio.sleep(3600)

    task = asyncio.create_task(_run())
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert json.loads(calls[0]["scope_value"])["namespaces"] == ["lme-interrupted"]


@pytest.mark.asyncio
async def test_erase_on_exit_keep_and_refusal_never_raise() -> None:
    async def _refuse(path: str, body: dict[str, Any]) -> dict[str, Any]:
        raise RuntimeError("403 org-admin required")

    async with erase_on_exit(_refuse, org="dev"):
        remember_bench_namespace("dev", "lme-refused")  # logged with the gc command
    calls: list[str] = []

    async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(path)
        return {}

    async with erase_on_exit(_post, org="dev", keep=True):
        remember_bench_namespace("dev", "lme-kept")
    assert calls == []


def test_erase_on_exit_sync_erases_after_an_error() -> None:
    calls: list[dict[str, Any]] = []

    def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(body)
        return {}

    with pytest.raises(KeyboardInterrupt), erase_on_exit_sync(_post, org="dev"):
        remember_bench_namespace("dev", "qabench-sync")
        raise KeyboardInterrupt
    assert json.loads(calls[0]["scope_value"])["namespaces"] == ["qabench-sync"]


def test_register_sync_posts_the_bench_body_and_never_raises() -> None:
    from bench.bench_namespaces import register_bench_namespace_sync

    calls: list[tuple[str, dict[str, Any]]] = []
    assert register_bench_namespace_sync(
        lambda p, b: calls.append((p, b)), org="dev", namespace="qabench-1", description="d"
    )
    assert calls == [("/v1/namespace.register", register_body("dev", "qabench-1", description="d"))]

    def _boom(path: str, body: dict[str, Any]) -> None:
        raise RuntimeError("503")

    assert not register_bench_namespace_sync(_boom, org="dev", namespace="q", description="d")


@pytest.mark.asyncio
async def test_forget_drops_name_from_exit_erasure() -> None:
    """A namespace erased on its own is forgotten; the exit block erases only the rest,
    even when the forgotten name was remembered before the block's other names."""
    calls: list[dict[str, Any]] = []

    async def _post(path: str, body: dict[str, Any]) -> dict[str, Any]:
        calls.append(body)
        return {}

    remember_bench_namespace("dev", "lme-earlier")
    forget_bench_namespace("dev", "lme-earlier")
    async with erase_on_exit(_post, org="dev"):
        remember_bench_namespace("dev", "lme-done")
        remember_bench_namespace("dev", "lme-left")
        forget_bench_namespace("dev", "lme-done")
        forget_bench_namespace("dev", "lme-never-remembered")  # a no-op
    assert [json.loads(c["scope_value"])["namespaces"] for c in calls] == [["lme-left"]]
